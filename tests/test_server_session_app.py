from __future__ import annotations

import asyncio
import base64
import importlib
import json
from types import SimpleNamespace

import httpx
import pytest
from fastapi import HTTPException
from fastapi.responses import Response
from starlette.background import BackgroundTask

import ksadk.conversations as conversation
from ksadk.events.canonical import RunCompleted, RunStarted, SourceRef
from ksadk.events.store import RuntimeEventStore
from ksadk.runners.base_runner import BaseRunner
from ksadk.runtime import RuntimeExecutor, RuntimeLaunchContext, RuntimeRegistry
from ksadk.runtime.adapter import RunHandle
from ksadk.runtime.framework_adapters import ADKRuntimeAdapter, LangGraphRuntimeAdapter
from ksadk.runtime.runner_adapter import RunnerRuntimeAdapter
from ksadk.server.api_models import AgentRunRequest, InlineData, Part
from ksadk.server.composition import configure_runtime_app
from ksadk.server.factory import RuntimeAppConfig, create_runtime_app, set_fallback_state
from ksadk.server.routes import dependencies as route_dependencies
from ksadk.server.routes.common import _resolve_agent_ui_spec
from ksadk.server.routes.control import resume_run_action
from ksadk.server.routes.models import ResponsesRequest, ResumeRunActionRequest
from ksadk.server.routes.openai_compat import responses
from ksadk.server.routes.projection import _iter_with_idle_heartbeat
from ksadk.server.routes.streaming import (
    SSE_HEARTBEAT_INTERVAL_SECONDS,
    _DetachedSSEStream,
    detached_streaming_response,
)
from ksadk.sessions.base import SessionEvent
from ksadk.sessions.errors import SessionBackendUnavailable
from ksadk.sessions.in_memory import InMemorySessionService


@pytest.fixture(autouse=True)
def isolated_model_catalog_cache(monkeypatch):
    from ksadk.server.routes import workspace

    # Each HTTP fixture supplies a distinct upstream catalog. Keep the real
    # in-request caching behavior, without sharing catalogs across tests.
    monkeypatch.setattr(workspace, "_MODELS_CATALOG_CACHE", {})


class _DummyRunner(BaseRunner):
    def __init__(self):
        super().__init__(
            detection_result=SimpleNamespace(
                name="demo-agent",
                type=SimpleNamespace(value="ksadk"),
            ),
            project_dir=".",
        )
        self.calls: list[dict] = []

    def load_agent(self) -> None:
        return None

    async def invoke(self, input_data: dict) -> dict:
        self.calls.append(input_data)
        return {"output": "assistant says hi"}

    async def stream(self, input_data: dict):
        self.calls.append(input_data)
        yield {"type": "final", "output": "assistant says hi"}


class _CustomUiRunner(_DummyRunner):
    def __init__(self, project_dir: str):
        super().__init__()
        self.project_dir = project_dir
        self.detection_result.type = SimpleNamespace(value="langgraph")


class _CheckpointResumeRunner(_DummyRunner):
    def __init__(self):
        super().__init__()
        self.detection_result.type = SimpleNamespace(value="langgraph")

    def attach_runtime_handle(self, _handle):
        return True

    def describe_checkpoint_capability(self) -> dict:
        return {
            "Supported": True,
            "Backend": "postgres",
            "Scope": "shared",
            "Durable": True,
            "SharedAcrossPods": True,
            "Reason": "",
        }

    async def invoke(self, input_data: dict) -> dict:
        self.calls.append(input_data)
        return {
            "output": "resumed from checkpoint",
            "metadata": {
                "agentengine": {
                    "run_id": str(input_data.get("run_id") or ""),
                    "framework": "langgraph",
                    "framework_ref": input_data.get("framework_ref") or {},
                }
            },
        }


class _FailingAttachCheckpointRunner(_CheckpointResumeRunner):
    def attach_runtime_handle(self, _handle):
        raise RuntimeError("checkpoint backend unavailable")


class _CheckpointMetadataRunner(_DummyRunner):
    def __init__(self):
        super().__init__()
        self.detection_result.type = SimpleNamespace(value="langgraph")

    def describe_checkpoint_capability(self) -> dict:
        return {
            "Supported": True,
            "Granularity": "snapshot",
            "Backend": "postgres",
            "Scope": "shared",
            "Durable": True,
            "SharedAcrossPods": True,
        }

    async def invoke(self, input_data: dict) -> dict:
        self.calls.append(input_data)
        session_id = str(input_data.get("session_id") or "")
        return {
            "output": "checkpoint ready",
            "metadata": {
                "agentengine": {
                    "run_id": "run-hosted",
                    "framework": "langgraph",
                    "framework_ref": {
                        "langgraph": {
                            "thread_id": session_id,
                            "checkpoint_id": "ckpt-hosted",
                        }
                    },
                }
            },
        }

    async def stream(self, input_data: dict):
        result = await self.invoke(input_data)
        yield {"type": "checkpoint", "metadata": result["metadata"]}
        yield {"type": "final", "output": result["output"]}


class _OverrideStreamingRunner(BaseRunner):
    def __init__(self):
        super().__init__(
            detection_result=SimpleNamespace(
                name="demo-agent",
                type=SimpleNamespace(value="ksadk"),
            ),
            project_dir=".",
        )

    def load_agent(self) -> None:
        return None

    async def invoke(self, input_data: dict) -> dict:
        return {"output": "goodbye"}

    async def stream(self, input_data: dict):
        yield {"type": "text", "delta": "hel"}
        yield {"type": "text", "delta": "lo"}
        yield {"type": "final", "output": "goodbye"}


class _ThinkingOnlyFinalRunner(_OverrideStreamingRunner):
    async def stream(self, input_data: dict):
        yield {"type": "thinking", "delta": "先想一下"}
        yield {"type": "final", "output": "final answer"}


class _SlowStreamingRunner(_OverrideStreamingRunner):
    async def stream(self, input_data: dict):
        yield {"type": "text", "delta": "hel"}
        await asyncio.sleep(0.05)
        yield {"type": "text", "delta": "lo"}
        yield {"type": "final", "output": "hello"}


class _PausedAfterFirstTextRunner(_OverrideStreamingRunner):
    """Keeps a detached run alive long enough to inspect its recovery history."""

    def __init__(self):
        super().__init__()
        self.first_delta_consumed = asyncio.Event()
        self.release = asyncio.Event()

    async def stream(self, input_data: dict):
        yield {"type": "text", "delta": "第一段正在生成。"}
        self.first_delta_consumed.set()
        await self.release.wait()
        yield {"type": "text", "delta": "第二段继续生成。"}
        yield {"type": "final", "output": "第一段正在生成。第二段继续生成。"}


class _UnavailableSessionService(InMemorySessionService):
    async def create_session(self, *args, **kwargs):
        raise SessionBackendUnavailable("Postgres session backend unavailable")

    async def list_sessions(self, *args, **kwargs):
        raise SessionBackendUnavailable("Postgres session backend unavailable")

    async def count_sessions(self, *args, **kwargs):
        raise SessionBackendUnavailable("Postgres session backend unavailable")


class _BoundedReadSessionService(InMemorySessionService):
    def __init__(self):
        super().__init__()
        self.event_read_limits: list[int] = []
        self.event_query_limits: list[int] = []
        self.agent_event_read_limits: list[int] = []

    async def get_events(self, *args, limit=None, **kwargs):
        if limit is None:
            raise AssertionError("session event reads must be bounded")
        self.event_read_limits.append(limit)
        return await super().get_events(*args, limit=limit, **kwargs)

    async def get_events_for_agent(self, *args, limit=None, **kwargs):
        if limit is None:
            raise AssertionError("agent event reads must be bounded")
        self.agent_event_read_limits.append(limit)
        return await super().get_events_for_agent(*args, limit=limit, **kwargs)

    async def query_events(self, query):
        if query.limit is None or query.limit > 500:
            raise AssertionError("session event query pages must be bounded")
        self.event_query_limits.append(query.limit)
        return await super().query_events(query)


class _CancellableStreamingRunner(_OverrideStreamingRunner):
    def __init__(self):
        super().__init__()
        self.detection_result.type = SimpleNamespace(value="langgraph")
        self.cancel_requests: list[str] = []

    def attach_runtime_handle(self, _handle):
        return True

    def describe_checkpoint_capability(self) -> dict:
        return {
            "Supported": True,
            "Granularity": "snapshot",
            "Backend": "postgres",
            "Scope": "shared",
            "Durable": True,
            "SharedAcrossPods": True,
        }

    async def stream(self, input_data: dict):
        yield {"type": "text", "delta": "hel"}
        await asyncio.Event().wait()

    def request_cancel(self, invocation_id: str) -> str:
        self.cancel_requests.append(invocation_id)
        return "accepted"


class _ModelAwareRunner(_DummyRunner):
    def __init__(self):
        super().__init__()
        self.prepared_models: list[str | None] = []

    def prepare_for_request(self, model: str | None) -> None:
        self.prepared_models.append(model)


class _ExplicitRuntimeAppFixture:
    """Test-only facade backed exclusively by RuntimeExecutor/RuntimeAdapter."""

    ResponsesRequest = ResponsesRequest
    ResumeRunActionRequest = ResumeRunActionRequest
    _DetachedSSEStream = _DetachedSSEStream
    _iter_with_idle_heartbeat = staticmethod(_iter_with_idle_heartbeat)
    responses = staticmethod(responses)
    resume_run_action = staticmethod(resume_run_action)
    conversation = conversation
    SSE_HEARTBEAT_INTERVAL_SECONDS = SSE_HEARTBEAT_INTERVAL_SECONDS

    def __init__(self) -> None:
        self._session_service = InMemorySessionService()
        self.resolve_session_service = lambda: self._session_service
        self.describe_session_backend = lambda: {
            "backend": "memory",
            "durable": False,
            "sharedAcrossPods": False,
        }
        self._resolve_agent_ui_spec = _resolve_agent_ui_spec
        self._detached_streaming_response = detached_streaming_response
        runner = _DummyRunner()
        executor, context = self._execution(runner)
        self.app = create_runtime_app(
            RuntimeAppConfig(
                runtime_executor=executor,
                launch_context=context,
                session_service_provider=lambda: self.resolve_session_service(),
                session_backend_provider=lambda: self.describe_session_backend(),
            ),
            configure_runtime_app,
        )
        set_fallback_state(self.app.state.runtime)
        self._configure_dependencies()

    @staticmethod
    def _execution(runner: BaseRunner):
        detected_runtime_type = str(
            getattr(getattr(runner.detection_result, "type", None), "value", None) or "fixture"
        ).lower()
        context = RuntimeLaunchContext(
            runtime_type=detected_runtime_type,
            project_dir=runner.project_dir,
            detection=runner.detection_result,
        )
        runtime_type = context.runtime_type
        registry = RuntimeRegistry()
        if runtime_type == "adk":
            registry.register(runtime_type, lambda _context: ADKRuntimeAdapter(runner))
        elif runtime_type == "langgraph":
            registry.register(runtime_type, lambda _context: LangGraphRuntimeAdapter(runner))
        else:
            registry.register(
                runtime_type,
                lambda _context: RunnerRuntimeAdapter(runner, runtime_type=runtime_type),
            )
        return RuntimeExecutor(registry), context

    def set_runner(self, runner: BaseRunner, loaded: bool = False) -> None:
        if not loaded:
            runner.load_agent()
            setattr(runner, "_ksadk_runtime_loaded", True)
        executor, context = self._execution(runner)
        self.app.state.runtime.executor = executor
        self.app.state.runtime.launch_context = context
        set_fallback_state(self.app.state.runtime)
        self._configure_dependencies()

    def _configure_dependencies(self) -> None:
        route_dependencies.configure(
            route_dependencies.ServerRouteDependencies(
                resolve_session_service=lambda: self.resolve_session_service(),
                describe_session_backend=lambda: self.describe_session_backend(),
                resolve_agent_ui_spec=lambda: self._resolve_agent_ui_spec(),
                conversation=lambda: self.conversation,
                detached_streaming_response=lambda *args, **kwargs: (
                    self._detached_streaming_response(*args, **kwargs)
                ),
                detached_stream_class=lambda: self._DetachedSSEStream,
                heartbeat_interval=lambda: self.SSE_HEARTBEAT_INTERVAL_SECONDS,
                runtime_app=lambda: self.app,
            )
        )

    @property
    def _DETACHED_STREAMS_BY_INVOCATION(self):
        return self.app.state.runtime.stream_registry.streams_by_invocation


_stdlib_import_module = importlib.import_module


class _FixtureImportlib:
    @staticmethod
    def import_module(name: str):
        if name == "ksadk.server.app":
            return _ExplicitRuntimeAppFixture()
        return _stdlib_import_module(name)


importlib = _FixtureImportlib()


class _ExternalModelsAsyncClient:
    """给 ListAgentModels 用的外部模型目录假客户端。"""

    def __init__(self, *args, payload=None, error: Exception | None = None, **kwargs):
        self._payload = payload
        self._error = error

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return None

    async def get(self, url: str, headers: dict | None = None):
        if self._error is not None:
            raise self._error
        request = httpx.Request("GET", url, headers=headers)
        return httpx.Response(200, json=self._payload, request=request)


def _sse_payloads(response_text: str) -> list[dict]:
    return [
        json.loads(line.removeprefix("data: "))
        for line in response_text.splitlines()
        if line.startswith("data: ")
    ]


def _sse_events(response_text: str) -> list[tuple[str, dict]]:
    current_event = "message"
    events: list[tuple[str, dict]] = []
    for line in response_text.splitlines():
        if line.startswith("event: "):
            current_event = line.removeprefix("event: ").strip() or "message"
            continue
        if not line.startswith("data: "):
            continue
        payload = line.removeprefix("data: ").strip()
        if not payload or payload == "[DONE]":
            current_event = "message"
            continue
        events.append((current_event, json.loads(payload)))
        current_event = "message"
    return events


@pytest.mark.asyncio
async def test_ui_bootstrap_disables_checkpoint_controls_when_runner_does_not_support_them(
    monkeypatch,
):
    server_app_module = importlib.import_module("ksadk.server.app")
    service = InMemorySessionService()
    runner = _DummyRunner()

    monkeypatch.setattr(server_app_module, "resolve_session_service", lambda: service)
    server_app_module.set_runner(runner)

    transport = httpx.ASGITransport(app=server_app_module.app)
    async with httpx.AsyncClient(transport=transport, base_url="http://ksadk.local") as client:
        response = await client.post(
            "/agentengine/api/v1/GetAgentUiBootstrap",
            json={"AgentId": "demo-agent"},
        )

    assert response.status_code == 200
    run_lifecycle = response.json()["Data"]["Capabilities"]["RunLifecycle"]
    assert run_lifecycle["Enabled"] is True
    assert run_lifecycle["Resume"] is True
    assert run_lifecycle["Abort"] is True
    assert run_lifecycle["Checkpoints"] is False
    assert run_lifecycle["CheckpointResume"] is False
    assert run_lifecycle["CheckpointResumePreview"] is False
    capabilities = response.json()["Data"]["Capabilities"]
    assert capabilities["RuntimeCapabilities"]["Framework"] == "ksadk"
    assert capabilities["RuntimeCapabilities"]["Checkpoint"]["Supported"] is False
    assert capabilities["RuntimeCapabilities"]["ResumeRun"]["ResumeMode"] == "none"
    assert capabilities["CheckpointResumeCapability"]["Supported"] is False


@pytest.mark.asyncio
async def test_ui_bootstrap_gates_checkpoint_controls_when_persistence_is_unavailable(monkeypatch):
    server_app_module = importlib.import_module("ksadk.server.app")
    service = InMemorySessionService()
    runner = _CheckpointResumeRunner()

    monkeypatch.setattr(server_app_module, "resolve_session_service", lambda: service)
    server_app_module.set_runner(runner)

    transport = httpx.ASGITransport(app=server_app_module.app)
    async with httpx.AsyncClient(transport=transport, base_url="http://ksadk.local") as client:
        response = await client.post(
            "/agentengine/api/v1/GetAgentUiBootstrap",
            json={"AgentId": "demo-agent"},
        )

    assert response.status_code == 200
    capabilities = response.json()["Data"]["Capabilities"]
    assert capabilities["CheckpointResumeCapability"]["Supported"] is False
    assert capabilities["RunLifecycle"]["Checkpoints"] is False
    assert capabilities["RunLifecycle"]["CheckpointResume"] is False
    assert capabilities["RunLifecycle"]["CheckpointResumePreview"] is False


@pytest.mark.asyncio
async def test_ui_bootstrap_exposes_custom_ui_metadata(monkeypatch):
    server_app_module = importlib.import_module("ksadk.server.app")
    service = InMemorySessionService()
    project_dir = "/tmp/custom-ui-agent"
    runner = _CustomUiRunner(project_dir)

    monkeypatch.setattr(server_app_module, "resolve_session_service", lambda: service)
    server_app_module.set_runner(runner)
    monkeypatch.setattr(
        "ksadk.server.routes.ui_bootstrap._resolve_agent_ui_spec",
        lambda: {
            "enabled": True,
            "ui_profile": "custom",
            "ui_path": "/",
            "ui_url": None,
            "ui_bundle_path": f"{project_dir}/research-ui/dist",
        },
    )

    transport = httpx.ASGITransport(app=server_app_module.app)
    async with httpx.AsyncClient(transport=transport, base_url="http://ksadk.local") as client:
        response = await client.post(
            "/agentengine/api/v1/GetAgentUiBootstrap",
            json={"AgentId": "demo-agent"},
        )

    assert response.status_code == 200
    payload = response.json()
    assert payload["Data"]["SharePermissions"] == {
        "Interactive": True,
        "DefaultPath": "/",
        "SharePath": "/",
    }
    assert payload["Data"]["CustomUI"] == {
        "Enabled": True,
        "Profile": "custom",
        "Path": "/",
        "Url": None,
        "BundlePath": f"{project_dir}/research-ui/dist",
    }


@pytest.mark.asyncio
async def test_ui_bootstrap_defaults_to_runtime_agent_id(monkeypatch):
    server_app_module = importlib.import_module("ksadk.server.app")
    service = InMemorySessionService()
    runner = _DummyRunner()

    monkeypatch.setenv("AGENT_RUNTIME_ID", "ar-hosted-runtime")
    monkeypatch.setattr(server_app_module, "resolve_session_service", lambda: service)
    server_app_module.set_runner(runner)

    transport = httpx.ASGITransport(app=server_app_module.app)
    async with httpx.AsyncClient(transport=transport, base_url="http://ksadk.local") as client:
        response = await client.post("/agentengine/api/v1/GetAgentUiBootstrap", json={})

    assert response.status_code == 200
    assert response.json()["Data"]["Agent"]["AgentId"] == "ar-hosted-runtime"


def test_resolve_agent_ui_spec_uses_custom_ui_env_fallback(monkeypatch, tmp_path):
    server_app_module = importlib.import_module("ksadk.server.app")
    project_dir = tmp_path / "agent"
    bundle_dir = project_dir / "research-ui" / "dist"
    bundle_dir.mkdir(parents=True)
    (bundle_dir / "index.html").write_text("<title>Custom UI</title>", encoding="utf-8")
    runner = _CustomUiRunner(str(project_dir))

    server_app_module.set_runner(runner)
    monkeypatch.setenv("KSADK_UI_PROFILE", "custom")
    monkeypatch.setenv("KSADK_UI_PATH", "/")
    monkeypatch.setenv("KSADK_UI_BUNDLE_PATH", "research-ui/dist")

    spec = server_app_module._resolve_agent_ui_spec()

    assert spec["enabled"] is True
    assert spec["ui_profile"] == "custom"
    assert spec["ui_path"] == "/"
    assert spec["source"] == "custom"
    assert spec["ui_bundle_path"] == str(bundle_dir.resolve())


def test_resolve_agent_ui_spec_auto_detects_project_custom_ui_bundle(monkeypatch, tmp_path):
    server_app_module = importlib.import_module("ksadk.server.app")
    project_dir = tmp_path / "agent"
    bundle_dir = project_dir / "research-ui" / "dist"
    bundle_dir.mkdir(parents=True)
    (bundle_dir / "index.html").write_text("<title>Custom UI</title>", encoding="utf-8")
    runner = _CustomUiRunner(str(project_dir))

    server_app_module.set_runner(runner)
    monkeypatch.delenv("KSADK_UI_PROFILE", raising=False)
    monkeypatch.delenv("KSADK_UI_PATH", raising=False)
    monkeypatch.delenv("KSADK_UI_BUNDLE_PATH", raising=False)

    spec = server_app_module._resolve_agent_ui_spec()

    assert spec["enabled"] is True
    assert spec["ui_profile"] == "custom"
    assert spec["ui_path"] == "/"
    assert spec["source"] == "custom"


@pytest.mark.asyncio
async def test_run_sse_uses_new_session_service(monkeypatch):
    server_app_module = importlib.import_module("ksadk.server.app")
    service = InMemorySessionService()
    runner = _DummyRunner()

    monkeypatch.setattr(server_app_module, "resolve_session_service", lambda: service)
    server_app_module.set_runner(runner)

    transport = httpx.ASGITransport(app=server_app_module.app)
    async with httpx.AsyncClient(transport=transport, base_url="http://ksadk.local") as client:
        response = await client.post(
            "/run_sse",
            json=AgentRunRequest(
                appName="demo-agent",
                userId="user-1",
                sessionId=None,
                newMessage={"role": "user", "parts": [{"text": "hello"}]},
                streaming=False,
                stateDelta={"topic": "billing"},
            ).model_dump(),
        )

    assert response.status_code == 200
    first_line = next(line for line in response.text.splitlines() if line.startswith("data: "))
    payload = json.loads(first_line.removeprefix("data: "))
    session_id = payload["sessionId"]

    session = await service.get_session(session_id)
    assert session is not None
    # run_status 事件现在携带 state_delta.active_run（与 agentengine-server 对齐），
    # completed 后 active_run 反映终态。
    assert session.state["topic"] == "billing"
    assert session.state["active_run"]["status"] == "completed"
    # active_run 现含 run_mode/run_trigger（普通前台 run 默认 foreground/new_run）
    assert session.state["active_run"]["run_mode"] == "foreground"
    assert session.state["active_run"]["run_trigger"] == "new_run"

    events = await service.get_events(session_id)
    # canonical switch: runtime 事件 author=framework(ksadk),projected run_status
    # 仍用 agent_id。text.completed 被拆为 item.started + item.completed。
    assert [event.author for event in events] == [
        "user",
        "ksadk",
        "demo-agent",
        "ksadk",
        "ksadk",
        "ksadk",
        "demo-agent",
    ]
    assert [event.event_type for event in events] == [
        "user_message",
        "run.started",
        "run_status",
        "item.started",
        "item.completed",
        "run.completed",
        "run_status",
    ]
    assert events[0].content["parts"][0]["text"] == "hello"
    assert events[4].content["runtime_event"]["snapshot"]["parts"][0]["text"] == "assistant says hi"
    assert events[0].metadata["agent_input"] == "hello"

    assert len(runner.calls) == 1
    call = runner.calls[0]
    assert call["session_id"] == session_id
    assert call["input"] == "hello"
    assert call["history"] == [{"role": "user", "content": "hello"}]
    assert call["input_content"] == [{"type": "input_text", "text": "hello"}]
    assert call["input_messages"] == [
        {"role": "user", "content": [{"type": "input_text", "text": "hello"}]}
    ]
    assert call["input_parts"] == [{"text": "hello"}]
    assert call["attachments"] == []
    assert call["attachment_results"] == []
    assert call["current_attachments"] == []
    assert call["current_attachment_results"] == []
    assert call["has_current_files"] is False
    assert call["model"] is None


@pytest.mark.asyncio
async def test_run_sse_passes_attachment_results_to_runner(monkeypatch):
    server_app_module = importlib.import_module("ksadk.server.app")
    service = InMemorySessionService()
    runner = _DummyRunner()

    monkeypatch.setattr(server_app_module, "resolve_session_service", lambda: service)
    server_app_module.set_runner(runner)

    transport = httpx.ASGITransport(app=server_app_module.app)
    async with httpx.AsyncClient(transport=transport, base_url="http://ksadk.local") as client:
        response = await client.post(
            "/run_sse",
            json=AgentRunRequest(
                appName="demo-agent",
                userId="user-1",
                sessionId=None,
                newMessage={
                    "role": "user",
                    "parts": [
                        {"text": "请分析附件"},
                        Part(
                            inlineData=InlineData(
                                displayName="resume.txt",
                                mimeType="text/plain",
                                data=base64.b64encode("候选人简历内容".encode("utf-8")).decode(
                                    "ascii"
                                ),
                            )
                        ).model_dump(exclude_none=True),
                    ],
                },
                streaming=False,
            ).model_dump(),
        )

    assert response.status_code == 200
    assert runner.calls[-1]["current_attachments"] == [
        {
            "display_name": "resume.txt",
            "mime_type": "text/plain",
            "transport": "inline",
            "data": base64.b64encode("候选人简历内容".encode("utf-8")).decode("ascii"),
            "is_text": True,
            "size_bytes": len("候选人简历内容".encode("utf-8")),
        }
    ]
    assert runner.calls[-1]["current_attachment_results"] == [
        {
            "display_name": "resume.txt",
            "mime_type": "text/plain",
            "transport": "inline",
            "file_uri": "",
            "size_bytes": len("候选人简历内容".encode("utf-8")),
            "kind": "text",
            "status": "ok",
            "warnings": [],
            "extraction_method": "text_decode",
            "text_excerpt": "候选人简历内容",
            "original_text_chars": 7,
            "text_truncated": False,
            "text": "候选人简历内容",
        }
    ]
    assert runner.calls[-1]["has_current_files"] is True
    assert runner.calls[-1]["attachment_results"] == [
        {
            "display_name": "resume.txt",
            "mime_type": "text/plain",
            "transport": "inline",
            "file_uri": "",
            "size_bytes": len("候选人简历内容".encode("utf-8")),
            "kind": "text",
            "status": "ok",
            "warnings": [],
            "extraction_method": "text_decode",
            "text_excerpt": "候选人简历内容",
            "original_text_chars": 7,
            "text_truncated": False,
            "text": "候选人简历内容",
        }
    ]


@pytest.mark.asyncio
async def test_create_session_rejects_explicit_session_owned_by_other_agent_or_user(monkeypatch):
    server_app_module = importlib.import_module("ksadk.server.app")
    service = InMemorySessionService()
    await service.create_session(
        agent_id="other-agent",
        user_id="other-user",
        session_id="shared-session",
    )

    monkeypatch.setattr(server_app_module, "resolve_session_service", lambda: service)

    transport = httpx.ASGITransport(app=server_app_module.app)
    async with httpx.AsyncClient(transport=transport, base_url="http://ksadk.local") as client:
        response = await client.post(
            "/apps/demo-agent/users/user-1/sessions",
            json={"sessionId": "shared-session"},
        )

    assert response.status_code == 409
    assert "different agent or user" in response.json()["detail"]


@pytest.mark.asyncio
async def test_run_sse_rejects_explicit_session_owned_by_other_agent_or_user(monkeypatch):
    server_app_module = importlib.import_module("ksadk.server.app")
    service = InMemorySessionService()
    runner = _DummyRunner()
    await service.create_session(
        agent_id="other-agent",
        user_id="other-user",
        session_id="shared-session",
    )

    monkeypatch.setattr(server_app_module, "resolve_session_service", lambda: service)
    server_app_module.set_runner(runner)

    transport = httpx.ASGITransport(app=server_app_module.app)
    async with httpx.AsyncClient(transport=transport, base_url="http://ksadk.local") as client:
        response = await client.post(
            "/run_sse",
            json=AgentRunRequest(
                appName="demo-agent",
                userId="user-1",
                sessionId="shared-session",
                newMessage={"role": "user", "parts": [{"text": "hello"}]},
                streaming=False,
            ).model_dump(),
        )

    assert response.status_code == 409
    assert "different agent or user" in response.json()["detail"]
    assert runner.calls == []


@pytest.mark.asyncio
async def test_attachment_content_route_serves_uploaded_binary(monkeypatch, tmp_path):
    server_app_module = importlib.import_module("ksadk.server.app")
    ui_dir = tmp_path / ".agentengine" / "ui"
    monkeypatch.setenv("AGENTENGINE_UI_DIR", str(ui_dir))
    service = InMemorySessionService()
    monkeypatch.setattr(server_app_module, "resolve_session_service", lambda: service)

    transport = httpx.ASGITransport(app=server_app_module.app)
    async with httpx.AsyncClient(transport=transport, base_url="http://ksadk.local") as client:
        upload_response = await client.post(
            "/agentengine/api/v1/UploadFile",
            files={"file": ("arch.png", b"\x89PNG\r\n\x1a\nbinary", "image/png")},
        )

        assert upload_response.status_code == 200
        file_uri = upload_response.json()["Data"]["FileData"]["fileUri"]

        content_response = await client.get(
            "/agentengine/api/v1/AttachmentContent",
            params={"FileUri": file_uri},
        )

    assert content_response.status_code == 200
    assert content_response.headers["content-type"].startswith("image/png")
    assert content_response.content == b"\x89PNG\r\n\x1a\nbinary"


@pytest.mark.asyncio
async def test_workspace_files_runtime_routes_use_state_dir_workspace_root(monkeypatch, tmp_path):
    server_app_module = importlib.import_module("ksadk.server.app")
    ui_dir = tmp_path / ".agentengine" / "ui"
    workspace_dir = ui_dir / "workspace"
    workspace_dir.mkdir(parents=True, exist_ok=True)
    (workspace_dir / "existing").mkdir(parents=True, exist_ok=True)
    (workspace_dir / "existing" / "hello.txt").write_text("hello workspace", encoding="utf-8")
    monkeypatch.setenv("AGENTENGINE_UI_DIR", str(ui_dir))

    service = InMemorySessionService()
    monkeypatch.setattr(server_app_module, "resolve_session_service", lambda: service)

    transport = httpx.ASGITransport(app=server_app_module.app)
    async with httpx.AsyncClient(transport=transport, base_url="http://ksadk.local") as client:
        list_response = await client.get("/_ksadk/workspace/v1/entries", params={"path": "."})
        upload_response = await client.post(
            "/_ksadk/workspace/v1/files/uploads/report.txt",
            files={"file": ("report.txt", b"workspace upload", "text/plain")},
        )
        download_response = await client.get("/_ksadk/workspace/v1/files/uploads/report.txt")

    assert list_response.status_code == 200
    list_payload = list_response.json()
    assert list_payload["Root"] == "workspace"
    assert list_payload["Path"] == "."
    assert {entry["Path"] for entry in list_payload["Entries"]} == {"existing"}
    assert list_payload["Entries"][0]["Type"] == "directory"

    assert upload_response.status_code == 200
    assert upload_response.json()["Entry"]["Path"] == "uploads/report.txt"
    assert (workspace_dir / "uploads" / "report.txt").read_text(
        encoding="utf-8"
    ) == "workspace upload"

    assert download_response.status_code == 200
    assert download_response.content == b"workspace upload"
    assert download_response.headers["content-type"].startswith("text/plain")

    async with httpx.AsyncClient(transport=transport, base_url="http://ksadk.local") as client:
        delete_response = await client.delete("/_ksadk/workspace/v1/files/uploads/report.txt")

    assert delete_response.status_code == 200
    assert delete_response.json() == {"Deleted": True}
    assert not (workspace_dir / "uploads" / "report.txt").exists()


@pytest.mark.asyncio
async def test_workspace_files_runtime_routes_delete_empty_directory(monkeypatch, tmp_path):
    server_app_module = importlib.import_module("ksadk.server.app")
    ui_dir = tmp_path / ".agentengine" / "ui"
    workspace_dir = ui_dir / "workspace"
    empty_dir = workspace_dir / "empty-folder"
    empty_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("AGENTENGINE_UI_DIR", str(ui_dir))

    service = InMemorySessionService()
    monkeypatch.setattr(server_app_module, "resolve_session_service", lambda: service)

    transport = httpx.ASGITransport(app=server_app_module.app)
    async with httpx.AsyncClient(transport=transport, base_url="http://ksadk.local") as client:
        runtime_response = await client.delete("/_ksadk/workspace/v1/files/empty-folder")

    assert runtime_response.status_code == 200
    assert runtime_response.json() == {"Deleted": True}
    assert not empty_dir.exists()


@pytest.mark.asyncio
async def test_workspace_files_runtime_routes_delete_empty_directory_with_trailing_slash(
    monkeypatch,
    tmp_path,
):
    server_app_module = importlib.import_module("ksadk.server.app")
    ui_dir = tmp_path / ".agentengine" / "ui"
    workspace_dir = ui_dir / "workspace"
    empty_dir = workspace_dir / "empty-folder"
    empty_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("AGENTENGINE_UI_DIR", str(ui_dir))

    service = InMemorySessionService()
    monkeypatch.setattr(server_app_module, "resolve_session_service", lambda: service)

    transport = httpx.ASGITransport(app=server_app_module.app)
    async with httpx.AsyncClient(transport=transport, base_url="http://ksadk.local") as client:
        runtime_response = await client.delete("/_ksadk/workspace/v1/files/empty-folder/")

    assert runtime_response.status_code == 200
    assert runtime_response.json() == {"Deleted": True}
    assert not empty_dir.exists()


@pytest.mark.asyncio
async def test_workspace_files_action_route_deletes_empty_directory(monkeypatch, tmp_path):
    server_app_module = importlib.import_module("ksadk.server.app")
    ui_dir = tmp_path / ".agentengine" / "ui"
    workspace_dir = ui_dir / "workspace"
    empty_dir = workspace_dir / "empty-folder"
    empty_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("AGENTENGINE_UI_DIR", str(ui_dir))

    service = InMemorySessionService()
    monkeypatch.setattr(server_app_module, "resolve_session_service", lambda: service)

    transport = httpx.ASGITransport(app=server_app_module.app)
    async with httpx.AsyncClient(transport=transport, base_url="http://ksadk.local") as client:
        action_response = await client.post(
            "/agentengine/api/v1/DeleteWorkspaceFile",
            json={"AgentId": "demo-agent", "Path": "empty-folder"},
        )

    assert action_response.status_code == 200
    assert action_response.json()["Data"] == {"Deleted": True}
    assert not empty_dir.exists()


@pytest.mark.asyncio
async def test_workspace_files_runtime_routes_reject_non_empty_directory_delete(
    monkeypatch, tmp_path
):
    server_app_module = importlib.import_module("ksadk.server.app")
    ui_dir = tmp_path / ".agentengine" / "ui"
    workspace_dir = ui_dir / "workspace"
    non_empty_dir = workspace_dir / "docs"
    non_empty_dir.mkdir(parents=True, exist_ok=True)
    (non_empty_dir / "readme.txt").write_text("keep me", encoding="utf-8")
    monkeypatch.setenv("AGENTENGINE_UI_DIR", str(ui_dir))

    service = InMemorySessionService()
    monkeypatch.setattr(server_app_module, "resolve_session_service", lambda: service)

    transport = httpx.ASGITransport(app=server_app_module.app)
    async with httpx.AsyncClient(transport=transport, base_url="http://ksadk.local") as client:
        response = await client.delete("/_ksadk/workspace/v1/files/docs")

    assert response.status_code == 409
    assert response.json()["detail"] == "workspace directory is not empty"
    assert (non_empty_dir / "readme.txt").exists()


@pytest.mark.asyncio
async def test_workspace_files_runtime_route_serves_html_preview_inline(monkeypatch, tmp_path):
    server_app_module = importlib.import_module("ksadk.server.app")
    ui_dir = tmp_path / ".agentengine" / "ui"
    workspace_dir = ui_dir / "workspace"
    workspace_dir.mkdir(parents=True, exist_ok=True)
    (workspace_dir / "showcase").mkdir(parents=True, exist_ok=True)
    (workspace_dir / "showcase" / "index.html").write_text(
        '<html><head></head><body><a href="#features">Features</a></body></html>',
        encoding="utf-8",
    )
    monkeypatch.setenv("AGENTENGINE_UI_DIR", str(ui_dir))

    service = InMemorySessionService()
    monkeypatch.setattr(server_app_module, "resolve_session_service", lambda: service)

    transport = httpx.ASGITransport(app=server_app_module.app)
    async with httpx.AsyncClient(transport=transport, base_url="http://ksadk.local") as client:
        response = await client.get("/_ksadk/workspace/v1/files/showcase/index.html")

    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/html")
    assert "content-disposition" not in response.headers
    csp = response.headers.get("content-security-policy", "")
    assert "sandbox allow-scripts allow-downloads" in csp
    assert "style-src 'unsafe-inline' data: 'self' https:" in csp
    assert "img-src data: blob: 'self' https:" in csp
    assert "connect-src 'none'" in csp
    assert '<base href="/_ksadk/workspace/v1/files/showcase/">' in response.text
    assert "data-ksadk-preview-anchor-handler" in response.text


@pytest.mark.asyncio
async def test_workspace_files_runtime_routes_reject_path_escape(monkeypatch, tmp_path):
    server_app_module = importlib.import_module("ksadk.server.app")
    ui_dir = tmp_path / ".agentengine" / "ui"
    monkeypatch.setenv("AGENTENGINE_UI_DIR", str(ui_dir))

    service = InMemorySessionService()
    monkeypatch.setattr(server_app_module, "resolve_session_service", lambda: service)

    transport = httpx.ASGITransport(app=server_app_module.app)
    async with httpx.AsyncClient(transport=transport, base_url="http://ksadk.local") as client:
        response = await client.get(
            "/_ksadk/workspace/v1/entries",
            params={"path": "../outside"},
        )

    assert response.status_code == 400
    assert response.json()["detail"] == "workspace path escapes the workspace root"


@pytest.mark.asyncio
async def test_workspace_files_action_routes_match_runtime_contract(monkeypatch, tmp_path):
    server_app_module = importlib.import_module("ksadk.server.app")
    ui_dir = tmp_path / ".agentengine" / "ui"
    workspace_dir = ui_dir / "workspace"
    workspace_dir.mkdir(parents=True, exist_ok=True)
    (workspace_dir / "existing").mkdir(parents=True, exist_ok=True)
    (workspace_dir / "existing" / "hello.txt").write_text("hello workspace", encoding="utf-8")
    monkeypatch.setenv("AGENTENGINE_UI_DIR", str(ui_dir))

    service = InMemorySessionService()
    monkeypatch.setattr(server_app_module, "resolve_session_service", lambda: service)

    transport = httpx.ASGITransport(app=server_app_module.app)
    async with httpx.AsyncClient(transport=transport, base_url="http://ksadk.local") as client:
        list_response = await client.post(
            "/agentengine/api/v1/ListWorkspaceFiles",
            json={"AgentId": "demo-agent", "Path": "."},
        )
        upload_response = await client.post(
            "/agentengine/api/v1/AddWorkspaceFile",
            data={"AgentId": "demo-agent", "Path": "uploads/report.txt"},
            files={"file": ("report.txt", b"workspace upload", "text/plain")},
        )
        download_response = await client.get(
            "/agentengine/api/v1/GetWorkspaceFileContent",
            params={"AgentId": "demo-agent", "FilePath": "uploads/report.txt"},
        )

    assert list_response.status_code == 200
    list_payload = list_response.json()["Data"]
    assert list_payload["Root"] == "workspace"
    assert list_payload["Path"] == "."
    assert {entry["Path"] for entry in list_payload["Entries"]} == {"existing"}

    assert upload_response.status_code == 200
    assert upload_response.json()["Data"]["Entry"]["Path"] == "uploads/report.txt"
    assert (workspace_dir / "uploads" / "report.txt").read_text(
        encoding="utf-8"
    ) == "workspace upload"

    assert download_response.status_code == 200
    assert download_response.content == b"workspace upload"
    assert download_response.headers["content-type"].startswith("text/plain")

    async with httpx.AsyncClient(transport=transport, base_url="http://ksadk.local") as client:
        delete_response = await client.post(
            "/agentengine/api/v1/DeleteWorkspaceFile",
            json={"AgentId": "demo-agent", "Path": "uploads/report.txt"},
        )

    assert delete_response.status_code == 200
    assert delete_response.json()["Data"] == {"Deleted": True}
    assert not (workspace_dir / "uploads" / "report.txt").exists()


@pytest.mark.asyncio
async def test_list_sessions_projects_heuristic_title_for_existing_fallback_session(monkeypatch):
    server_app_module = importlib.import_module("ksadk.server.app")
    service = InMemorySessionService()
    created = await service.create_session(
        agent_id="demo-agent",
        user_id="user-1",
        session_id="sess-heuristic-read",
    )
    await service.update_session_metadata(
        created.id,
        title="你好，请介绍一下你自己",
        title_source="fallback_first_prompt",
        first_prompt="你好，请介绍一下你自己",
        summary="你好！我是企业高端招聘全流程助手，可以协助你完成职位分析、候选人筛选和面试建议生成。",
    )

    monkeypatch.setattr(server_app_module, "resolve_session_service", lambda: service)

    transport = httpx.ASGITransport(app=server_app_module.app)
    async with httpx.AsyncClient(transport=transport, base_url="http://ksadk.local") as client:
        response = await client.post(
            "/agentengine/api/v1/ListSessions",
            json={"AgentId": "demo-agent", "UserId": "user-1"},
        )

    assert response.status_code == 200
    session = response.json()["Data"]["Sessions"][0]
    assert session["Title"] == "招聘助手能力"
    assert session["TitleSource"] == "heuristic"


@pytest.mark.asyncio
async def test_list_sessions_prefers_active_resume_invocation_over_old_terminal_run(monkeypatch):
    server_app_module = importlib.import_module("ksadk.server.app")
    service = InMemorySessionService()
    await service.create_session(
        agent_id="demo-agent",
        user_id="user-1",
        session_id="sess-active-resume",
    )
    await service.append_event(
        "sess-active-resume",
        SessionEvent(
            author="demo",
            event_type="run_status",
            invocation_id="run-original",
            content={"status": "completed"},
            metadata={"status": "completed", "run_id": "run-original"},
        ),
    )
    await service.append_event(
        "sess-active-resume",
        SessionEvent(
            author="demo",
            event_type="run_resume",
            invocation_id="run-resume-1",
            content={"checkpoint_id": "ckpt-1"},
            metadata={
                "run_id": "run-original",
                "checkpoint_id": "ckpt-1",
                "resume_attempt_id": "run-resume-1",
            },
        ),
    )
    await service.append_event(
        "sess-active-resume",
        SessionEvent(
            author="demo",
            event_type="run_status",
            invocation_id="run-resume-1",
            content={"status": "in_progress"},
            metadata={"status": "in_progress", "run_id": "run-resume-1"},
        ),
    )

    monkeypatch.setattr(server_app_module, "resolve_session_service", lambda: service)

    transport = httpx.ASGITransport(app=server_app_module.app)
    async with httpx.AsyncClient(transport=transport, base_url="http://ksadk.local") as client:
        response = await client.post(
            "/agentengine/api/v1/ListSessions",
            json={"AgentId": "demo-agent", "UserId": "user-1"},
        )

    assert response.status_code == 200
    session = response.json()["Data"]["Sessions"][0]
    assert session["ActiveInvocationId"] == "run-resume-1"
    assert session["ActiveRunStatus"] == "in_progress"


@pytest.mark.asyncio
async def test_runtime_local_list_sessions_returns_page_metadata(monkeypatch):
    server_app_module = importlib.import_module("ksadk.server.app")
    service = InMemorySessionService()
    for index in range(5):
        await service.create_session(
            agent_id="demo-agent",
            user_id="user-1",
            session_id=f"sess-page-{index}",
        )

    monkeypatch.setattr(server_app_module, "resolve_session_service", lambda: service)

    transport = httpx.ASGITransport(app=server_app_module.app)
    async with httpx.AsyncClient(transport=transport, base_url="http://ksadk.local") as client:
        response = await client.post(
            "/agentengine/api/v1/ListSessions",
            json={
                "AgentId": "demo-agent",
                "UserId": "user-1",
                "Page": 2,
                "PageSize": 2,
            },
        )

    assert response.status_code == 200
    data = response.json()["Data"]
    assert data["Page"] == 2
    assert data["PageSize"] == 2
    assert data["Total"] == 5
    assert len(data["Sessions"]) == 2


@pytest.mark.asyncio
async def test_runtime_list_sessions_optionally_filters_user(monkeypatch):
    server_app_module = importlib.import_module("ksadk.server.app")
    service = InMemorySessionService()
    await service.create_session("demo-agent", "user-a", session_id="sess-user-a")
    await service.create_session("demo-agent", "user-b", session_id="sess-user-b")
    monkeypatch.setattr(server_app_module, "resolve_session_service", lambda: service)

    transport = httpx.ASGITransport(app=server_app_module.app)
    async with httpx.AsyncClient(transport=transport, base_url="http://ksadk.local") as client:
        all_users = await client.post(
            "/agentengine/api/v1/ListSessions",
            json={"AgentId": "demo-agent"},
        )
        user_a = await client.post(
            "/agentengine/api/v1/ListSessions",
            json={"AgentId": "demo-agent", "UserId": "user-a"},
        )

    assert all_users.status_code == 200
    assert all_users.json()["Data"]["Total"] == 2
    assert {item["SessionId"] for item in all_users.json()["Data"]["Sessions"]} == {
        "sess-user-a",
        "sess-user-b",
    }
    assert all_users.json()["Data"]["SessionContractVersion"] == 2
    assert user_a.status_code == 200
    assert user_a.json()["Data"]["Total"] == 1
    assert [item["SessionId"] for item in user_a.json()["Data"]["Sessions"]] == ["sess-user-a"]


@pytest.mark.asyncio
async def test_list_sessions_hydrates_summary_from_event_log_when_session_row_is_empty(monkeypatch):
    """ListSessions 不能只返回空壳 session；event log 已有事实时要回填标题与 active run。"""
    server_app_module = importlib.import_module("ksadk.server.app")
    conversation_runtime = importlib.import_module("ksadk.conversations.runtime")
    service = InMemorySessionService()
    await service.create_session(
        agent_id="demo-agent",
        user_id="user-1",
        session_id="sess-event-backed-summary",
    )
    user_prompt = (
        "请启动 Deep Research 调研任务，不要只做普通聊天回答。\n\n"
        "研究主题：调研 2026 Q2和Q3金山云股票风险和评估建议\n\n"
        "研究深度：med。"
    )
    await conversation_runtime.append_conversation_event(
        session_id="sess-event-backed-summary",
        author="user",
        role="user",
        text=user_prompt,
        invocation_id="run_sess_event_backed_summary",
        event_type="user_message",
        metadata={"agent_input": user_prompt},
        session_service_provider=lambda: service,
    )
    await conversation_runtime.append_run_status_event(
        session_id="sess-event-backed-summary",
        author="demo-agent",
        status="in_progress",
        invocation_id="run_sess_event_backed_summary",
        session_service_provider=lambda: service,
    )
    await conversation_runtime.append_conversation_event(
        session_id="sess-event-backed-summary",
        author="demo-agent",
        role="model",
        text="Planner 已生成 5 个检索 query。",
        invocation_id="run_sess_event_backed_summary",
        event_type="stage_tool_result",
        metadata={
            "run_id": "run_sess_event_backed_summary",
            "tool_output": {
                "topic": "调研 2026 Q2和Q3金山云股票风险和评估建议",
            },
        },
        session_service_provider=lambda: service,
    )

    monkeypatch.setattr(server_app_module, "resolve_session_service", lambda: service)

    transport = httpx.ASGITransport(app=server_app_module.app)
    async with httpx.AsyncClient(transport=transport, base_url="http://ksadk.local") as client:
        response = await client.post(
            "/agentengine/api/v1/ListSessions",
            json={"AgentId": "demo-agent", "UserId": "user-1"},
        )

    assert response.status_code == 200
    session = response.json()["Data"]["Sessions"][0]
    normalized_prompt = " ".join(user_prompt.split())
    assert session["SessionId"] == "sess-event-backed-summary"
    assert session["FirstPrompt"] == normalized_prompt
    assert session["LastPrompt"] == normalized_prompt
    assert session["Title"]
    assert session["Title"] != "sess-event-backed-summary"
    assert session["ActiveInvocationId"] == "run_sess_event_backed_summary"
    assert session["ActiveRunStatus"] == "in_progress"


@pytest.mark.asyncio
async def test_session_actions_prefer_latest_run_status_when_previous_run_completed(monkeypatch):
    """切换/刷新会话时，新后台 run 进行中不能被同 session 的旧 completed run 盖掉。"""
    server_app_module = importlib.import_module("ksadk.server.app")
    conversation_runtime = importlib.import_module("ksadk.conversations.runtime")
    service = InMemorySessionService()
    session = await service.create_session(
        agent_id="demo-agent",
        user_id="user-1",
        session_id="sess-new-run-active",
    )

    await conversation_runtime.append_run_status_event(
        session_id=session.id,
        author="demo-agent",
        status="completed",
        invocation_id="run_old_completed",
        session_service_provider=lambda: service,
    )
    await conversation_runtime.append_run_status_event(
        session_id=session.id,
        author="demo-agent",
        status="in_progress",
        invocation_id="run_new_active",
        session_service_provider=lambda: service,
    )

    monkeypatch.setattr(server_app_module, "resolve_session_service", lambda: service)

    transport = httpx.ASGITransport(app=server_app_module.app)
    async with httpx.AsyncClient(transport=transport, base_url="http://ksadk.local") as client:
        listed = await client.post(
            "/agentengine/api/v1/ListSessions",
            json={"AgentId": "demo-agent", "UserId": "user-1"},
        )
        fetched = await client.post(
            "/agentengine/api/v1/GetSession",
            json={"SessionId": session.id},
        )

    assert listed.status_code == 200
    assert fetched.status_code == 200
    for payload in (
        listed.json()["Data"]["Sessions"][0],
        fetched.json()["Data"]["Session"],
    ):
        assert payload["ActiveInvocationId"] == "run_new_active"
        assert payload["ActiveRunStatus"] == "in_progress"


@pytest.mark.asyncio
async def test_session_actions_project_runtime_event_lifecycle(monkeypatch):
    """RuntimeEvent-backed LangGraph runs remain reconnectable through the public session API."""
    server_app_module = importlib.import_module("ksadk.server.app")
    service = InMemorySessionService()
    session = await service.create_session(
        agent_id="demo-agent",
        user_id="user-1",
        session_id="sess-runtime-event-lifecycle",
    )
    store = RuntimeEventStore(service)
    invocation_id = "run-runtime-event-lifecycle"
    await store.append_one(
        session.id,
        RunStarted(
            schema_version=2,
            event_id="evt-run-started",
            seq=1,
            timestamp=1.0,
            run_id=invocation_id,
            scope_id=f"scope-{invocation_id}",
            source=SourceRef(framework="ksadk"),
            status="running",
        ),
    )

    monkeypatch.setattr(server_app_module, "resolve_session_service", lambda: service)
    transport = httpx.ASGITransport(app=server_app_module.app)
    async with httpx.AsyncClient(transport=transport, base_url="http://ksadk.local") as client:
        listed = await client.post(
            "/agentengine/api/v1/ListSessions",
            json={"AgentId": "demo-agent", "UserId": "user-1"},
        )
        fetched = await client.post(
            "/agentengine/api/v1/GetSession",
            json={"SessionId": session.id},
        )

    for payload in (listed.json()["Data"]["Sessions"][0], fetched.json()["Data"]["Session"]):
        assert payload["ActiveInvocationId"] == invocation_id
        assert payload["ActiveRunStatus"] == "in_progress"

    await store.append_one(
        session.id,
        RunCompleted(
            schema_version=2,
            event_id="evt-run-completed",
            seq=2,
            timestamp=1.0,
            run_id=invocation_id,
            scope_id=f"scope-{invocation_id}",
            source=SourceRef(framework="ksadk"),
            status="completed",
            output_refs=(),
        ),
    )

    async with httpx.AsyncClient(transport=transport, base_url="http://ksadk.local") as client:
        completed = await client.post(
            "/agentengine/api/v1/GetSession",
            json={"SessionId": session.id},
        )

    assert completed.json()["Data"]["Session"]["ActiveRunStatus"] == "completed"


@pytest.mark.asyncio
async def test_session_actions_return_503_when_session_backend_unavailable(monkeypatch):
    server_app_module = importlib.import_module("ksadk.server.app")
    service = _UnavailableSessionService()

    monkeypatch.setattr(server_app_module, "resolve_session_service", lambda: service)

    transport = httpx.ASGITransport(app=server_app_module.app)
    async with httpx.AsyncClient(transport=transport, base_url="http://ksadk.local") as client:
        create_response = await client.post(
            "/agentengine/api/v1/CreateSession",
            json={"AgentId": "demo-agent", "UserId": "user-1"},
        )
        list_response = await client.post(
            "/agentengine/api/v1/ListSessions",
            json={"AgentId": "demo-agent", "UserId": "user-1"},
        )

    assert create_response.status_code == 503
    assert create_response.json()["detail"]["code"] == "session_backend_unavailable"
    assert list_response.status_code == 503
    assert list_response.json()["detail"]["code"] == "session_backend_unavailable"


@pytest.mark.asyncio
async def test_session_actions_do_not_return_inline_attachment_data_in_state(monkeypatch):
    server_app_module = importlib.import_module("ksadk.server.app")
    service = InMemorySessionService()
    session = await service.create_session(
        agent_id="demo-agent",
        user_id="user-1",
        session_id="sess-inline-state",
    )
    await service.update_state(
        agent_id="demo-agent",
        user_id="user-1",
        session_id=session.id,
        scope="session",
        state_delta={
            "__ksadk_attachment_context__": {
                "attachments": [
                    {
                        "display_name": "photo.png",
                        "mime_type": "image/png",
                        "transport": "inline",
                        "data": base64.b64encode(b"image bytes").decode("ascii"),
                        "size_bytes": 11,
                    }
                ],
                "attachment_results": [
                    {
                        "display_name": "photo.png",
                        "mime_type": "image/png",
                        "transport": "inline",
                        "text": "识别出的文字",
                        "text_excerpt": "识别出的文字",
                    }
                ],
            }
        },
    )

    monkeypatch.setattr(server_app_module, "resolve_session_service", lambda: service)

    transport = httpx.ASGITransport(app=server_app_module.app)
    async with httpx.AsyncClient(transport=transport, base_url="http://ksadk.local") as client:
        listed = await client.post(
            "/agentengine/api/v1/ListSessions",
            json={"AgentId": "demo-agent", "UserId": "user-1"},
        )
        fetched = await client.post(
            "/agentengine/api/v1/GetSession",
            json={"SessionId": session.id},
        )

    assert listed.status_code == 200
    assert fetched.status_code == 200
    for payload in (
        listed.json()["Data"]["Sessions"][0],
        fetched.json()["Data"]["Session"],
    ):
        state_context = payload["State"]["__ksadk_attachment_context__"]
        attachment = state_context["attachments"][0]
        assert attachment == {
            "display_name": "photo.png",
            "mime_type": "image/png",
            "transport": "inline",
            "size_bytes": 11,
        }
        assert "data" not in json.dumps(state_context, ensure_ascii=False)
        assert state_context["attachment_results"][0]["text_excerpt"] == "识别出的文字"
        assert "text" not in state_context["attachment_results"][0]


@pytest.mark.asyncio
async def test_local_feedback_actions_upsert_get_and_delete(monkeypatch):
    server_app_module = importlib.import_module("ksadk.server.app")
    service = InMemorySessionService()
    session = await service.create_session(
        agent_id="demo-agent",
        user_id="user-1",
        session_id="sess-local-feedback",
    )
    assistant_event = await service.append_event(
        session.id,
        SessionEvent.from_dict(
            {
                "author": "demo-agent",
                "event_type": "assistant_message",
                "content": {"role": "model", "parts": [{"text": "assistant says hi"}]},
                "metadata": {
                    "response_id": "resp_local_feedback",
                    "trace_id": "trace-local",
                    "root_span_id": "span-local",
                },
            },
            session_id=session.id,
        ),
    )

    monkeypatch.setattr(server_app_module, "resolve_session_service", lambda: service)

    transport = httpx.ASGITransport(app=server_app_module.app)
    async with httpx.AsyncClient(transport=transport, base_url="http://ksadk.local") as client:
        created = await client.post(
            "/agentengine/api/v1/UpsertResponseFeedback",
            json={
                "AgentId": "demo-agent",
                "SessionId": session.id,
                "ResponseId": "resp_local_feedback",
                "EventId": assistant_event.id,
                "Rating": "down",
                "Comment": "不够具体",
            },
        )
        fetched = await client.post(
            "/agentengine/api/v1/GetResponseFeedback",
            json={
                "AgentId": "demo-agent",
                "SessionId": session.id,
                "ResponseId": "resp_local_feedback",
            },
        )
        deleted = await client.post(
            "/agentengine/api/v1/DeleteResponseFeedback",
            json={
                "AgentId": "demo-agent",
                "SessionId": session.id,
                "ResponseId": "resp_local_feedback",
            },
        )
        fetched_after_delete = await client.post(
            "/agentengine/api/v1/GetResponseFeedback",
            json={
                "AgentId": "demo-agent",
                "SessionId": session.id,
                "ResponseId": "resp_local_feedback",
            },
        )

    assert created.status_code == 200
    feedback = created.json()["Data"]["Feedback"]
    assert feedback["AgentId"] == "demo-agent"
    assert feedback["SessionId"] == session.id
    assert feedback["ResponseId"] == "resp_local_feedback"
    assert feedback["EventId"] == assistant_event.id
    assert feedback["Rating"] == "down"
    assert feedback["Comment"] == "不够具体"
    assert feedback["TraceId"] == "trace-local"
    assert feedback["RootSpanId"] == "span-local"

    assert fetched.status_code == 200
    assert fetched.json()["Data"]["Feedback"]["Rating"] == "down"
    assert deleted.status_code == 200
    assert deleted.json()["Data"] == {"Deleted": True}
    assert fetched_after_delete.status_code == 200
    assert fetched_after_delete.json()["Data"]["Feedback"] is None


@pytest.mark.asyncio
async def test_run_sse_stream_emits_authoritative_final_event_when_output_overrides_partials(
    monkeypatch,
):
    server_app_module = importlib.import_module("ksadk.server.app")
    service = InMemorySessionService()
    runner = _OverrideStreamingRunner()

    monkeypatch.setattr(server_app_module, "resolve_session_service", lambda: service)
    server_app_module.set_runner(runner)

    transport = httpx.ASGITransport(app=server_app_module.app)
    async with httpx.AsyncClient(transport=transport, base_url="http://ksadk.local") as client:
        response = await client.post(
            "/run_sse",
            json=AgentRunRequest(
                appName="demo-agent",
                userId="user-1",
                sessionId=None,
                newMessage={"role": "user", "parts": [{"text": "hello"}]},
                streaming=True,
            ).model_dump(),
        )

    assert response.status_code == 200
    payloads = _sse_payloads(response.text)
    # Ordinary runner text deltas are the final-answer stream. The terminal
    # snapshot authoritatively replaces partial text on the same message item.
    assert [
        payload.get("delta") or payload.get("content", {}).get("parts", [{}])[0].get("text", "")
        for payload in payloads
    ] == [
        "hel",
        "lo",
        "goodbye",
    ]
    assert payloads[0]["partial"] is True
    assert payloads[1]["partial"] is True
    assert "partial" not in payloads[2]

    session_id = payloads[-1]["sessionId"]
    events = await service.get_events(session_id)
    # canonical switch: authors are framework(ksadk) for canonical events,
    # agent_id for projected run_status. Text deltas and the final snapshot
    # share one item.started/item.updated/item.completed lifecycle.
    assert [event.author for event in events] == [
        "user",
        "ksadk",
        "demo-agent",
        "ksadk",
        "ksadk",
        "ksadk",
        "ksadk",
        "ksadk",
        "demo-agent",
    ]
    assert [event.event_type for event in events] == [
        "user_message",
        "run.started",
        "run_status",
        "item.started",
        "item.updated",
        "item.updated",
        "item.completed",
        "run.completed",
        "run_status",
    ]
    # final_answer item.completed carries the authoritative output text
    assert events[6].content["runtime_event"]["snapshot"]["parts"][0]["text"] == "goodbye"


@pytest.mark.asyncio
async def test_run_sse_stream_emits_compaction_status_events(monkeypatch):
    server_app_module = importlib.import_module("ksadk.server.app")
    conversation_runtime = importlib.import_module("ksadk.conversations.runtime")
    runtime_compaction = importlib.import_module("ksadk.conversations.runtime_compaction")
    model_context_module = importlib.import_module("ksadk.conversations.model_context")
    service = InMemorySessionService()
    runner = _OverrideStreamingRunner()
    session = await service.create_session(
        agent_id="demo-agent",
        user_id="user-1",
        session_id="session-with-history",
    )

    monkeypatch.setattr(server_app_module, "resolve_session_service", lambda: service)
    server_app_module.set_runner(runner)
    monkeypatch.setattr(runtime_compaction, "AUTOCOMPACT_KEEP_TAIL_GROUPS", 1)
    monkeypatch.setattr(model_context_module, "DEFAULT_CONTEXT_WINDOW_TOKENS", 30)
    monkeypatch.setattr(model_context_module, "DEFAULT_MAX_OUTPUT_TOKENS", 0)
    monkeypatch.setattr(model_context_module, "AUTOCOMPACT_SUMMARY_RESERVE_TOKENS", 0)
    monkeypatch.setattr(model_context_module, "AUTOCOMPACT_BUFFER_TOKENS", 2)

    for turn_index in range(2):
        invocation_id = f"seed-{turn_index}"
        seed_text = f"历史消息 {turn_index} " + ("很长 " * 12)
        await conversation_runtime.append_conversation_event(
            session_id=session.id,
            author="user",
            role="user",
            text=seed_text,
            invocation_id=invocation_id,
            event_type="user_message",
            session_service_provider=lambda: service,
            metadata={"agent_input": seed_text},
        )
        await conversation_runtime.append_conversation_event(
            session_id=session.id,
            author="demo-agent",
            role="model",
            text=f"历史回复 {turn_index} " + ("继续 " * 12),
            invocation_id=invocation_id,
            event_type="assistant_message",
            session_service_provider=lambda: service,
        )

    transport = httpx.ASGITransport(app=server_app_module.app)
    async with httpx.AsyncClient(transport=transport, base_url="http://ksadk.local") as client:
        response = await client.post(
            "/run_sse",
            json=AgentRunRequest(
                appName="demo-agent",
                userId="user-1",
                sessionId=session.id,
                newMessage={"role": "user", "parts": [{"text": "请继续基于历史回答"}]},
                streaming=True,
            ).model_dump(),
        )

    assert response.status_code == 200
    events = _sse_events(response.text)
    event_names = [event_name for event_name, _ in events]
    assert event_names[:2] == [
        "response.compaction.start",
        "response.compaction.done",
    ]
    assert (
        event_names.count("message") >= 1
    )  # text deltas and the authoritative terminal snapshot project one answer message

    persisted_events = await service.get_events(session.id)
    # text deltas and the terminal snapshot share one final-answer lifecycle.
    assert [event.event_type for event in persisted_events] == [
        "user_message",
        "assistant_message",
        "user_message",
        "assistant_message",
        "user_message",
        "compaction_boundary",
        "context_checkpoint",
        "context.compaction.started",
        "context.compaction.completed",
        "run.started",
        "run_status",
        "item.started",
        "item.updated",
        "item.updated",
        "item.completed",
        "run.completed",
        "run_status",
    ]


@pytest.mark.asyncio
async def test_run_sse_stream_completes_and_persists_reasoning_when_no_text_deltas(monkeypatch):
    server_app_module = importlib.import_module("ksadk.server.app")
    service = InMemorySessionService()
    runner = _ThinkingOnlyFinalRunner()

    monkeypatch.setattr(server_app_module, "resolve_session_service", lambda: service)
    server_app_module.set_runner(runner)

    transport = httpx.ASGITransport(app=server_app_module.app)
    async with httpx.AsyncClient(transport=transport, base_url="http://ksadk.local") as client:
        response = await client.post(
            "/run_sse",
            json=AgentRunRequest(
                appName="demo-agent",
                userId="user-1",
                sessionId="sess-run-sse-thinking",
                newMessage={"role": "user", "parts": [{"text": "hello"}]},
                streaming=True,
            ).model_dump(),
        )

    assert response.status_code == 200
    events = await service.get_events("sess-run-sse-thinking")
    # canonical switch: reasoning.delta → item.started+item.updated, text.completed
    # → item.completed (auto-close reasoning) + item.started+item.completed (final_answer)
    assert [event.event_type for event in events] == [
        "user_message",
        "run.started",
        "run_status",
        "item.started",
        "item.updated",
        "item.completed",
        "item.started",
        "item.completed",
        "run.completed",
        "run_status",
    ]
    # reasoning delta text is in the item.updated event
    assert events[4].content["runtime_event"]["update"]["text"] == "先想一下"
    # final_answer text is in the final item.completed event
    assert events[7].content["runtime_event"]["snapshot"]["parts"][0]["text"] == "final answer"
    assert events[-1].content["status"] == "completed"


@pytest.mark.asyncio
async def test_run_sse_prepares_runner_model_and_forwards_model_to_invoke(monkeypatch):
    server_app_module = importlib.import_module("ksadk.server.app")
    service = InMemorySessionService()
    runner = _ModelAwareRunner()

    monkeypatch.setattr(server_app_module, "resolve_session_service", lambda: service)
    server_app_module.set_runner(runner)

    transport = httpx.ASGITransport(app=server_app_module.app)
    async with httpx.AsyncClient(transport=transport, base_url="http://ksadk.local") as client:
        response = await client.post(
            "/run_sse",
            json=AgentRunRequest(
                appName="demo-agent",
                userId="user-1",
                sessionId=None,
                newMessage={"role": "user", "parts": [{"text": "hello"}]},
                streaming=False,
                model="gpt-4o",
            ).model_dump(),
        )

    assert response.status_code == 200
    assert runner.prepared_models == ["gpt-4o"]
    assert runner.calls[-1]["model"] == "gpt-4o"


@pytest.mark.asyncio
async def test_chat_completions_forwards_model_to_runner(monkeypatch):
    server_app_module = importlib.import_module("ksadk.server.app")
    service = InMemorySessionService()
    runner = _ModelAwareRunner()

    monkeypatch.setattr(server_app_module, "resolve_session_service", lambda: service)
    server_app_module.set_runner(runner)

    transport = httpx.ASGITransport(app=server_app_module.app)
    async with httpx.AsyncClient(transport=transport, base_url="http://ksadk.local") as client:
        response = await client.post(
            "/v1/chat/completions",
            json={
                "messages": [{"role": "user", "content": "hello"}],
                "stream": False,
                "model": "glm-5.1",
                "account_id": "acct-chat",
            },
        )

    assert response.status_code == 200
    assert runner.prepared_models == ["glm-5.1"]
    assert runner.calls[-1]["model"] == "glm-5.1"
    assert runner.calls[-1]["platform_context"]["account_id"] == "acct-chat"


@pytest.mark.asyncio
async def test_chat_completions_exposes_custom_metadata_to_runtime_context(monkeypatch):
    server_app_module = importlib.import_module("ksadk.server.app")
    service = InMemorySessionService()
    runner = _DummyRunner()

    monkeypatch.setattr(server_app_module, "resolve_session_service", lambda: service)
    server_app_module.set_runner(runner)

    transport = httpx.ASGITransport(app=server_app_module.app)
    async with httpx.AsyncClient(transport=transport, base_url="http://ksadk.local") as client:
        response = await client.post(
            "/v1/chat/completions",
            json={
                "messages": [{"role": "user", "content": "hello"}],
                "metadata": {
                    "tenant": "acme",
                    "trace_id": "chat-trace",
                    "agentengine": {"invocation_id": "caller-controlled"},
                },
                "stream": False,
            },
        )

    assert response.status_code == 200
    assert runner.calls[-1]["platform_context"]["metadata"] == {
        "tenant": "acme",
        "trace_id": "chat-trace",
    }


@pytest.mark.asyncio
async def test_chat_completions_stream_exposes_custom_metadata_to_runtime_context(monkeypatch):
    server_app_module = importlib.import_module("ksadk.server.app")
    service = InMemorySessionService()
    runner = _DummyRunner()

    monkeypatch.setattr(server_app_module, "resolve_session_service", lambda: service)
    server_app_module.set_runner(runner)

    transport = httpx.ASGITransport(app=server_app_module.app)
    async with httpx.AsyncClient(transport=transport, base_url="http://ksadk.local") as client:
        response = await client.post(
            "/v1/chat/completions",
            json={
                "messages": [{"role": "user", "content": "hello"}],
                "metadata": {"tenant": "acme", "trace_id": "chat-stream-trace"},
                "stream": True,
            },
        )

    assert response.status_code == 200
    assert runner.calls[-1]["platform_context"]["metadata"] == {
        "tenant": "acme",
        "trace_id": "chat-stream-trace",
    }


@pytest.mark.asyncio
async def test_chat_completions_converts_chat_content_blocks_to_runner_responses_input(monkeypatch):
    server_app_module = importlib.import_module("ksadk.server.app")
    service = InMemorySessionService()
    runner = _DummyRunner()

    monkeypatch.setattr(server_app_module, "resolve_session_service", lambda: service)
    server_app_module.set_runner(runner)

    image_url = "data:image/png;base64,aW1hZ2U="
    transport = httpx.ASGITransport(app=server_app_module.app)
    async with httpx.AsyncClient(transport=transport, base_url="http://ksadk.local") as client:
        response = await client.post(
            "/v1/chat/completions",
            json={
                "messages": [
                    {
                        "role": "user",
                        "content": [
                            {"type": "text", "text": "看图"},
                            {"type": "image_url", "image_url": {"url": image_url}},
                        ],
                    }
                ],
                "stream": False,
                "model": "gpt-4o",
            },
        )

    payload = response.json()
    assert response.status_code == 200
    assert payload["object"] == "chat.completion"
    assert payload["choices"][0]["message"]["role"] == "assistant"
    assert runner.calls[-1]["input_content"] == [
        {"type": "input_text", "text": "看图"},
        {"type": "input_image", "image_url": image_url},
    ]
    assert runner.calls[-1]["input_messages"] == [
        {
            "role": "user",
            "content": [
                {"type": "input_text", "text": "看图"},
                {"type": "input_image", "image_url": image_url},
            ],
        }
    ]
    assert runner.calls[-1]["input_parts"] == [
        {"text": "看图"},
        {
            "inlineData": {
                "data": "aW1hZ2U=",
                "mimeType": "image/png",
                "displayName": "uploaded_image",
            }
        },
    ]


@pytest.mark.asyncio
async def test_chat_completions_non_stream_preserves_response_feedback_metadata(monkeypatch):
    server_app_module = importlib.import_module("ksadk.server.app")
    openai_compat = importlib.import_module("ksadk.server.routes.openai_compat")
    runner = _ModelAwareRunner()

    async def _fake_invoke_conversation_once(**kwargs):
        return "sess-trace", {
            "output_text": "assistant says hi",
            "metadata": {
                "trace_id": "08c19ddddce0b1ddd29407dc637e1c89",
                "root_span_id": "74cc406c8e9ded4a",
            },
        }

    monkeypatch.setattr(
        openai_compat,
        "invoke_runtime_conversation_once",
        _fake_invoke_conversation_once,
    )
    server_app_module.set_runner(runner)

    transport = httpx.ASGITransport(app=server_app_module.app)
    async with httpx.AsyncClient(transport=transport, base_url="http://ksadk.local") as client:
        response = await client.post(
            "/v1/chat/completions",
            json={
                "messages": [{"role": "user", "content": "hello"}],
                "stream": False,
                "model": "glm-5.1",
            },
        )

    assert response.status_code == 200
    payload = response.json()
    assert payload["metadata"] == {
        "trace_id": "08c19ddddce0b1ddd29407dc637e1c89",
        "root_span_id": "74cc406c8e9ded4a",
    }


@pytest.mark.asyncio
async def test_chat_completions_passes_attachment_results_to_runner(monkeypatch):
    server_app_module = importlib.import_module("ksadk.server.app")
    service = InMemorySessionService()
    runner = _DummyRunner()

    monkeypatch.setattr(server_app_module, "resolve_session_service", lambda: service)
    server_app_module.set_runner(runner)

    attachment_b64 = base64.b64encode("候选人简历内容".encode("utf-8")).decode("ascii")
    transport = httpx.ASGITransport(app=server_app_module.app)
    async with httpx.AsyncClient(transport=transport, base_url="http://ksadk.local") as client:
        response = await client.post(
            "/v1/chat/completions",
            json={
                "messages": [
                    {
                        "role": "user",
                        "content": [
                            {"text": "请分析附件"},
                            {
                                "inlineData": {
                                    "displayName": "resume.txt",
                                    "mimeType": "text/plain",
                                    "data": attachment_b64,
                                }
                            },
                        ],
                    }
                ],
                "stream": False,
            },
        )

    assert response.status_code == 200
    assert runner.calls[-1]["attachment_results"] == [
        {
            "display_name": "resume.txt",
            "mime_type": "text/plain",
            "transport": "inline",
            "file_uri": "",
            "size_bytes": len("候选人简历内容".encode("utf-8")),
            "kind": "text",
            "status": "ok",
            "warnings": [],
            "extraction_method": "text_decode",
            "text_excerpt": "候选人简历内容",
            "original_text_chars": 7,
            "text_truncated": False,
            "text": "候选人简历内容",
        }
    ]


@pytest.mark.asyncio
async def test_chat_completions_reuses_prior_attachment_results_on_follow_up_turn(monkeypatch):
    server_app_module = importlib.import_module("ksadk.server.app")
    service = InMemorySessionService()
    runner = _DummyRunner()

    monkeypatch.setattr(server_app_module, "resolve_session_service", lambda: service)
    server_app_module.set_runner(runner)

    attachment_b64 = base64.b64encode("候选人简历内容".encode("utf-8")).decode("ascii")
    transport = httpx.ASGITransport(app=server_app_module.app)
    async with httpx.AsyncClient(transport=transport, base_url="http://ksadk.local") as client:
        first_response = await client.post(
            "/v1/chat/completions",
            json={
                "messages": [
                    {
                        "role": "user",
                        "content": [
                            {"text": "请分析附件"},
                            {
                                "inlineData": {
                                    "displayName": "resume.txt",
                                    "mimeType": "text/plain",
                                    "data": attachment_b64,
                                }
                            },
                        ],
                    }
                ],
                "stream": False,
            },
        )
        first_payload = first_response.json()
        session_id = first_payload["session_id"]

        second_response = await client.post(
            "/v1/chat/completions",
            json={
                "messages": [{"role": "user", "content": "继续分析"}],
                "session_id": session_id,
                "stream": False,
            },
        )

    assert first_response.status_code == 200
    assert second_response.status_code == 200
    assert runner.calls[-1]["attachment_results"] == [
        {
            "display_name": "resume.txt",
            "mime_type": "text/plain",
            "transport": "inline",
            "size_bytes": len("候选人简历内容".encode("utf-8")),
            "kind": "text",
            "status": "ok",
            "warnings": [],
            "extraction_method": "text_decode",
            "text_excerpt": "候选人简历内容",
        }
    ]


@pytest.mark.asyncio
async def test_list_agent_models_action_normalizes_default_metadata(monkeypatch):
    server_app_module = importlib.import_module("ksadk.server.app")
    real_async_client = httpx.AsyncClient
    monkeypatch.setenv("OPENAI_BASE_URL", "https://kspmas.ksyun.com/v1")
    monkeypatch.setenv("OPENAI_API_KEY", "secret-key")
    monkeypatch.setenv("OPENAI_MODEL_NAME", "glm-5.1")
    monkeypatch.setattr(
        "httpx.AsyncClient",
        lambda *args, **kwargs: _ExternalModelsAsyncClient(
            *args,
            payload={"data": [{"id": "glm-5.1"}]},
            **kwargs,
        ),
    )

    transport = httpx.ASGITransport(app=server_app_module.app)
    async with real_async_client(transport=transport, base_url="http://ksadk.local") as client:
        response = await client.post(
            "/agentengine/api/v1/ListAgentModels",
            json={"AgentId": "demo-agent"},
        )

    assert response.status_code == 200
    payload = response.json()["Data"]
    assert payload["Current"] == "glm-5.1"
    assert payload["Models"] == [
        {
            "id": "glm-5.1",
            "display_name": "glm-5.1",
            "context_window_tokens": 200000,
            "max_output_tokens": 32000,
            "auto_compact_threshold_tokens": 167000,
            "auto_compact_threshold_percentage": 84,
            "capabilities": {
                "function_calling": True,
                "structured_output": True,
                "context_caching": True,
                "multimodal_input_image": False,
                "multimodal_input_video": False,
                "multimodal_input_file": False,
            },
            "limits": {
                "context_window_tokens": 200000,
                "max_input_tokens": 200000,
                "max_output_tokens": 32000,
                "max_reasoning_tokens": 32000,
                "rpm": 500,
                "tpm": 1000000,
            },
            "pricing": {
                "online_input_per_million": 4.0,
                "online_output_per_million": 18.0,
                "batch_input_per_million": 2.0,
                "batch_output_per_million": 9.0,
                "online_cache_hit_input_per_million": 1.0,
                "batch_cache_hit_input_per_million": 1.0,
            },
        }
    ]


@pytest.mark.asyncio
async def test_list_agent_models_action_preserves_upstream_fields_and_normalizes_aliases(
    monkeypatch,
):
    server_app_module = importlib.import_module("ksadk.server.app")
    real_async_client = httpx.AsyncClient
    monkeypatch.setenv("OPENAI_BASE_URL", "https://kspmas.ksyun.com/v1")
    monkeypatch.setenv("OPENAI_MODEL_NAME", "kimi-k2.6")
    monkeypatch.setattr(
        "httpx.AsyncClient",
        lambda *args, **kwargs: _ExternalModelsAsyncClient(
            *args,
            payload={
                "data": [
                    {
                        "id": "kimi-k2.6",
                        "owned_by": "ksyun",
                        "context_length": 131072,
                        "max_tokens": 4096,
                    }
                ]
            },
            **kwargs,
        ),
    )

    transport = httpx.ASGITransport(app=server_app_module.app)
    async with real_async_client(transport=transport, base_url="http://ksadk.local") as client:
        response = await client.post(
            "/agentengine/api/v1/ListAgentModels",
            json={"AgentId": "demo-agent"},
        )

    assert response.status_code == 200
    item = response.json()["Data"]["Models"][0]
    assert item["id"] == "kimi-k2.6"
    assert item["owned_by"] == "ksyun"
    assert item["context_length"] == 131072
    assert item["max_tokens"] == 4096
    assert item["context_window_tokens"] == 131072
    assert item["max_output_tokens"] == 4096
    assert item["limits"]["context_window_tokens"] == 131072
    assert item["limits"]["max_output_tokens"] == 4096


@pytest.mark.asyncio
async def test_list_agent_models_action_normalizes_kspmas_string_token_limits(monkeypatch):
    server_app_module = importlib.import_module("ksadk.server.app")
    real_async_client = httpx.AsyncClient
    monkeypatch.setenv("OPENAI_BASE_URL", "https://kspmas.ksyun.com/v1")
    monkeypatch.setenv("OPENAI_MODEL_NAME", "glm-5.1")
    monkeypatch.setattr(
        "httpx.AsyncClient",
        lambda *args, **kwargs: _ExternalModelsAsyncClient(
            *args,
            payload={
                "data": [
                    {
                        "id": "glm-5.1",
                        "context_length": "200k",
                        "max_completion_tokens": "128k",
                        "architecture": {
                            "input_modalities": ["文字"],
                            "output_modalities": ["文字"],
                        },
                        "pricing": {
                            "prompt": "6",
                            "completion": "24",
                        },
                    },
                    {
                        "id": "deepseek-v3.2",
                        "context_length": "128",
                        "max_completion_tokens": "32",
                    },
                ]
            },
            **kwargs,
        ),
    )

    transport = httpx.ASGITransport(app=server_app_module.app)
    async with real_async_client(transport=transport, base_url="http://ksadk.local") as client:
        response = await client.post(
            "/agentengine/api/v1/ListAgentModels",
            json={"AgentId": "demo-agent"},
        )

    assert response.status_code == 200
    items = {item["id"]: item for item in response.json()["Data"]["Models"]}
    assert items["glm-5.1"]["context_window_tokens"] == 200000
    assert items["glm-5.1"]["max_output_tokens"] == 128000
    assert items["glm-5.1"]["limits"]["context_window_tokens"] == 200000
    assert items["glm-5.1"]["limits"]["max_output_tokens"] == 128000
    assert items["glm-5.1"]["auto_compact_threshold_tokens"] == 167000
    assert items["glm-5.1"]["architecture"]["input_modalities"] == ["文字"]
    assert items["glm-5.1"]["capabilities"]["multimodal_input_image"] is False
    assert items["glm-5.1"]["pricing"]["prompt"] == "6"
    assert items["deepseek-v3.2"]["context_window_tokens"] == 128000
    assert items["deepseek-v3.2"]["max_output_tokens"] == 32000
    assert items["deepseek-v3.2"]["auto_compact_threshold_tokens"] == 95000


@pytest.mark.asyncio
async def test_list_agent_models_action_without_api_base_returns_default_metadata(monkeypatch):
    server_app_module = importlib.import_module("ksadk.server.app")
    monkeypatch.delenv("OPENAI_BASE_URL", raising=False)
    monkeypatch.delenv("OPENAI_API_BASE", raising=False)
    monkeypatch.setenv("OPENAI_MODEL_NAME", "glm-5.1")

    transport = httpx.ASGITransport(app=server_app_module.app)
    async with httpx.AsyncClient(transport=transport, base_url="http://ksadk.local") as client:
        response = await client.post(
            "/agentengine/api/v1/ListAgentModels",
            json={"AgentId": "demo-agent"},
        )

    assert response.status_code == 200
    payload = response.json()["Data"]
    assert payload["Current"] == "glm-5.1"
    assert [item["id"] for item in payload["Models"]] == ["glm-5.1"]
    assert payload["Models"][0]["context_window_tokens"] == 200000
    assert payload["Models"][0]["limits"]["max_output_tokens"] == 32000


@pytest.mark.asyncio
async def test_openai_models_route_exposes_current_catalog(monkeypatch):
    server_app_module = importlib.import_module("ksadk.server.app")
    monkeypatch.delenv("OPENAI_BASE_URL", raising=False)
    monkeypatch.delenv("OPENAI_API_BASE", raising=False)
    monkeypatch.setenv("OPENAI_MODEL_NAME", "glm-5.1")
    transport = httpx.ASGITransport(app=server_app_module.app)

    async with httpx.AsyncClient(transport=transport, base_url="http://ksadk.local") as client:
        response = await client.get("/v1/models")

    assert response.status_code == 200
    payload = response.json()
    assert payload["object"] == "list"
    assert payload["current"] == "glm-5.1"
    assert [item["id"] for item in payload["data"]] == ["glm-5.1"]


@pytest.mark.asyncio
async def test_openai_models_route_hides_models_not_admitted_by_manifest(monkeypatch):
    server_app_module = importlib.import_module("ksadk.server.app")
    monkeypatch.setenv("OPENAI_MODEL_NAME", "glm-5.1")
    monkeypatch.setattr(
        "ksadk.server.routes.openai_compat._build_models_payload",
        lambda: asyncio.sleep(
            0,
            result={
                "current": "glm-5.1",
                "source": "test",
                "data": [
                    {"id": "glm-5.1"},
                    {"id": "qwen3.7-flash"},
                    {"id": "unbound-model"},
                ],
            },
        ),
    )
    monkeypatch.setattr(
        "ksadk.server.routes.openai_compat.get_runtime_execution",
        lambda: (
            object(),
            SimpleNamespace(
                config={
                    "model": "qwen3.7-flash",
                    "models": ["qwen3.7-flash", "glm-5.1"],
                }
            ),
        ),
    )
    transport = httpx.ASGITransport(app=server_app_module.app)

    async with httpx.AsyncClient(transport=transport, base_url="http://ksadk.local") as client:
        response = await client.get("/v1/models")

    assert response.status_code == 200
    assert [item["id"] for item in response.json()["data"]] == [
        "glm-5.1",
        "qwen3.7-flash",
    ]


@pytest.mark.asyncio
async def test_responses_fetches_remote_model_metadata_and_passes_to_runner(monkeypatch):
    server_app_module = importlib.import_module("ksadk.server.app")
    real_async_client = httpx.AsyncClient
    service = InMemorySessionService()
    runner = _DummyRunner()

    server_app_module.set_runner(runner, loaded=True)
    monkeypatch.setattr(server_app_module, "resolve_session_service", lambda: service)
    monkeypatch.setenv("OPENAI_BASE_URL", "https://kspmas.ksyun.com/v1")
    monkeypatch.setenv("OPENAI_API_KEY", "secret-key")
    monkeypatch.setattr(
        "httpx.AsyncClient",
        lambda *args, **kwargs: _ExternalModelsAsyncClient(
            *args,
            payload={
                "data": [
                    {
                        "id": "kimi-k2.6",
                        "architecture": {
                            "input_modalities": ["文字", "图片", "视频"],
                            "output_modalities": ["文字"],
                        },
                    }
                ]
            },
            **kwargs,
        ),
    )

    transport = httpx.ASGITransport(app=server_app_module.app)
    async with real_async_client(transport=transport, base_url="http://ksadk.local") as client:
        response = await client.post(
            "/v1/responses",
            json={
                "model": "kimi-k2.6",
                "input": "请分析图片",
                "stream": False,
            },
        )

    assert response.status_code == 200
    assert runner.calls[0]["model_metadata"]["id"] == "kimi-k2.6"
    assert runner.calls[0]["model_metadata"]["architecture"]["input_modalities"] == [
        "文字",
        "图片",
        "视频",
    ]
    assert runner.calls[0]["model_metadata"]["capabilities"]["multimodal_input_image"] is True


@pytest.mark.asyncio
async def test_responses_uses_official_conversation_as_runtime_session(monkeypatch):
    server_app_module = importlib.import_module("ksadk.server.app")
    service = InMemorySessionService()
    runner = _DummyRunner()

    monkeypatch.setattr(server_app_module, "resolve_session_service", lambda: service)
    server_app_module.set_runner(runner)

    transport = httpx.ASGITransport(app=server_app_module.app)
    async with httpx.AsyncClient(transport=transport, base_url="http://ksadk.local") as client:
        response = await client.post(
            "/v1/responses",
            json={
                "input": "hello",
                "conversation": "conv-a",
                "safety_identifier": "user-a",
                "account_id": "acct-a",
                "stream": False,
            },
        )

    assert response.status_code == 200
    payload = response.json()
    assert payload["session_id"] == "conv-a"
    session = await service.get_session("conv-a")
    assert session is not None
    assert session.user_id == "user-a"
    assert runner.calls[-1]["session_id"] == "conv-a"
    assert runner.calls[-1]["platform_context"]["user_id"] == "user-a"
    assert runner.calls[-1]["platform_context"]["account_id"] == "acct-a"


@pytest.mark.asyncio
async def test_responses_preserves_public_metadata_without_internal_fields(monkeypatch):
    server_app_module = importlib.import_module("ksadk.server.app")
    service = InMemorySessionService()
    runner = _DummyRunner()

    monkeypatch.setattr(server_app_module, "resolve_session_service", lambda: service)
    server_app_module.set_runner(runner)

    custom_metadata = {"tenant": "acme", "trace_id": "caller-trace"}
    transport = httpx.ASGITransport(app=server_app_module.app)
    async with httpx.AsyncClient(transport=transport, base_url="http://ksadk.local") as client:
        response = await client.post(
            "/v1/responses",
            json={
                "input": "hello",
                "metadata": custom_metadata,
                "previous_response_id": "resp-previous",
                "stream": False,
            },
        )

    assert response.status_code == 200
    assert response.json()["metadata"] == custom_metadata
    assert runner.calls[-1]["previous_response_id"] == "resp-previous"
    assert runner.calls[-1]["platform_context"]["metadata"] == custom_metadata


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "metadata",
    [
        {f"key-{index}": str(index) for index in range(17)},
        {"k" * 65: "value"},
        {"key": "v" * 513},
        {"key": 1},
        {"biz": {"order_id": "o-9"}},
    ],
)
async def test_responses_rejects_metadata_outside_official_limits(monkeypatch, metadata):
    server_app_module = importlib.import_module("ksadk.server.app")
    service = InMemorySessionService()
    runner = _DummyRunner()

    monkeypatch.setattr(server_app_module, "resolve_session_service", lambda: service)
    server_app_module.set_runner(runner)

    transport = httpx.ASGITransport(app=server_app_module.app)
    async with httpx.AsyncClient(transport=transport, base_url="http://ksadk.local") as client:
        response = await client.post(
            "/v1/responses",
            json={
                "input": "hello",
                "metadata": metadata,
                "stream": False,
            },
        )

    assert response.status_code == 422
    assert runner.calls == []


@pytest.mark.asyncio
async def test_responses_uses_runtime_agent_id_for_hosted_session_lifecycle(monkeypatch):
    server_app_module = importlib.import_module("ksadk.server.app")
    service = InMemorySessionService()
    runner = _CheckpointMetadataRunner()

    monkeypatch.setenv("AGENT_RUNTIME_ID", "ar-hosted-runtime")
    monkeypatch.setattr(server_app_module, "resolve_session_service", lambda: service)
    server_app_module.set_runner(runner)

    transport = httpx.ASGITransport(app=server_app_module.app)
    async with httpx.AsyncClient(transport=transport, base_url="http://ksadk.local") as client:
        response = await client.post(
            "/v1/responses",
            json={
                "input": "hello",
                "conversation": "conv-hosted",
                "stream": False,
            },
        )
        checkpoints_response = await client.post(
            "/agentengine/api/v1/ListSessionCheckpoints",
            json={"AgentId": "ar-hosted-runtime", "SessionId": "conv-hosted"},
        )

    assert response.status_code == 200
    session = await service.get_session("conv-hosted")
    assert session is not None
    assert session.agent_id == "ar-hosted-runtime"
    assert checkpoints_response.status_code == 200
    checkpoints = checkpoints_response.json()["Data"]["Checkpoints"]
    # canonical switch: run_id is now adapter-generated (UUID-style), not
    # the runner metadata's run_id. CheckpointId still comes from runner.
    assert len(checkpoints) >= 1
    assert checkpoints[0]["CheckpointId"] == "ckpt-hosted"


@pytest.mark.asyncio
async def test_responses_accepts_agentengine_checkpoint_resume_input(monkeypatch):
    server_app_module = importlib.import_module("ksadk.server.app")
    conversation_runtime = importlib.import_module("ksadk.conversations.runtime")
    service = InMemorySessionService()
    runner = _CheckpointResumeRunner()

    await service.create_session(agent_id="demo-agent", user_id="user-a", session_id="conv-resume")
    monkeypatch.setattr(server_app_module, "resolve_session_service", lambda: service)
    server_app_module.set_runner(runner)
    await conversation_runtime.append_run_checkpoint_event(
        session_id="conv-resume",
        author="demo-agent",
        run_id="run-1",
        checkpoint_id="ckpt-1",
        framework="langgraph",
        framework_ref={
            "langgraph": {
                "thread_id": "tenant:agent:conv-resume",
                "checkpoint_id": "ckpt-1",
            }
        },
        invocation_id="inv-checkpoint",
        session_service_provider=lambda: service,
    )

    transport = httpx.ASGITransport(app=server_app_module.app)
    async with httpx.AsyncClient(transport=transport, base_url="http://ksadk.local") as client:
        response = await client.post(
            "/v1/responses",
            json={
                "input": [
                    {
                        "type": "agentengine.resume_checkpoint",
                        "run_id": "run-1",
                        "checkpoint_id": "ckpt-1",
                        "resume_attempt_id": "resume-1",
                        "framework": "langgraph",
                        "framework_ref": {
                            "langgraph": {
                                "thread_id": "forged-client-thread",
                                "checkpoint_id": "forged-client-checkpoint",
                            }
                        },
                    }
                ],
                "conversation": "conv-resume",
                "safety_identifier": "user-a",
                "metadata": {"tenant": "acme", "trace_id": "responses-resume-trace"},
                "stream": False,
            },
        )

    assert response.status_code == 200
    payload = response.json()
    assert payload["metadata"] == {
        "tenant": "acme",
        "trace_id": "responses-resume-trace",
    }
    assert runner.calls[-1]["checkpoint_resume"] is True
    assert runner.calls[-1]["run_id"] == "run-1"
    assert runner.calls[-1]["framework_ref"]["langgraph"]["thread_id"] == "tenant:agent:conv-resume"
    assert runner.calls[-1]["framework_ref"]["langgraph"]["checkpoint_id"] == "ckpt-1"
    assert runner.calls[-1]["platform_context"]["metadata"] == payload["metadata"]
    events = await service.get_events("conv-resume")
    assert [event.event_type for event in events] == [
        "run_checkpoint",
        "run_resume",
        "run_status",
        "run.started",
        "run_status",
        # canonical switch: text.completed → item.started + item.completed
        "item.started",
        "item.completed",
        "run.completed",
        "run_status",
    ]
    # resume 现在会先写 run_status(resuming) 再写 run_status(in_progress)
    assert [event.content["status"] for event in events if event.event_type == "run_status"] == [
        "resuming",
        "in_progress",
        "completed",
    ]
    assert len([event for event in events if event.event_type == "run_checkpoint"]) == 1


@pytest.mark.asyncio
async def test_responses_rejects_agentengine_checkpoint_resume_without_server_checkpoint(
    monkeypatch,
):
    server_app_module = importlib.import_module("ksadk.server.app")
    service = InMemorySessionService()
    runner = _CheckpointResumeRunner()

    await service.create_session(
        agent_id="demo-agent", user_id="user-a", session_id="conv-resume-missing"
    )
    monkeypatch.setattr(server_app_module, "resolve_session_service", lambda: service)
    server_app_module.set_runner(runner)

    transport = httpx.ASGITransport(app=server_app_module.app)
    async with httpx.AsyncClient(transport=transport, base_url="http://ksadk.local") as client:
        response = await client.post(
            "/v1/responses",
            json={
                "input": [
                    {
                        "type": "agentengine.resume_checkpoint",
                        "run_id": "run-1",
                        "checkpoint_id": "ckpt-1",
                        "framework": "langgraph",
                        "framework_ref": {
                            "langgraph": {
                                "thread_id": "client-only-thread",
                                "checkpoint_id": "ckpt-1",
                            }
                        },
                    }
                ],
                "conversation": "conv-resume-missing",
                "safety_identifier": "user-a",
                "stream": False,
            },
        )

    assert response.status_code == 404
    assert runner.calls == []
    assert await service.get_events("conv-resume-missing") == []


@pytest.mark.asyncio
async def test_stream_responses_checkpoint_resume_rejects_concurrent_resume_for_same_run(
    monkeypatch,
):
    server_app_module = importlib.import_module("ksadk.server.app")
    conversation_runtime = importlib.import_module("ksadk.conversations.runtime")
    service = InMemorySessionService()
    runner = _CancellableStreamingRunner()

    await service.create_session(
        agent_id="demo-agent", user_id="user-a", session_id="conv-resume-stream"
    )
    monkeypatch.setattr(server_app_module, "resolve_session_service", lambda: service)
    server_app_module.set_runner(runner)
    await conversation_runtime.append_run_checkpoint_event(
        session_id="conv-resume-stream",
        author="demo-agent",
        run_id="run-1",
        checkpoint_id="ckpt-1",
        framework="langgraph",
        framework_ref={
            "langgraph": {
                "thread_id": "tenant:agent:conv-resume-stream",
                "checkpoint_id": "ckpt-1",
            }
        },
        invocation_id="inv-checkpoint",
        session_service_provider=lambda: service,
    )

    original_detached_streaming_response = server_app_module._detached_streaming_response

    def start_detached_stream_and_return_accepted(source, *, invocation_id=None, **kwargs):
        original_detached_streaming_response(source, invocation_id=invocation_id, **kwargs)
        return Response(status_code=202)

    monkeypatch.setattr(
        server_app_module,
        "_detached_streaming_response",
        start_detached_stream_and_return_accepted,
    )

    resume_input = {
        "type": "agentengine.resume_checkpoint",
        "run_id": "run-1",
        "checkpoint_id": "ckpt-1",
        "resume_attempt_id": "resume-1",
        "framework": "langgraph",
        "framework_ref": {
            "langgraph": {
                "thread_id": "forged-client-thread",
                "checkpoint_id": "forged-client-checkpoint",
            }
        },
    }
    transport = httpx.ASGITransport(app=server_app_module.app)
    async with httpx.AsyncClient(transport=transport, base_url="http://ksadk.local") as client:
        first_response = await client.post(
            "/v1/responses",
            json={
                "input": [resume_input],
                "conversation": "conv-resume-stream",
                "safety_identifier": "user-a",
                "metadata": {"agentengine": {"invocation_id": "responses-resume-1"}},
                "stream": True,
            },
        )
        second_response = await client.post(
            "/v1/responses",
            json={
                "input": [{**resume_input, "resume_attempt_id": "resume-2"}],
                "conversation": "conv-resume-stream",
                "safety_identifier": "user-a",
                "metadata": {"agentengine": {"invocation_id": "responses-resume-2"}},
                "stream": True,
            },
        )

    assert first_response.status_code == 202
    assert second_response.status_code == 409
    detail = second_response.json()["detail"]
    assert detail["code"] == "resume_already_running"
    # 409 detail 字段契约：snake_case（与 checkpoint_not_resumable 对齐）
    assert isinstance(detail["session_id"], str) and detail["session_id"]
    assert isinstance(detail["invocation_id"], str) and detail["invocation_id"]
    assert isinstance(detail["run_id"], str) and detail["run_id"]


@pytest.mark.asyncio
async def test_run_agent_responses_checkpoint_resume_resolves_framework_ref_from_server(
    monkeypatch,
):
    server_app_module = importlib.import_module("ksadk.server.app")
    conversation_runtime = importlib.import_module("ksadk.conversations.runtime")
    service = InMemorySessionService()
    runner = _CheckpointResumeRunner()

    await service.create_session(
        agent_id="demo-agent", user_id="user-1", session_id="sess-runagent-resume"
    )
    monkeypatch.setattr(server_app_module, "resolve_session_service", lambda: service)
    server_app_module.set_runner(runner)
    await conversation_runtime.append_run_checkpoint_event(
        session_id="sess-runagent-resume",
        author="demo-agent",
        run_id="run-1",
        checkpoint_id="ckpt-1",
        framework="langgraph",
        framework_ref={
            "langgraph": {
                "thread_id": "tenant:agent:sess-runagent-resume",
                "checkpoint_id": "ckpt-1",
            }
        },
        invocation_id="inv-checkpoint",
        session_service_provider=lambda: service,
    )

    transport = httpx.ASGITransport(app=server_app_module.app)
    async with httpx.AsyncClient(transport=transport, base_url="http://ksadk.local") as client:
        response = await client.post(
            "/agentengine/api/v1/RunAgent",
            json={
                "AgentId": "demo-agent",
                "SessionId": "sess-runagent-resume",
                "UserId": "user-1",
                "ApiFormat": "responses",
                "Stream": False,
                "Metadata": {"tenant": "acme", "trace_id": "runagent-resume-trace"},
                "ResponsesInput": [
                    {
                        "type": "agentengine.resume_checkpoint",
                        "run_id": "run-1",
                        "checkpoint_id": "ckpt-1",
                        "resume_attempt_id": "resume-1",
                        "framework": "langgraph",
                        "framework_ref": {
                            "langgraph": {
                                "thread_id": "forged-client-thread",
                                "checkpoint_id": "forged-client-checkpoint",
                            }
                        },
                    }
                ],
            },
        )

    assert response.status_code == 200
    # canonical switch: runner metadata's agentengine block is no longer
    # auto-forwarded to the response metadata. Verify framework_ref resolution
    # at the runner input level instead.
    assert (
        runner.calls[-1]["framework_ref"]["langgraph"]["thread_id"]
        == "tenant:agent:sess-runagent-resume"
    )
    assert runner.calls[-1]["platform_context"]["metadata"] == {
        "tenant": "acme",
        "trace_id": "runagent-resume-trace",
    }


@pytest.mark.asyncio
async def test_run_agent_stream_checkpoint_resume_rejects_concurrent_resume_for_same_run(
    monkeypatch,
):
    server_app_module = importlib.import_module("ksadk.server.app")
    conversation_runtime = importlib.import_module("ksadk.conversations.runtime")
    service = InMemorySessionService()
    runner = _CancellableStreamingRunner()

    await service.create_session(
        agent_id="demo-agent",
        user_id="user-1",
        session_id="sess-runagent-resume-concurrent",
    )
    monkeypatch.setattr(server_app_module, "resolve_session_service", lambda: service)
    server_app_module.set_runner(runner)
    await conversation_runtime.append_run_checkpoint_event(
        session_id="sess-runagent-resume-concurrent",
        author="demo-agent",
        run_id="run-1",
        checkpoint_id="ckpt-1",
        framework="langgraph",
        framework_ref={
            "langgraph": {
                "thread_id": "tenant:agent:sess-runagent-resume-concurrent",
                "checkpoint_id": "ckpt-1",
            }
        },
        invocation_id="inv-checkpoint",
        session_service_provider=lambda: service,
    )

    original_detached_streaming_response = server_app_module._detached_streaming_response

    def start_detached_stream_and_return_accepted(source, *, invocation_id=None, **kwargs):
        original_detached_streaming_response(source, invocation_id=invocation_id, **kwargs)
        return Response(status_code=202)

    monkeypatch.setattr(
        server_app_module,
        "_detached_streaming_response",
        start_detached_stream_and_return_accepted,
    )

    resume_input = [
        {
            "type": "agentengine.resume_checkpoint",
            "run_id": "run-1",
            "checkpoint_id": "ckpt-1",
            "resume_attempt_id": "resume-1",
            "framework": "langgraph",
            "framework_ref": {
                "langgraph": {
                    "thread_id": "forged-client-thread",
                    "checkpoint_id": "forged-client-checkpoint",
                }
            },
        }
    ]
    transport = httpx.ASGITransport(app=server_app_module.app)
    async with httpx.AsyncClient(transport=transport, base_url="http://ksadk.local") as client:
        first_response = await client.post(
            "/agentengine/api/v1/RunAgent",
            json={
                "AgentId": "demo-agent",
                "SessionId": "sess-runagent-resume-concurrent",
                "UserId": "user-1",
                "ApiFormat": "responses",
                "Stream": True,
                "InvocationId": "runagent-resume-1",
                "ResponsesInput": resume_input,
            },
        )
        second_response = await client.post(
            "/agentengine/api/v1/RunAgent",
            json={
                "AgentId": "demo-agent",
                "SessionId": "sess-runagent-resume-concurrent",
                "UserId": "user-1",
                "ApiFormat": "responses",
                "Stream": True,
                "InvocationId": "runagent-resume-2",
                "ResponsesInput": resume_input,
            },
        )

    assert first_response.status_code == 202
    assert second_response.status_code == 409
    assert second_response.json()["detail"]["code"] == "resume_already_running"


@pytest.mark.asyncio
async def test_responses_accepts_official_conversation_object(monkeypatch):
    server_app_module = importlib.import_module("ksadk.server.app")
    service = InMemorySessionService()
    runner = _DummyRunner()

    monkeypatch.setattr(server_app_module, "resolve_session_service", lambda: service)
    server_app_module.set_runner(runner)

    transport = httpx.ASGITransport(app=server_app_module.app)
    async with httpx.AsyncClient(transport=transport, base_url="http://ksadk.local") as client:
        response = await client.post(
            "/v1/responses",
            json={
                "input": "hello",
                "conversation": {"id": "conv-object"},
                "safety_identifier": "user-object",
                "stream": False,
            },
        )

    assert response.status_code == 200
    assert response.json()["session_id"] == "conv-object"
    session = await service.get_session("conv-object")
    assert session is not None
    assert session.user_id == "user-object"


@pytest.mark.asyncio
async def test_responses_uses_agentengine_metadata_invocation_id(monkeypatch):
    server_app_module = importlib.import_module("ksadk.server.app")
    service = InMemorySessionService()
    runner = _DummyRunner()

    monkeypatch.setattr(server_app_module, "resolve_session_service", lambda: service)
    server_app_module.set_runner(runner)

    transport = httpx.ASGITransport(app=server_app_module.app)
    async with httpx.AsyncClient(transport=transport, base_url="http://ksadk.local") as client:
        response = await client.post(
            "/v1/responses",
            json={
                "input": "hello",
                "conversation": "conv-invocation",
                "metadata": {"agentengine": {"invocation_id": "run-known-invocation"}},
                "stream": False,
            },
        )

    assert response.status_code == 200
    events = await service.get_events("conv-invocation")
    assert events[0].invocation_id == "run-known-invocation"


@pytest.mark.asyncio
async def test_stream_responses_uses_agentengine_metadata_invocation_id(monkeypatch):
    server_app_module = importlib.import_module("ksadk.server.app")
    service = InMemorySessionService()
    runner = _DummyRunner()

    monkeypatch.setattr(server_app_module, "resolve_session_service", lambda: service)
    server_app_module.set_runner(runner)

    transport = httpx.ASGITransport(app=server_app_module.app)
    async with httpx.AsyncClient(transport=transport, base_url="http://ksadk.local") as client:
        async with client.stream(
            "POST",
            "/v1/responses",
            json={
                "input": "hello",
                "conversation": "conv-stream-invocation",
                "metadata": {"agentengine": {"invocation_id": "run-known-stream"}},
                "stream": True,
            },
        ) as response:
            chunks = []
            assert response.status_code == 200
            async for _line in response.aiter_lines():
                chunks.append(_line)

    events = await service.get_events("conv-stream-invocation")
    assert events, chunks
    assert events[0].invocation_id == "run-known-stream"


@pytest.mark.asyncio
async def test_stream_responses_registers_invocation_for_cancel_run(monkeypatch):
    server_app_module = importlib.import_module("ksadk.server.app")
    service = InMemorySessionService()
    runner = _CancellableStreamingRunner()
    invocation_id = "run-responses-cancel"
    captured_invocations: list[str | None] = []

    monkeypatch.setattr(server_app_module, "resolve_session_service", lambda: service)
    server_app_module.set_runner(runner)

    def fake_detached_streaming_response(source, *, invocation_id=None, **kwargs):
        del kwargs
        captured_invocations.append(invocation_id)
        return Response(status_code=202)

    monkeypatch.setattr(
        server_app_module, "_detached_streaming_response", fake_detached_streaming_response
    )
    response = await server_app_module.responses(
        server_app_module.ResponsesRequest(
            input="hello",
            conversation="conv-stream-cancel",
            metadata={"agentengine": {"invocation_id": invocation_id}},
            stream=True,
        )
    )

    assert response.status_code == 202
    assert captured_invocations == [invocation_id]


@pytest.mark.asyncio
async def test_responses_uses_deprecated_user_when_safety_identifier_missing(monkeypatch):
    server_app_module = importlib.import_module("ksadk.server.app")
    service = InMemorySessionService()
    runner = _DummyRunner()

    monkeypatch.setattr(server_app_module, "resolve_session_service", lambda: service)
    server_app_module.set_runner(runner)

    transport = httpx.ASGITransport(app=server_app_module.app)
    async with httpx.AsyncClient(transport=transport, base_url="http://ksadk.local") as client:
        response = await client.post(
            "/v1/responses",
            json={
                "input": "hello",
                "conversation": "conv-user",
                "user": "deprecated-user",
                "stream": False,
            },
        )

    assert response.status_code == 200
    session = await service.get_session("conv-user")
    assert session is not None
    assert session.user_id == "deprecated-user"


@pytest.mark.asyncio
async def test_stream_responses_user_and_account_reach_platform_context(monkeypatch):
    service = InMemorySessionService()
    runner = _DummyRunner()

    chunks = [
        chunk
        async for chunk in conversation.stream_responses_conversation_turn(
            runner=runner,
            agent_id="demo-agent",
            user_id="ui-user-1",
            messages=[{"role": "user", "content": "hello"}],
            session_id="sess-hosted-stream",
            model=None,
            account_id="acct-1",
            prepare_runner=lambda _runner, _model: None,
            session_service_provider=lambda: service,
        )
    ]

    session = await service.get_session("sess-hosted-stream")
    assert session is not None
    assert session.user_id == "ui-user-1"
    assert runner.calls, chunks
    platform_context = runner.calls[-1]["platform_context"]
    assert platform_context["user_id"] == "ui-user-1"
    assert platform_context["account_id"] == "acct-1"
    assert platform_context["session_id"] == "sess-hosted-stream"


@pytest.mark.asyncio
async def test_responses_rejects_conflicting_conversation_and_legacy_session_id(monkeypatch):
    server_app_module = importlib.import_module("ksadk.server.app")
    service = InMemorySessionService()
    runner = _DummyRunner()

    monkeypatch.setattr(server_app_module, "resolve_session_service", lambda: service)
    server_app_module.set_runner(runner)

    transport = httpx.ASGITransport(app=server_app_module.app)
    async with httpx.AsyncClient(transport=transport, base_url="http://ksadk.local") as client:
        response = await client.post(
            "/v1/responses",
            json={
                "input": "hello",
                "conversation": "conv-a",
                "session_id": "legacy-b",
                "stream": False,
            },
        )

    assert response.status_code == 400
    assert "conversation" in response.text
    assert "session_id" in response.text


@pytest.mark.asyncio
async def test_responses_rejects_conversation_with_previous_response_id(monkeypatch):
    server_app_module = importlib.import_module("ksadk.server.app")
    service = InMemorySessionService()
    runner = _DummyRunner()

    monkeypatch.setattr(server_app_module, "resolve_session_service", lambda: service)
    server_app_module.set_runner(runner)

    transport = httpx.ASGITransport(app=server_app_module.app)
    async with httpx.AsyncClient(transport=transport, base_url="http://ksadk.local") as client:
        response = await client.post(
            "/v1/responses",
            json={
                "input": "hello",
                "conversation": "conv-a",
                "previous_response_id": "resp_previous",
                "stream": False,
            },
        )

    assert response.status_code == 400
    assert "conversation" in response.text
    assert "previous_response_id" in response.text


@pytest.mark.asyncio
async def test_responses_legacy_session_id_still_works(monkeypatch):
    server_app_module = importlib.import_module("ksadk.server.app")
    service = InMemorySessionService()
    runner = _DummyRunner()

    monkeypatch.setattr(server_app_module, "resolve_session_service", lambda: service)
    server_app_module.set_runner(runner)

    transport = httpx.ASGITransport(app=server_app_module.app)
    async with httpx.AsyncClient(transport=transport, base_url="http://ksadk.local") as client:
        response = await client.post(
            "/v1/responses",
            json={
                "input": "hello",
                "session_id": "legacy-session",
                "stream": False,
            },
        )

    assert response.status_code == 200
    assert response.json()["session_id"] == "legacy-session"
    session = await service.get_session("legacy-session")
    assert session is not None
    assert session.user_id == "user"


@pytest.mark.asyncio
async def test_responses_events_are_visible_through_runtime_local_list_session_events(monkeypatch):
    server_app_module = importlib.import_module("ksadk.server.app")
    service = InMemorySessionService()
    runner = _DummyRunner()

    monkeypatch.setattr(server_app_module, "resolve_session_service", lambda: service)
    server_app_module.set_runner(runner)

    transport = httpx.ASGITransport(app=server_app_module.app)
    async with httpx.AsyncClient(transport=transport, base_url="http://ksadk.local") as client:
        run_response = await client.post(
            "/v1/responses",
            json={
                "input": "hello",
                "conversation": "conv-events",
                "safety_identifier": "user-events",
                "stream": False,
            },
        )
        events_response = await client.post(
            "/agentengine/api/v1/ListSessionEvents",
            json={"SessionId": "conv-events"},
        )

    assert run_response.status_code == 200
    assert events_response.status_code == 200
    events = events_response.json()["Data"]["Events"]
    # canonical switch: text.completed → item.completed, author=framework(ksadk)
    message_events = [
        event for event in events if event["EventType"] in {"user_message", "item.completed"}
    ]
    assert [event["Author"] for event in message_events] == ["ksadk", "user"]
    assert (
       message_events[0]["Content"]["runtime_event"]["snapshot"]["parts"][0]["text"]
       == "assistant says hi"
    )
    assert message_events[1]["Content"]["parts"][0]["text"] == "hello"
    # canonical events should now also have Content.parts[0].text injected
    assert message_events[0]["Content"]["parts"][0]["text"] == "assistant says hi"


def _canonical_event_content(payload: dict) -> dict:
    """Wrap a canonical runtime event payload in the session_event content shape."""
    return {"runtime_event": payload}


def test_derive_display_text_covers_canonical_event_types():
    """_derive_display_text extracts Content.parts[0].text for each canonical type."""
    from ksadk.server.routes.projection import _derive_display_text

    # item.completed + message: extract text from snapshot.parts
    assert _derive_display_text(_canonical_event_content({
        "event_type": "item.completed",
        "item_kind": "message",
        "snapshot": {"parts": [{"content_type": "text", "part_id": "p1", "text": "hello world"}]},
    })) == "hello world"

    # item.completed + tool_result: extract result (truncated)
    result_text = _derive_display_text(_canonical_event_content({
        "event_type": "item.completed",
        "item_kind": "tool_result",
        "snapshot": {"parts": [{"content_type": "tool_result", "part_id": "p1", "call_id": "c1", "result": "done"}]},
    }))
    assert result_text == "done"

    # item.completed + tool_call: show tool name
    assert _derive_display_text(_canonical_event_content({
        "event_type": "item.completed",
        "item_kind": "tool_call",
        "snapshot": {"parts": [{"content_type": "tool_call", "part_id": "p1", "call_id": "c1", "name": "search", "arguments": {}}]},
    })) == "工具调用完成：search"

    # item.updated + message: pass through update.text
    assert _derive_display_text(_canonical_event_content({
        "event_type": "item.updated",
        "item_kind": "message",
        "update": {"content_type": "text", "part_id": "p1", "text": "delta"},
    })) == "delta"

    # item.updated + reasoning: pass through update.text
    assert _derive_display_text(_canonical_event_content({
        "event_type": "item.updated",
        "item_kind": "reasoning",
        "update": {"content_type": "text", "part_id": "p1", "text": "thinking..."},
    })) == "thinking..."

    # item.updated + tool_call: show tool name
    assert _derive_display_text(_canonical_event_content({
        "event_type": "item.updated",
        "item_kind": "tool_call",
        "update": {"content_type": "tool_call", "part_id": "p1", "call_id": "c1", "name": "search", "arguments": {}},
    })) == "调用工具：search"

    # item.started + tool_call: show tool name from initial
    assert _derive_display_text(_canonical_event_content({
        "event_type": "item.started",
        "item_kind": "tool_call",
        "initial": {"parts": [{"content_type": "tool_call", "part_id": "p1", "call_id": "c1", "name": "write_file", "arguments": {}}]},
    })) == "调用工具：write_file"

    # run lifecycle
    assert _derive_display_text(_canonical_event_content({"event_type": "run.started", "status": "running"})) == "运行开始"
    assert _derive_display_text(_canonical_event_content({"event_type": "run.completed", "status": "completed"})) == "运行完成"
    assert _derive_display_text(_canonical_event_content({"event_type": "run.failed", "status": "failed", "error": {"code": "err", "message": "boom", "source": "x", "scope_id": "s"}})) == "boom"
    assert _derive_display_text(_canonical_event_content({"event_type": "run.interrupted", "status": "interrupted", "reason": "approval"})) == "approval"
    assert _derive_display_text(_canonical_event_content({"event_type": "run.canceled", "status": "canceled", "reason": "user"})) == "user"

    # interaction
    assert _derive_display_text(_canonical_event_content({
        "event_type": "interaction.requested", "interaction_id": "i1", "interaction_kind": "approval",
        "request": {"request_type": "approval", "kind": "tool_approval", "detail": {}},
    })) == "请求审批：tool_approval"
    assert _derive_display_text(_canonical_event_content({
        "event_type": "interaction.resolved", "interaction_id": "i1", "interaction_kind": "approval",
        "response": {"response_type": "approval", "decision": "approved", "data": None},
    })) == "approved"

    # continuation
    assert _derive_display_text(_canonical_event_content({
        "event_type": "continuation.created", "continuation_id": "c1", "continuation_kind": "graph_checkpoint",
        "resumable": True, "ref": {},
    })) == "创建恢复点：graph_checkpoint"

    # usage
    assert _derive_display_text(_canonical_event_content({
        "event_type": "usage.reported", "input_tokens": 10, "output_tokens": 20, "total_tokens": 30,
    })) == "用量上报：30 tokens"

    # unknown event type returns empty
    assert _derive_display_text(_canonical_event_content({"event_type": "unknown.future"})) == ""


def test_event_to_action_payload_injects_parts_for_canonical_events():
    """_event_to_action_payload adds Content.parts[0].text for canonical events."""
    from ksadk.server.routes.projection import _event_to_action_payload

    # canonical event without parts → should inject
    event = SessionEvent(
        id="evt-1",
        session_id="sess-1",
        author="ksadk",
        event_type="item.completed",
        content=_canonical_event_content({
            "event_type": "item.completed",
            "item_kind": "message",
            "snapshot": {"parts": [{"content_type": "text", "part_id": "p1", "text": "hello"}]},
        }),
    )
    payload = _event_to_action_payload(event)
    assert payload["Content"]["parts"][0]["text"] == "hello"
    # original runtime_event content is preserved
    assert payload["Content"]["runtime_event"]["snapshot"]["parts"][0]["text"] == "hello"

    # legacy event with existing parts → should NOT override
    event = SessionEvent(
        id="evt-2",
        session_id="sess-1",
        author="user",
        event_type="user_message",
        content={"parts": [{"text": "hi there"}]},
    )
    payload = _event_to_action_payload(event)
    assert payload["Content"]["parts"][0]["text"] == "hi there"

    # legacy event with text but no parts → should inject from text
    event = SessionEvent(
        id="evt-3",
        session_id="sess-1",
        author="user",
        event_type="user_message",
        content={"text": "plain text"},
    )
    payload = _event_to_action_payload(event)
    assert payload["Content"]["parts"][0]["text"] == "plain text"

    # canonical event with empty display text → should NOT inject parts
    event = SessionEvent(
        id="evt-4",
        session_id="sess-1",
        author="ksadk",
        event_type="run.progress",
        content=_canonical_event_content({"event_type": "run.progress", "status": "running"}),
    )
    payload = _event_to_action_payload(event)
    assert "parts" not in payload["Content"]


def test_event_to_action_payload_surfaces_checkpoint_id_for_continuation_created():
    """_event_to_action_payload surfaces Content.checkpoint_id for graph_checkpoint events.

    continuation.created events store checkpoint_id deep inside
    Content.runtime_event.continuation_id.  The payload should promote it to
    Content.checkpoint_id so frontends reading the top-level field work
    uniformly with run_checkpoint events.  The inner runtime_event structure
    must remain untouched.
    """
    from ksadk.server.routes.projection import _event_to_action_payload

    # continuation.created (graph_checkpoint): checkpoint_id buried in runtime_event
    event = SessionEvent(
        id="evt-ckpt-1",
        session_id="sess-1",
        author="langgraph",
        event_type="continuation.created",
        content=_canonical_event_content({
            "event_type": "continuation.created",
            "continuation_id": "ckpt-deep",
            "continuation_kind": "graph_checkpoint",
            "resumable": True,
            "ref": {"checkpoint_id": "ckpt-deep"},
        }),
    )
    payload = _event_to_action_payload(event)
    # surfaced to top level
    assert payload["Content"]["checkpoint_id"] == "ckpt-deep"
    # inner structure preserved
    assert payload["Content"]["runtime_event"]["continuation_id"] == "ckpt-deep"

    # run_checkpoint: already has checkpoint_id at top level — should not be overwritten
    event = SessionEvent(
        id="evt-ckpt-2",
        session_id="sess-1",
        author="langgraph",
        event_type="run_checkpoint",
        content={"status": "checkpointed", "checkpoint_id": "ckpt-top", "run_id": "r1"},
        metadata={"checkpoint_id": "ckpt-top", "run_id": "r1", "framework": "langgraph"},
    )
    payload = _event_to_action_payload(event)
    assert payload["Content"]["checkpoint_id"] == "ckpt-top"

    # non-checkpoint event: should NOT have checkpoint_id injected
    event = SessionEvent(
        id="evt-ckpt-3",
        session_id="sess-1",
        author="user",
        event_type="user_message",
        content={"parts": [{"text": "hello"}]},
    )
    payload = _event_to_action_payload(event)
    assert "checkpoint_id" not in payload["Content"]

    # continuation.created with non-graph_checkpoint kind: should NOT surface checkpoint_id
    event = SessionEvent(
        id="evt-ckpt-4",
        session_id="sess-1",
        author="ksadk",
        event_type="continuation.created",
        content=_canonical_event_content({
            "event_type": "continuation.created",
            "continuation_id": "resume-1",
            "continuation_kind": "invocation_resume",
            "resumable": True,
            "ref": {},
        }),
    )
    payload = _event_to_action_payload(event)
    assert "checkpoint_id" not in payload["Content"]


@pytest.mark.asyncio
async def test_runtime_local_list_session_events_returns_total_and_page(monkeypatch):
    server_app_module = importlib.import_module("ksadk.server.app")
    service = InMemorySessionService()
    await service.create_session(
        agent_id="demo-agent",
        user_id="user-1",
        session_id="sess-events-page",
    )
    for index in range(4):
        await service.append_event(
            "sess-events-page",
            SessionEvent(
                author="user",
                event_type="user_message",
                content={"index": index},
            ),
        )

    monkeypatch.setattr(server_app_module, "resolve_session_service", lambda: service)

    transport = httpx.ASGITransport(app=server_app_module.app)
    async with httpx.AsyncClient(transport=transport, base_url="http://ksadk.local") as client:
        response = await client.post(
            "/agentengine/api/v1/ListSessionEvents",
            json={
                "SessionId": "sess-events-page",
                "Offset": 0,
                "Limit": 2,
            },
        )

    assert response.status_code == 200
    data = response.json()["Data"]
    assert data["Offset"] == 0
    assert data["Limit"] == 2
    assert data["Total"] == 4
    assert [event["SeqId"] for event in data["Events"]] == [4, 3]


@pytest.mark.asyncio
async def test_runtime_local_list_session_events_filters_by_after_seq_id(monkeypatch):
    server_app_module = importlib.import_module("ksadk.server.app")
    service = InMemorySessionService()
    await service.create_session(
        agent_id="demo-agent",
        user_id="user-1",
        session_id="sess-events-after",
    )
    for index in range(4):
        await service.append_event(
            "sess-events-after",
            SessionEvent(
                author="user",
                event_type="user_message",
                content={"index": index},
            ),
        )

    monkeypatch.setattr(server_app_module, "resolve_session_service", lambda: service)

    transport = httpx.ASGITransport(app=server_app_module.app)
    async with httpx.AsyncClient(transport=transport, base_url="http://ksadk.local") as client:
        bootstrap = await client.post(
            "/agentengine/api/v1/ListSessionEvents",
            json={"SessionId": "sess-events-after", "AfterSeqId": 0, "Limit": 1},
        )
        epoch = bootstrap.json()["Data"]["HistoryEpoch"]
        response = await client.post(
            "/agentengine/api/v1/ListSessionEvents",
            json={
                "SessionId": "sess-events-after",
                "AfterSeqId": 2,
                "HistoryEpoch": epoch,
            },
        )

    assert response.status_code == 200
    data = response.json()["Data"]
    assert [event["SeqId"] for event in data["Events"]] == [4, 3]
    assert data["Total"] == 2
    assert data["AfterSeqId"] == 2


@pytest.mark.asyncio
async def test_runtime_local_list_session_events_filters_by_before_seq_id(monkeypatch):
    server_app_module = importlib.import_module("ksadk.server.app")
    service = InMemorySessionService()
    await service.create_session(
        agent_id="demo-agent",
        user_id="user-1",
        session_id="sess-events-before",
    )
    for index in range(5):
        await service.append_event(
            "sess-events-before",
            SessionEvent(
                author="user",
                event_type="user_message",
                content={"index": index},
            ),
        )

    monkeypatch.setattr(server_app_module, "resolve_session_service", lambda: service)

    transport = httpx.ASGITransport(app=server_app_module.app)
    async with httpx.AsyncClient(transport=transport, base_url="http://ksadk.local") as client:
        bootstrap = await client.post(
            "/agentengine/api/v1/ListSessionEvents",
            json={"SessionId": "sess-events-before", "Limit": 1},
        )
        epoch = bootstrap.json()["Data"]["HistoryEpoch"]
        response = await client.post(
            "/agentengine/api/v1/ListSessionEvents",
            json={
                "SessionId": "sess-events-before",
                "BeforeSeqId": 4,
                "HistoryEpoch": epoch,
                "Limit": 2,
            },
        )

    assert response.status_code == 200
    data = response.json()["Data"]
    assert [event["SeqId"] for event in data["Events"]] == [3, 2]
    assert data["Total"] == 3
    assert data["BeforeSeqId"] == 4


@pytest.mark.asyncio
async def test_runtime_list_session_events_is_bounded_by_default_and_schema_limit(monkeypatch):
    server_app_module = importlib.import_module("ksadk.server.app")
    service = InMemorySessionService()
    await service.create_session(
        agent_id="demo-agent",
        user_id="user-1",
        session_id="sess-events-bounded",
    )
    for index in range(205):
        await service.append_event(
            "sess-events-bounded",
            SessionEvent(
                author="user",
                event_type="user_message",
                content={"index": index},
            ),
        )
    monkeypatch.setattr(server_app_module, "resolve_session_service", lambda: service)

    transport = httpx.ASGITransport(app=server_app_module.app)
    async with httpx.AsyncClient(transport=transport, base_url="http://ksadk.local") as client:
        bounded = await client.post(
            "/agentengine/api/v1/ListSessionEvents",
            json={"SessionId": "sess-events-bounded"},
        )
        too_large = await client.post(
            "/agentengine/api/v1/ListSessionEvents",
            json={"SessionId": "sess-events-bounded", "Limit": 2001},
        )

    assert bounded.status_code == 200
    data = bounded.json()["Data"]
    assert data["Limit"] == 200
    assert data["Total"] == 205
    assert [item["SeqId"] for item in data["Events"]] == list(range(205, 5, -1))
    assert too_large.status_code == 422


@pytest.mark.asyncio
async def test_list_session_checkpoints_filters_by_agent_session_and_run(monkeypatch):
    server_app_module = importlib.import_module("ksadk.server.app")
    conversation_runtime = importlib.import_module("ksadk.conversations.runtime")
    service = InMemorySessionService()
    runner = _DummyRunner()

    await service.create_session(
        agent_id="demo-agent", user_id="user-1", session_id="sess-checkpoints"
    )
    await service.create_session(agent_id="other-agent", user_id="user-1", session_id="sess-other")
    monkeypatch.setattr(server_app_module, "resolve_session_service", lambda: service)
    server_app_module.set_runner(runner)

    await conversation_runtime.append_run_checkpoint_event(
        session_id="sess-checkpoints",
        author="demo-agent",
        run_id="run-1",
        checkpoint_id="ckpt-1",
        framework="langgraph",
        framework_ref={
            "langgraph": {"thread_id": "tenant:agent:sess-checkpoints", "checkpoint_id": "ckpt-1"}
        },
        phase="tool_result",
        invocation_id="inv-1",
        session_service_provider=lambda: service,
    )
    await conversation_runtime.append_run_checkpoint_event(
        session_id="sess-checkpoints",
        author="demo-agent",
        run_id="run-2",
        checkpoint_id="ckpt-2",
        framework="langgraph",
        framework_ref={
            "langgraph": {"thread_id": "tenant:agent:sess-checkpoints", "checkpoint_id": "ckpt-2"}
        },
        phase="completed",
        invocation_id="inv-2",
        session_service_provider=lambda: service,
    )
    await conversation_runtime.append_run_checkpoint_event(
        session_id="sess-other",
        author="other-agent",
        run_id="run-1",
        checkpoint_id="ckpt-other",
        framework="langgraph",
        framework_ref={
            "langgraph": {"thread_id": "tenant:other:sess-other", "checkpoint_id": "ckpt-other"}
        },
        invocation_id="inv-other",
        session_service_provider=lambda: service,
    )

    transport = httpx.ASGITransport(app=server_app_module.app)
    async with httpx.AsyncClient(transport=transport, base_url="http://ksadk.local") as client:
        response = await client.post(
            "/agentengine/api/v1/ListSessionCheckpoints",
            json={"AgentId": "demo-agent", "SessionId": "sess-checkpoints", "RunId": "run-1"},
        )
        wrong_agent = await client.post(
            "/agentengine/api/v1/ListSessionCheckpoints",
            json={"AgentId": "other-agent", "SessionId": "sess-checkpoints"},
        )

    assert response.status_code == 200
    checkpoints = response.json()["Data"]["Checkpoints"]
    assert [item["CheckpointId"] for item in checkpoints] == ["ckpt-1"]
    assert checkpoints[0]["RunId"] == "run-1"
    assert checkpoints[0]["Framework"] == "langgraph"
    assert (
        checkpoints[0]["FrameworkRef"]["langgraph"]["thread_id"] == "tenant:agent:sess-checkpoints"
    )
    assert wrong_agent.status_code == 404


@pytest.mark.asyncio
async def test_list_session_checkpoints_returns_business_resume_fields(monkeypatch):
    server_app_module = importlib.import_module("ksadk.server.app")
    conversation_runtime = importlib.import_module("ksadk.conversations.runtime")
    service = InMemorySessionService()

    await service.create_session(
        agent_id="demo-agent", user_id="user-1", session_id="sess-business-checkpoints"
    )
    monkeypatch.setattr(server_app_module, "resolve_session_service", lambda: service)
    await conversation_runtime.append_run_checkpoint_event(
        session_id="sess-business-checkpoints",
        author="demo-agent",
        run_id="run-business",
        checkpoint_id="ckpt-metrics",
        framework="langgraph",
        framework_ref={
            "langgraph": {
                "thread_id": "tenant:agent:sess-business-checkpoints",
                "checkpoint_id": "ckpt-metrics",
            }
        },
        phase="指标聚合已完成，等待生成报告",
        invocation_id="inv-business",
        metadata={
            "stage": "清洗聚合指标",
            "summary": "GMV、转化率和退款率已经聚合完成",
            "next_action": "继续生成复盘报告",
            "status": "completed",
        },
        session_service_provider=lambda: service,
    )

    transport = httpx.ASGITransport(app=server_app_module.app)
    async with httpx.AsyncClient(transport=transport, base_url="http://ksadk.local") as client:
        response = await client.post(
            "/agentengine/api/v1/ListSessionCheckpoints",
            json={"AgentId": "demo-agent", "SessionId": "sess-business-checkpoints"},
        )

    assert response.status_code == 200
    checkpoint = response.json()["Data"]["Checkpoints"][0]
    assert checkpoint["RunId"] == "run-business"
    assert checkpoint["CheckpointId"] == "ckpt-metrics"
    assert checkpoint["Phase"] == "指标聚合已完成，等待生成报告"
    assert checkpoint["Stage"] == "清洗聚合指标"
    assert checkpoint["Summary"] == "GMV、转化率和退款率已经聚合完成"
    assert checkpoint["NextAction"] == "继续生成复盘报告"
    assert checkpoint["Status"] == "completed"
    assert checkpoint["IsResumable"] is None
    assert checkpoint["ResumeStatus"] == "unknown"
    assert checkpoint["ResumeDisabledReason"] == ""
    assert checkpoint["IsTerminal"] is False
    assert checkpoint["Backend"] == "unknown"
    assert checkpoint["Scope"] == "unknown"
    assert checkpoint["Durable"] is False


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("action", "payload"),
    [
        (
            "ListSessionCheckpoints",
            {"AgentId": "demo-agent", "SessionId": "sess-owned-by-b"},
        ),
        (
            "ListToolReceipts",
            {"AgentId": "demo-agent", "SessionId": "sess-owned-by-b"},
        ),
        (
            "GetCheckpointResumePreview",
            {
                "AgentId": "demo-agent",
                "SessionId": "sess-owned-by-b",
                "RunId": "run-owned-by-b",
                "CheckpointId": "ckpt-owned-by-b",
            },
        ),
        (
            "ResumeRun",
            {
                "AgentId": "demo-agent",
                "SessionId": "sess-owned-by-b",
                "RunId": "run-owned-by-b",
                "CheckpointId": "ckpt-owned-by-b",
            },
        ),
    ],
)
async def test_checkpoint_actions_enforce_user_scope(monkeypatch, action, payload):
    server_app_module = importlib.import_module("ksadk.server.app")
    conversation_runtime = importlib.import_module("ksadk.conversations.runtime")
    service = InMemorySessionService()
    await service.create_session(
        agent_id="demo-agent",
        user_id="user-b",
        session_id="sess-owned-by-b",
    )
    monkeypatch.setattr(server_app_module, "resolve_session_service", lambda: service)
    server_app_module.set_runner(_CheckpointResumeRunner())
    await conversation_runtime.append_run_checkpoint_event(
        session_id="sess-owned-by-b",
        author="demo-agent",
        run_id="run-owned-by-b",
        checkpoint_id="ckpt-owned-by-b",
        framework="langgraph",
        framework_ref={
            "langgraph": {
                "thread_id": "sess-owned-by-b",
                "checkpoint_id": "ckpt-owned-by-b",
                "next_node": "continue",
            }
        },
        invocation_id="inv-owned-by-b",
        metadata={
            "is_resumable": True,
            "backend": "postgres",
            "scope": "shared",
            "durable": True,
        },
        session_service_provider=lambda: service,
    )

    transport = httpx.ASGITransport(app=server_app_module.app)
    async with httpx.AsyncClient(transport=transport, base_url="http://ksadk.local") as client:
        response = await client.post(
            f"/agentengine/api/v1/{action}",
            json={**payload, "UserId": "user-a"},
        )
        wrong_agent = await client.post(
            f"/agentengine/api/v1/{action}",
            json={**payload, "AgentId": "other-agent", "UserId": "user-b"},
        )

    assert response.status_code == 404
    assert wrong_agent.status_code == 404


@pytest.mark.asyncio
async def test_subscribe_run_events_enforces_user_scope(monkeypatch):
    server_app_module = importlib.import_module("ksadk.server.app")
    service = InMemorySessionService()
    session = await service.create_session(
        agent_id="demo-agent",
        user_id="user-b",
        session_id="sess-subscribe-owned-by-b",
    )
    await service.append_event(
        session.id,
        SessionEvent.from_dict(
            {
                "author": "demo-agent",
                "eventType": "run_status",
                "invocationId": "inv-owned-by-b",
                "content": {"status": "completed"},
            },
            session_id=session.id,
        ),
    )
    monkeypatch.setattr(server_app_module, "resolve_session_service", lambda: service)

    transport = httpx.ASGITransport(app=server_app_module.app)
    async with httpx.AsyncClient(transport=transport, base_url="http://ksadk.local") as client:
        response = await client.get(
            "/agentengine/api/v1/SubscribeRunEvents",
            params={
                "AgentId": "demo-agent",
                "UserId": "user-a",
                "SessionId": session.id,
                "InvocationId": "inv-owned-by-b",
            },
        )

    assert response.status_code == 404


@pytest.mark.asyncio
async def test_list_session_checkpoints_filters_resumable_and_framework(monkeypatch):
    server_app_module = importlib.import_module("ksadk.server.app")
    conversation_runtime = importlib.import_module("ksadk.conversations.runtime")
    service = InMemorySessionService()

    await service.create_session(
        agent_id="demo-agent", user_id="user-1", session_id="sess-filter-checkpoints"
    )
    monkeypatch.setattr(server_app_module, "resolve_session_service", lambda: service)
    await conversation_runtime.append_run_checkpoint_event(
        session_id="sess-filter-checkpoints",
        author="demo-agent",
        run_id="run-1",
        checkpoint_id="ckpt-resumable",
        framework="langgraph",
        framework_ref={
            "langgraph": {
                "thread_id": "sess-filter-checkpoints",
                "checkpoint_id": "ckpt-resumable",
                "next_node": "search",
            }
        },
        metadata={"is_resumable": True, "backend": "postgres", "scope": "shared", "durable": True},
        session_service_provider=lambda: service,
    )
    await conversation_runtime.append_run_checkpoint_event(
        session_id="sess-filter-checkpoints",
        author="demo-agent",
        run_id="run-1",
        checkpoint_id="ckpt-terminal",
        framework="langgraph",
        framework_ref={
            "langgraph": {
                "thread_id": "sess-filter-checkpoints",
                "checkpoint_id": "ckpt-terminal",
                "next_node": "",
            }
        },
        metadata={"is_terminal": True, "is_resumable": False},
        session_service_provider=lambda: service,
    )
    await conversation_runtime.append_run_checkpoint_event(
        session_id="sess-filter-checkpoints",
        author="demo-agent",
        run_id="run-1",
        checkpoint_id="ckpt-adk",
        framework="adk",
        framework_ref={"adk": {"session_id": "sess-filter-checkpoints"}},
        metadata={"is_resumable": False},
        session_service_provider=lambda: service,
    )

    transport = httpx.ASGITransport(app=server_app_module.app)
    async with httpx.AsyncClient(transport=transport, base_url="http://ksadk.local") as client:
        response = await client.post(
            "/agentengine/api/v1/ListSessionCheckpoints",
            json={
                "AgentId": "demo-agent",
                "SessionId": "sess-filter-checkpoints",
                "Framework": "langgraph",
                "OnlyResumable": True,
            },
        )

    assert response.status_code == 200
    checkpoints = response.json()["Data"]["Checkpoints"]
    assert [item["CheckpointId"] for item in checkpoints] == ["ckpt-resumable"]
    assert checkpoints[0]["IsResumable"] is True
    assert checkpoints[0]["ResumeStatus"] == "resumable"
    assert checkpoints[0]["NextNode"] == "search"
    assert checkpoints[0]["Backend"] == "postgres"


@pytest.mark.asyncio
async def test_list_session_checkpoints_is_the_single_checkpoint_listing_endpoint(monkeypatch):
    server_app_module = importlib.import_module("ksadk.server.app")
    conversation_runtime = importlib.import_module("ksadk.conversations.runtime")
    service = InMemorySessionService()

    await service.create_session(
        agent_id="demo-agent", user_id="user-1", session_id="sess-list-checkpoints"
    )
    monkeypatch.setattr(server_app_module, "resolve_session_service", lambda: service)
    for index in range(3):
        await conversation_runtime.append_run_checkpoint_event(
            session_id="sess-list-checkpoints",
            author="demo-agent",
            run_id="run-page",
            checkpoint_id=f"ckpt-{index}",
            framework="langgraph",
            framework_ref={
                "langgraph": {
                    "thread_id": "sess-list-checkpoints",
                    "checkpoint_id": f"ckpt-{index}",
                    "next_node": "stage",
                }
            },
            metadata={
                "is_resumable": True,
                "backend": "postgres",
                "scope": "shared",
                "durable": True,
                "stage_index": index + 1,
                "total_stages": 3,
            },
            session_service_provider=lambda: service,
        )

    payload = {
        "AgentId": "demo-agent",
        "SessionId": "sess-list-checkpoints",
        "RunId": "run-page",
        "Offset": 1,
        "Limit": 1,
    }
    transport = httpx.ASGITransport(app=server_app_module.app)
    async with httpx.AsyncClient(transport=transport, base_url="http://ksadk.local") as client:
        removed_response = await client.post("/agentengine/api/v1/ListCheckpoints", json=payload)
        response = await client.post("/agentengine/api/v1/ListSessionCheckpoints", json=payload)
        removed_preview_response = await client.post(
            "/agentengine/api/v1/PreviewCheckpointResume",
            json={**payload, "CheckpointId": "ckpt-1"},
        )

    assert removed_response.status_code in {404, 405}
    assert removed_preview_response.status_code in {404, 405}
    assert response.status_code == 200
    data = response.json()["Data"]
    assert data["Total"] == 3
    assert data["Offset"] == 1
    assert data["Limit"] == 1
    assert [item["CheckpointId"] for item in data["Checkpoints"]] == ["ckpt-1"]
    checkpoint = data["Checkpoints"][0]
    assert checkpoint["StageIndex"] == 2
    assert checkpoint["TotalStages"] == 3
    assert checkpoint["IsResumable"] is True
    assert checkpoint["CreatedAt"]


@pytest.mark.asyncio
async def test_list_session_checkpoints_includes_resume_audit_fields(monkeypatch):
    server_app_module = importlib.import_module("ksadk.server.app")
    conversation_runtime = importlib.import_module("ksadk.conversations.runtime")
    service = InMemorySessionService()

    await service.create_session(
        agent_id="demo-agent", user_id="user-1", session_id="sess-checkpoint-audit"
    )
    monkeypatch.setattr(server_app_module, "resolve_session_service", lambda: service)
    await conversation_runtime.append_run_checkpoint_event(
        session_id="sess-checkpoint-audit",
        author="demo-agent",
        run_id="run-audit",
        checkpoint_id="ckpt-audit",
        framework="langgraph",
        framework_ref={
            "langgraph": {
                "thread_id": "sess-checkpoint-audit",
                "checkpoint_id": "ckpt-audit",
                "next_node": "report",
            }
        },
        metadata={
            "is_resumable": True,
            "backend": "postgres",
            "scope": "shared",
            "durable": True,
            "expires_at": "2099-06-30T12:00:00Z",
            "checkpoint_status": "active",
        },
        session_service_provider=lambda: service,
    )
    for attempt_id in ("resume-1", "resume-2"):
        await conversation_runtime.append_run_resume_event(
            session_id="sess-checkpoint-audit",
            author="demo-agent",
            run_id="run-audit",
            checkpoint_id="ckpt-audit",
            resume_attempt_id=attempt_id,
            framework="langgraph",
            framework_ref={
                "langgraph": {
                    "thread_id": "sess-checkpoint-audit",
                    "checkpoint_id": "ckpt-audit",
                }
            },
            session_service_provider=lambda: service,
        )

    transport = httpx.ASGITransport(app=server_app_module.app)
    async with httpx.AsyncClient(transport=transport, base_url="http://ksadk.local") as client:
        response = await client.post(
            "/agentengine/api/v1/ListSessionCheckpoints",
            json={"AgentId": "demo-agent", "SessionId": "sess-checkpoint-audit"},
        )
        preview_response = await client.post(
            "/agentengine/api/v1/GetCheckpointResumePreview",
            json={
                "AgentId": "demo-agent",
                "SessionId": "sess-checkpoint-audit",
                "RunId": "run-audit",
                "CheckpointId": "ckpt-audit",
            },
        )

    assert response.status_code == 200
    checkpoint = response.json()["Data"]["Checkpoints"][0]
    assert checkpoint["ResumeCount"] == 2
    assert checkpoint["LastResumedAt"]
    assert checkpoint["ReplayAllowed"] is True
    assert checkpoint["ExpiresAt"] == "2099-06-30T12:00:00Z"
    assert checkpoint["CheckpointStatus"] == "resumed"
    assert checkpoint["Metadata"]["resume_count"] == 2
    assert checkpoint["Metadata"]["last_resumed_at"] == checkpoint["LastResumedAt"]
    assert preview_response.status_code == 200
    preview_checkpoint = preview_response.json()["Data"]["Preview"]["Checkpoint"]
    assert preview_checkpoint["ResumeCount"] == 2
    assert preview_checkpoint["LastResumedAt"] == checkpoint["LastResumedAt"]


@pytest.mark.asyncio
async def test_list_session_checkpoints_disables_expired_or_non_replayable_checkpoints(monkeypatch):
    server_app_module = importlib.import_module("ksadk.server.app")
    conversation_runtime = importlib.import_module("ksadk.conversations.runtime")
    service = InMemorySessionService()

    await service.create_session(
        agent_id="demo-agent", user_id="user-1", session_id="sess-checkpoint-policy"
    )
    monkeypatch.setattr(server_app_module, "resolve_session_service", lambda: service)
    await conversation_runtime.append_run_checkpoint_event(
        session_id="sess-checkpoint-policy",
        author="demo-agent",
        run_id="run-policy",
        checkpoint_id="ckpt-no-replay",
        framework="langgraph",
        framework_ref={
            "langgraph": {"thread_id": "sess-checkpoint-policy", "checkpoint_id": "ckpt-no-replay"}
        },
        metadata={"is_resumable": True, "replay_allowed": False},
        session_service_provider=lambda: service,
    )
    await conversation_runtime.append_run_resume_event(
        session_id="sess-checkpoint-policy",
        author="demo-agent",
        run_id="run-policy",
        checkpoint_id="ckpt-no-replay",
        resume_attempt_id="resume-1",
        framework="langgraph",
        framework_ref={
            "langgraph": {"thread_id": "sess-checkpoint-policy", "checkpoint_id": "ckpt-no-replay"}
        },
        session_service_provider=lambda: service,
    )
    await conversation_runtime.append_run_checkpoint_event(
        session_id="sess-checkpoint-policy",
        author="demo-agent",
        run_id="run-policy",
        checkpoint_id="ckpt-expired",
        framework="langgraph",
        framework_ref={
            "langgraph": {"thread_id": "sess-checkpoint-policy", "checkpoint_id": "ckpt-expired"}
        },
        metadata={"is_resumable": True, "expires_at": "2000-01-01T00:00:00Z"},
        session_service_provider=lambda: service,
    )

    transport = httpx.ASGITransport(app=server_app_module.app)
    async with httpx.AsyncClient(transport=transport, base_url="http://ksadk.local") as client:
        response = await client.post(
            "/agentengine/api/v1/ListSessionCheckpoints",
            json={"AgentId": "demo-agent", "SessionId": "sess-checkpoint-policy"},
        )

    assert response.status_code == 200
    checkpoints = {item["CheckpointId"]: item for item in response.json()["Data"]["Checkpoints"]}
    no_replay = checkpoints["ckpt-no-replay"]
    assert no_replay["ReplayAllowed"] is False
    assert no_replay["ResumeCount"] == 1
    assert no_replay["IsResumable"] is False
    assert no_replay["ResumeStatus"] == "disabled"
    assert no_replay["CheckpointStatus"] == "resumed"
    assert "重复恢复" in no_replay["ResumeDisabledReason"]
    expired = checkpoints["ckpt-expired"]
    assert expired["IsResumable"] is False
    assert expired["ResumeStatus"] == "disabled"
    assert expired["CheckpointStatus"] == "expired"
    assert "已过期" in expired["ResumeDisabledReason"]


@pytest.mark.asyncio
async def test_resume_run_rejects_checkpoint_policy_disabled_by_audit(monkeypatch):
    server_app_module = importlib.import_module("ksadk.server.app")
    conversation_runtime = importlib.import_module("ksadk.conversations.runtime")
    service = InMemorySessionService()
    runner = _CheckpointResumeRunner()

    await service.create_session(
        agent_id="demo-agent", user_id="user-1", session_id="sess-resume-policy"
    )
    monkeypatch.setattr(server_app_module, "resolve_session_service", lambda: service)
    server_app_module.set_runner(runner)
    await conversation_runtime.append_run_checkpoint_event(
        session_id="sess-resume-policy",
        author="demo-agent",
        run_id="run-policy",
        checkpoint_id="ckpt-no-replay",
        framework="langgraph",
        framework_ref={
            "langgraph": {"thread_id": "sess-resume-policy", "checkpoint_id": "ckpt-no-replay"}
        },
        metadata={"is_resumable": True, "replay_allowed": False},
        session_service_provider=lambda: service,
    )
    await conversation_runtime.append_run_resume_event(
        session_id="sess-resume-policy",
        author="demo-agent",
        run_id="run-policy",
        checkpoint_id="ckpt-no-replay",
        resume_attempt_id="resume-1",
        framework="langgraph",
        framework_ref={
            "langgraph": {"thread_id": "sess-resume-policy", "checkpoint_id": "ckpt-no-replay"}
        },
        session_service_provider=lambda: service,
    )

    transport = httpx.ASGITransport(app=server_app_module.app)
    async with httpx.AsyncClient(transport=transport, base_url="http://ksadk.local") as client:
        response = await client.post(
            "/agentengine/api/v1/ResumeRun",
            json={
                "AgentId": "demo-agent",
                "SessionId": "sess-resume-policy",
                "RunId": "run-policy",
                "CheckpointId": "ckpt-no-replay",
                "ResumeAttemptId": "resume-2",
                "Stream": False,
            },
        )

    assert response.status_code == 409
    detail = response.json()["detail"]
    assert detail["code"] == "checkpoint_not_resumable"
    assert detail["resume_status"] == "disabled"
    assert "重复恢复" in detail["reason"]
    assert runner.calls == []


@pytest.mark.asyncio
async def test_resume_run_stream_persists_resuming_event_before_response(monkeypatch):
    """ResumeRun(Stream) 返回响应前必须同步落 resuming 起始事件。

    UI 拿到 ResumeRun 200 响应头后立刻调 SubscribeRunEvents；起始事件若只靠
    detached turn 异步补写，订阅会抢在首次写入前触发 _session_contains_invocation
    失败 → 409 "InvocationId does not belong to SessionId"（浏览器里真实命中）。
    直接调 handler + 慢速 append_run_status_event 做确定性验证（ASGITransport
    会把 body 跑完，掩盖该竞态）。
    """
    server_app_module = importlib.import_module("ksadk.server.app")
    conversation_runtime = importlib.import_module("ksadk.conversations.runtime")
    service = InMemorySessionService()
    runner = _CheckpointResumeRunner()

    await service.create_session(
        agent_id="demo-agent", user_id="user-1", session_id="sess-resume-race"
    )
    monkeypatch.setattr(server_app_module, "resolve_session_service", lambda: service)
    server_app_module.set_runner(runner)
    await conversation_runtime.append_run_checkpoint_event(
        session_id="sess-resume-race",
        author="demo-agent",
        run_id="run-race",
        checkpoint_id="ckpt-race",
        framework="langgraph",
        framework_ref={
            "langgraph": {"thread_id": "sess-resume-race", "checkpoint_id": "ckpt-race"}
        },
        metadata={"is_resumable": True},
        session_service_provider=lambda: service,
    )

    real_append = conversation_runtime.append_run_status_event

    async def slow_append_run_status_event(**kwargs):
        await asyncio.sleep(0.05)
        return await real_append(**kwargs)

    # Patch both entry points before the lazy facade can cache the temporary function.
    conversations = importlib.import_module("ksadk.conversations")
    monkeypatch.setattr(conversations, "append_run_status_event", slow_append_run_status_event)
    monkeypatch.setattr(
        conversation_runtime, "append_run_status_event", slow_append_run_status_event
    )

    request = server_app_module.ResumeRunActionRequest(
        AgentId="demo-agent",
        SessionId="sess-resume-race",
        RunId="run-race",
        CheckpointId="ckpt-race",
        ResumeAttemptId="run-attempt-race",
        InvocationId="run-attempt-race",
        Stream=True,
    )
    await server_app_module.resume_run_action(request)
    try:
        # handler 已返回；此后不做任何 await（不给 detached turn 调度机会），
        # 同步快照必须已经包含 resuming 起始事件。
        snapshot = list(service._sessions["sess-resume-race"].events)
        assert any(
            event.event_type == "run_status" and event.invocation_id == "run-attempt-race"
            for event in snapshot
        )
    finally:
        detached = server_app_module._DETACHED_STREAMS_BY_INVOCATION.get("run-attempt-race")
        if detached is not None:
            detached._task.cancel()


@pytest.mark.asyncio
async def test_resume_run_rejects_expired_checkpoint(monkeypatch):
    server_app_module = importlib.import_module("ksadk.server.app")
    conversation_runtime = importlib.import_module("ksadk.conversations.runtime")
    service = InMemorySessionService()
    runner = _CheckpointResumeRunner()

    await service.create_session(
        agent_id="demo-agent", user_id="user-1", session_id="sess-resume-expired"
    )
    monkeypatch.setattr(server_app_module, "resolve_session_service", lambda: service)
    server_app_module.set_runner(runner)
    await conversation_runtime.append_run_checkpoint_event(
        session_id="sess-resume-expired",
        author="demo-agent",
        run_id="run-expired",
        checkpoint_id="ckpt-expired",
        framework="langgraph",
        framework_ref={
            "langgraph": {"thread_id": "sess-resume-expired", "checkpoint_id": "ckpt-expired"}
        },
        metadata={"is_resumable": True, "expires_at": "2000-01-01T00:00:00Z"},
        session_service_provider=lambda: service,
    )

    transport = httpx.ASGITransport(app=server_app_module.app)
    async with httpx.AsyncClient(transport=transport, base_url="http://ksadk.local") as client:
        response = await client.post(
            "/agentengine/api/v1/ResumeRun",
            json={
                "AgentId": "demo-agent",
                "SessionId": "sess-resume-expired",
                "RunId": "run-expired",
                "CheckpointId": "ckpt-expired",
                "ResumeAttemptId": "resume-expired",
                "Stream": False,
            },
        )

    assert response.status_code == 409
    detail = response.json()["detail"]
    assert detail["code"] == "checkpoint_not_resumable"
    assert detail["resume_status"] == "disabled"
    assert "已过期" in detail["reason"]
    assert runner.calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("native_checkpoint_id", "live_handle", "saved_address"),
    [
        ("ckpt-1", False, "subgraph"),
        ("native-ckpt-1", False, "subgraph"),
        ("native-ckpt-1", True, "subgraph"),
        ("native-ckpt-1", True, "root"),
        ("native-ckpt-1", True, "legacy"),
        ("native-ckpt-1", True, "legacy-empty"),
        ("native-ckpt-1", True, "legacy-null"),
        ("native-ckpt-1", True, "legacy-subgraph"),
    ],
)
async def test_resume_run_action_reuses_checkpoint_and_records_resume(
    monkeypatch, native_checkpoint_id, live_handle, saved_address,
):
    server_app_module = importlib.import_module("ksadk.server.app")
    conversation_runtime = importlib.import_module("ksadk.conversations.runtime")
    service = InMemorySessionService()
    runner = _CheckpointResumeRunner()

    await service.create_session(
        agent_id="demo-agent", user_id="user-1", session_id="sess-resume-action"
    )
    monkeypatch.setattr(server_app_module, "resolve_session_service", lambda: service)
    server_app_module.set_runner(runner)
    thread_id = "tenant:agent:sess-resume-action"
    original_namespace = "child:original-task"
    live_namespace = "child:newer-task"
    if live_handle:
        state = server_app_module.app.state.runtime
        handle = RunHandle(
            run_id="run-1",
            session_id="sess-resume-action",
            runtime_type="langgraph",
            native_ref={
                "agent_id": "demo-agent",
                "user_id": "user-1",
                "known_checkpoint_ids": [native_checkpoint_id, "newer-ckpt"],
                "thread_id": thread_id,
                "checkpoint_ns": live_namespace,
            },
        )
        await state.executor.attach(state.launch_context, handle)
    checkpoint_ref = {"checkpoint_id": native_checkpoint_id}
    if saved_address in ("root", "subgraph"):
        checkpoint_ref["thread_id"] = thread_id
    elif saved_address == "legacy-empty":
        checkpoint_ref["thread_id"] = ""
    elif saved_address == "legacy-null":
        checkpoint_ref["thread_id"] = None
    if saved_address in ("subgraph", "legacy-subgraph"):
        checkpoint_ref["checkpoint_ns"] = original_namespace
    await conversation_runtime.append_run_checkpoint_event(
        session_id="sess-resume-action",
        author="demo-agent",
        run_id="run-1",
        checkpoint_id="ckpt-1",
        framework="langgraph",
        framework_ref={"langgraph": checkpoint_ref},
        invocation_id="inv-1",
        metadata={
            "stage_key": "plan_research",
            "stage_index": 1,
            "total_stages": 7,
            "artifact_preview": {"path": "research/x/01-plan.json", "kind": "json"},
        },
        session_service_provider=lambda: service,
    )

    transport = httpx.ASGITransport(app=server_app_module.app)
    async with httpx.AsyncClient(transport=transport, base_url="http://ksadk.local") as client:
        response = await client.post(
            "/agentengine/api/v1/ResumeRun",
            json={
                "AgentId": "demo-agent",
                "SessionId": "sess-resume-action",
                "RunId": "run-1",
                "CheckpointId": "ckpt-1",
                "ResumeAttemptId": "resume-1",
                "Metadata": {"tenant": "acme", "trace_id": "resume-trace"},
                "Stream": False,
            },
        )

    assert response.status_code == 200
    payload = response.json()["Data"]
    assert payload["session_id"] == "sess-resume-action"
    assert {key: value for key, value in payload["metadata"].items() if key != "agentengine"} == {
        "tenant": "acme",
        "trace_id": "resume-trace",
    }
    # canonical switch: runner metadata's agentengine block is no longer
    # auto-forwarded to the response metadata (only request_metadata.agentengine
    # is propagated). Assert the runner still receives run_id via the handle.
    assert runner.calls[-1]["checkpoint_resume"] is True
    expected = dict(checkpoint_ref)
    if saved_address.startswith("legacy"):
        expected["thread_id"] = thread_id
        expected.setdefault("checkpoint_ns", live_namespace)
    assert runner.calls[-1]["framework_ref"]["langgraph"] == expected
    assert runner.calls[-1]["metadata"]["stage_key"] == "plan_research"
    assert runner.calls[-1]["metadata"]["stage_index"] == 1
    assert runner.calls[-1]["metadata"]["total_stages"] == 7
    assert runner.calls[-1]["metadata"]["artifact_preview"]["path"] == "research/x/01-plan.json"
    assert runner.calls[-1]["platform_context"]["metadata"] == {
        "tenant": "acme",
        "trace_id": "resume-trace",
    }
    events = await service.get_events("sess-resume-action")
    resume_events = [event for event in events if event.event_type == "run_resume"]
    assert len(resume_events) == 1
    assert resume_events[0].metadata["checkpoint_id"] == "ckpt-1"
    assert resume_events[0].metadata["resume_attempt_id"] == "resume-1"


@pytest.mark.asyncio
async def test_resume_run_action_returns_noop_for_terminal_checkpoint(monkeypatch):
    server_app_module = importlib.import_module("ksadk.server.app")
    conversation_runtime = importlib.import_module("ksadk.conversations.runtime")
    service = InMemorySessionService()
    runner = _CheckpointResumeRunner()

    await service.create_session(
        agent_id="demo-agent", user_id="user-1", session_id="sess-resume-disabled"
    )
    monkeypatch.setattr(server_app_module, "resolve_session_service", lambda: service)
    server_app_module.set_runner(runner)
    await conversation_runtime.append_run_checkpoint_event(
        session_id="sess-resume-disabled",
        author="demo-agent",
        run_id="run-1",
        checkpoint_id="ckpt-terminal",
        framework="langgraph",
        framework_ref={
            "langgraph": {"thread_id": "sess-resume-disabled", "checkpoint_id": "ckpt-terminal"}
        },
        metadata={
            "is_terminal": True,
            "is_resumable": False,
            "resume_disabled_reason": "该 checkpoint 已是终态；请选择更早恢复点重跑",
        },
        session_service_provider=lambda: service,
    )

    transport = httpx.ASGITransport(app=server_app_module.app)
    async with httpx.AsyncClient(transport=transport, base_url="http://ksadk.local") as client:
        response = await client.post(
            "/agentengine/api/v1/ResumeRun",
            json={
                "AgentId": "demo-agent",
                "SessionId": "sess-resume-disabled",
                "RunId": "run-1",
                "CheckpointId": "ckpt-terminal",
                "ResumeAttemptId": "resume-disabled",
            },
        )

    assert response.status_code == 200
    data = response.json()["Data"]
    assert data["status"] == "noop"
    assert data["Reason"]
    assert runner.calls == []
    events = await service.get_events("sess-resume-disabled")
    assert [
        event.event_type for event in events if event.event_type in {"run_resume", "run_status"}
    ] == [
        "run_resume",
        "run_status",
    ]
    assert events[-1].metadata["status"] == "completed"


@pytest.mark.asyncio
async def test_resume_run_action_rejects_process_local_checkpoint(monkeypatch):
    server_app_module = importlib.import_module("ksadk.server.app")
    conversation_runtime = importlib.import_module("ksadk.conversations.runtime")
    service = InMemorySessionService()
    runner = _CheckpointResumeRunner()

    await service.create_session(
        agent_id="demo-agent", user_id="user-1", session_id="sess-resume-local"
    )
    monkeypatch.setattr(server_app_module, "resolve_session_service", lambda: service)
    server_app_module.set_runner(runner)
    await conversation_runtime.append_run_checkpoint_event(
        session_id="sess-resume-local",
        author="demo-agent",
        run_id="run-1",
        checkpoint_id="ckpt-local",
        framework="langgraph",
        framework_ref={
            "langgraph": {"thread_id": "sess-resume-local", "checkpoint_id": "ckpt-local"}
        },
        metadata={
            "is_resumable": False,
            "backend": "memory",
            "scope": "process_local",
            "resume_disabled_reason": "进程内 checkpoint 不能跨实例恢复",
        },
        session_service_provider=lambda: service,
    )

    transport = httpx.ASGITransport(app=server_app_module.app)
    async with httpx.AsyncClient(transport=transport, base_url="http://ksadk.local") as client:
        response = await client.post(
            "/agentengine/api/v1/ResumeRun",
            json={
                "AgentId": "demo-agent",
                "SessionId": "sess-resume-local",
                "RunId": "run-1",
                "CheckpointId": "ckpt-local",
                "ResumeAttemptId": "resume-local",
            },
        )

    assert response.status_code == 409
    assert response.json()["detail"]["code"] == "checkpoint_not_resumable"
    assert "进程内" in response.json()["detail"]["reason"]
    assert runner.calls == []


@pytest.mark.asyncio
async def test_get_checkpoint_resume_preview_reports_terminal_checkpoint_as_disabled(monkeypatch):
    server_app_module = importlib.import_module("ksadk.server.app")
    conversation_runtime = importlib.import_module("ksadk.conversations.runtime")
    service = InMemorySessionService()

    await service.create_session(
        agent_id="demo-agent", user_id="user-1", session_id="sess-preview-terminal"
    )
    monkeypatch.setattr(server_app_module, "resolve_session_service", lambda: service)
    await conversation_runtime.append_run_checkpoint_event(
        session_id="sess-preview-terminal",
        author="demo-agent",
        run_id="run-1",
        checkpoint_id="ckpt-terminal",
        framework="langgraph",
        framework_ref={
            "langgraph": {"thread_id": "sess-preview-terminal", "checkpoint_id": "ckpt-terminal"}
        },
        metadata={"is_terminal": True, "is_resumable": False},
        session_service_provider=lambda: service,
    )

    transport = httpx.ASGITransport(app=server_app_module.app)
    async with httpx.AsyncClient(transport=transport, base_url="http://ksadk.local") as client:
        response = await client.post(
            "/agentengine/api/v1/GetCheckpointResumePreview",
            json={
                "AgentId": "demo-agent",
                "SessionId": "sess-preview-terminal",
                "RunId": "run-1",
                "CheckpointId": "ckpt-terminal",
            },
        )

    assert response.status_code == 200
    preview = response.json()["Data"]["Preview"]
    assert preview["CanResume"] is False
    assert preview["ExpectedAction"] == "disabled"
    assert "终态" in preview["Reason"]


@pytest.mark.asyncio
async def test_resume_run_action_stream_uses_invocation_id_for_detached_cancel(monkeypatch):
    server_app_module = importlib.import_module("ksadk.server.app")
    conversation_runtime = importlib.import_module("ksadk.conversations.runtime")
    service = InMemorySessionService()
    runner = _CheckpointResumeRunner()

    await service.create_session(
        agent_id="demo-agent", user_id="user-1", session_id="sess-resume-stream"
    )
    monkeypatch.setattr(server_app_module, "resolve_session_service", lambda: service)
    server_app_module.set_runner(runner)
    await conversation_runtime.append_run_checkpoint_event(
        session_id="sess-resume-stream",
        author="demo-agent",
        run_id="run-1",
        checkpoint_id="ckpt-1",
        framework="langgraph",
        framework_ref={
            "langgraph": {"thread_id": "tenant:agent:sess-resume-stream", "checkpoint_id": "ckpt-1"}
        },
        invocation_id="inv-checkpoint",
        session_service_provider=lambda: service,
    )

    captured_calls: list[tuple[str | None, str | None]] = []

    def fake_detached_streaming_response(source, *, invocation_id=None, **kwargs):
        del source
        captured_calls.append((invocation_id, kwargs.get("session_id")))
        return Response(status_code=202)

    monkeypatch.setattr(
        server_app_module, "_detached_streaming_response", fake_detached_streaming_response
    )

    transport = httpx.ASGITransport(app=server_app_module.app)
    async with httpx.AsyncClient(transport=transport, base_url="http://ksadk.local") as client:
        response = await client.post(
            "/agentengine/api/v1/ResumeRun",
            json={
                "AgentId": "demo-agent",
                "SessionId": "sess-resume-stream",
                "RunId": "run-1",
                "CheckpointId": "ckpt-1",
                "ResumeAttemptId": "resume-1",
                "InvocationId": "run-ui-resume-1",
                "Stream": True,
            },
        )

    assert response.status_code == 202
    assert captured_calls == [("run-ui-resume-1", "sess-resume-stream")]


@pytest.mark.asyncio
async def test_resume_run_action_background_uses_runtime_executor(monkeypatch):
    """Catch the migrated Background branch referencing removed active_runner state."""
    server_app_module = importlib.import_module("ksadk.server.app")
    conversation_runtime = importlib.import_module("ksadk.conversations.runtime")
    service = InMemorySessionService()
    runner = _CheckpointResumeRunner()

    await service.create_session(
        agent_id="demo-agent", user_id="user-1", session_id="sess-resume-background"
    )
    monkeypatch.setattr(server_app_module, "resolve_session_service", lambda: service)
    server_app_module.set_runner(runner)
    await conversation_runtime.append_run_checkpoint_event(
        session_id="sess-resume-background",
        author="demo-agent",
        run_id="run-1",
        checkpoint_id="ckpt-1",
        framework="langgraph",
        framework_ref={
            "langgraph": {
                "thread_id": "tenant:agent:sess-resume-background",
                "checkpoint_id": "ckpt-1",
            }
        },
        invocation_id="inv-checkpoint",
        session_service_provider=lambda: service,
    )

    transport = httpx.ASGITransport(app=server_app_module.app)
    async with httpx.AsyncClient(transport=transport, base_url="http://ksadk.local") as client:
        response = await client.post(
            "/agentengine/api/v1/ResumeRun",
            json={
                "AgentId": "demo-agent",
                "SessionId": "sess-resume-background",
                "RunId": "run-1",
                "CheckpointId": "ckpt-1",
                "ResumeAttemptId": "resume-1",
                "InvocationId": "run-ui-resume-background-1",
                "Background": True,
            },
        )

    assert response.status_code == 200
    assert response.json()["Data"]["Background"] is True
    detached = server_app_module._DETACHED_STREAMS_BY_INVOCATION[
        "run-ui-resume-background-1"
    ]
    task_results = await asyncio.gather(detached._task, return_exceptions=True)
    assert task_results == [None]
    assert runner.calls, detached._backlog
    assert runner.calls[-1]["run_id"] == "run-1"
    assert runner.calls[-1]["invocation_id"] == "run-ui-resume-background-1"
    for _ in range(50):
        events = await service.get_events("sess-resume-background")
        statuses = [
            event.content.get("status")
            for event in events
            if event.event_type == "run_status"
            and event.invocation_id == "run-ui-resume-background-1"
        ]
        if statuses and statuses[-1] in {"completed", "failed"}:
            break
        await asyncio.sleep(0.01)
    assert statuses == ["resuming", "in_progress", "completed"]


@pytest.mark.asyncio
async def test_resume_run_action_stream_persists_attach_failure(monkeypatch):
    """A detached attach failure must terminate the resume invocation."""
    server_app_module = importlib.import_module("ksadk.server.app")
    conversation_runtime = importlib.import_module("ksadk.conversations.runtime")
    service = InMemorySessionService()
    runner = _FailingAttachCheckpointRunner()

    await service.create_session(
        agent_id="demo-agent", user_id="user-1", session_id="sess-resume-attach-failure"
    )
    monkeypatch.setattr(server_app_module, "resolve_session_service", lambda: service)
    server_app_module.set_runner(runner)
    await conversation_runtime.append_run_checkpoint_event(
        session_id="sess-resume-attach-failure",
        author="demo-agent",
        run_id="run-1",
        checkpoint_id="ckpt-1",
        framework="langgraph",
        framework_ref={
            "langgraph": {
                "thread_id": "tenant:agent:sess-resume-attach-failure",
                "checkpoint_id": "ckpt-1",
            }
        },
        invocation_id="inv-checkpoint",
        session_service_provider=lambda: service,
    )
    invocation_id = "run-ui-resume-attach-failure"
    captured_detached = []

    def start_detached_stream_and_return_accepted(source, *, invocation_id=None, **kwargs):
        detached = server_app_module._DetachedSSEStream(
            source,
            invocation_id=invocation_id,
            session_id=kwargs.get("session_id"),
            run_mode=kwargs.get("run_mode", "unknown"),
            run_trigger=kwargs.get("run_trigger", "unknown"),
        )
        captured_detached.append(detached)
        return Response(status_code=202)

    monkeypatch.setattr(
        server_app_module,
        "_detached_streaming_response",
        start_detached_stream_and_return_accepted,
    )
    transport = httpx.ASGITransport(app=server_app_module.app)
    async with httpx.AsyncClient(transport=transport, base_url="http://ksadk.local") as client:
        response = await client.post(
            "/agentengine/api/v1/ResumeRun",
            json={
                "AgentId": "demo-agent",
                "SessionId": "sess-resume-attach-failure",
                "RunId": "run-1",
                "CheckpointId": "ckpt-1",
                "ResumeAttemptId": "resume-1",
                "InvocationId": invocation_id,
                "Stream": True,
            },
        )

    assert response.status_code == 202
    assert len(captured_detached) == 1
    detached = captured_detached[0]
    task_results = await asyncio.gather(detached._task, return_exceptions=True)
    assert len(task_results) == 1
    assert isinstance(task_results[0], RuntimeError)
    events = await service.get_events("sess-resume-attach-failure")
    statuses = [
        event.content.get("status")
        for event in events
        if event.event_type == "run_status" and event.invocation_id == invocation_id
    ]
    assert statuses == ["resuming", "failed"]


@pytest.mark.asyncio
async def test_resume_run_action_stream_passes_checkpoint_metadata_to_runner(monkeypatch):
    server_app_module = importlib.import_module("ksadk.server.app")
    conversation_runtime = importlib.import_module("ksadk.conversations.runtime")
    service = InMemorySessionService()
    runner = _CheckpointResumeRunner()

    await service.create_session(
        agent_id="demo-agent", user_id="user-1", session_id="sess-resume-stream-metadata"
    )
    monkeypatch.setattr(server_app_module, "resolve_session_service", lambda: service)
    server_app_module.set_runner(runner)
    await conversation_runtime.append_run_checkpoint_event(
        session_id="sess-resume-stream-metadata",
        author="demo-agent",
        run_id="run-1",
        checkpoint_id="ckpt-1",
        framework="langgraph",
        framework_ref={
            "langgraph": {
                "thread_id": "tenant:agent:sess-resume-stream-metadata",
                "checkpoint_id": "ckpt-1",
            }
        },
        invocation_id="inv-checkpoint",
        metadata={"stage_key": "plan_research", "stage_index": 1, "total_stages": 7},
        session_service_provider=lambda: service,
    )

    streamed_chunks: list[str] = []

    async def consume_stream(source):
        async for chunk in source:
            streamed_chunks.append(chunk)

    def fake_detached_streaming_response(source, *, invocation_id=None, **kwargs):
        del invocation_id, kwargs
        return Response(status_code=202, background=BackgroundTask(consume_stream, source))

    monkeypatch.setattr(
        server_app_module, "_detached_streaming_response", fake_detached_streaming_response
    )
    transport = httpx.ASGITransport(app=server_app_module.app)
    async with httpx.AsyncClient(transport=transport, base_url="http://ksadk.local") as client:
        response = await client.post(
            "/agentengine/api/v1/ResumeRun",
            json={
                "AgentId": "demo-agent",
                "SessionId": "sess-resume-stream-metadata",
                "RunId": "run-1",
                "CheckpointId": "ckpt-1",
                "ResumeAttemptId": "resume-1",
                "InvocationId": "run-ui-resume-1",
                "Metadata": {"tenant": "acme", "trace_id": "resume-stream-trace"},
                "Stream": True,
            },
        )

    assert response.status_code == 202
    assert runner.calls[-1]["checkpoint_resume"] is True
    assert runner.calls[-1]["metadata"]["stage_key"] == "plan_research"
    assert runner.calls[-1]["metadata"]["stage_index"] == 1
    assert runner.calls[-1]["platform_context"]["metadata"] == {
        "tenant": "acme",
        "trace_id": "resume-stream-trace",
    }
    completed_chunk = next(
        chunk for chunk in streamed_chunks if chunk.startswith("event: response.completed\n")
    )
    completed_payload = json.loads(
        next(
            line.removeprefix("data: ")
            for line in completed_chunk.splitlines()
            if line.startswith("data: ")
        )
    )
    assert completed_payload["metadata"]["tenant"] == "acme"
    # canonical switch: runner metadata's agentengine block is no longer
    # auto-forwarded to the response metadata in stream mode.
    assert "agentengine" not in completed_payload["metadata"]


@pytest.mark.asyncio
async def test_resume_run_action_stream_registers_detached_cancel(monkeypatch):
    server_app_module = importlib.import_module("ksadk.server.app")
    conversation_runtime = importlib.import_module("ksadk.conversations.runtime")
    service = InMemorySessionService()
    runner = _CancellableStreamingRunner()

    await service.create_session(
        agent_id="demo-agent", user_id="user-1", session_id="sess-resume-cancel"
    )
    monkeypatch.setattr(server_app_module, "resolve_session_service", lambda: service)
    server_app_module.set_runner(runner)
    await conversation_runtime.append_run_checkpoint_event(
        session_id="sess-resume-cancel",
        author="demo-agent",
        run_id="run-1",
        checkpoint_id="ckpt-1",
        framework="langgraph",
        framework_ref={
            "langgraph": {
                "thread_id": "tenant:agent:sess-resume-cancel",
                "checkpoint_id": "ckpt-1",
            }
        },
        invocation_id="inv-checkpoint",
        session_service_provider=lambda: service,
    )

    invocation_id = "run-ui-resume-cancel"
    original_detached_streaming_response = server_app_module._detached_streaming_response

    def start_detached_stream_and_return_accepted(source, *, invocation_id=None, **kwargs):
        original_detached_streaming_response(source, invocation_id=invocation_id, **kwargs)
        return Response(status_code=202)

    monkeypatch.setattr(
        server_app_module,
        "_detached_streaming_response",
        start_detached_stream_and_return_accepted,
    )

    transport = httpx.ASGITransport(app=server_app_module.app)
    async with httpx.AsyncClient(transport=transport, base_url="http://ksadk.local") as client:
        resume_response = await client.post(
            "/agentengine/api/v1/ResumeRun",
            json={
                "AgentId": "demo-agent",
                "SessionId": "sess-resume-cancel",
                "RunId": "run-1",
                "CheckpointId": "ckpt-1",
                "ResumeAttemptId": "resume-1",
                "InvocationId": invocation_id,
                "Stream": True,
            },
        )

        for _ in range(20):
            events = await service.get_events("sess-resume-cancel")
            statuses = [
                event.content.get("status") for event in events if event.event_type == "run_status"
            ]
            if "in_progress" in statuses and "cancelled" not in statuses:
                break
            await asyncio.sleep(0.02)

        cancel_response = await client.post(
            "/agentengine/api/v1/CancelRun",
            json={"AgentId": "demo-agent", "InvocationId": invocation_id},
        )

    assert resume_response.status_code == 202
    assert cancel_response.status_code == 200
    cancel_data = cancel_response.json()["Data"]
    assert cancel_data["Found"] is True
    assert cancel_data["Cancelled"] is True
    assert cancel_data["RuntimeCancelStatus"] == "detached_task_cancelled"

    for _ in range(20):
        events = await service.get_events("sess-resume-cancel")
        statuses = [
            event.content.get("status") for event in events if event.event_type == "run_status"
        ]
        if "cancelled" in statuses:
            break
        await asyncio.sleep(0.02)

    events = await service.get_events("sess-resume-cancel")
    statuses = [event.content.get("status") for event in events if event.event_type == "run_status"]
    # resume 现在先写 run_status(resuming) 再写 in_progress，cancel 后写 cancelled。
    assert statuses == ["resuming", "in_progress", "cancelled"]
    assert runner.cancel_requests == []


@pytest.mark.asyncio
async def test_resume_run_action_stream_rejects_concurrent_resume_for_same_run(monkeypatch):
    server_app_module = importlib.import_module("ksadk.server.app")
    conversation_runtime = importlib.import_module("ksadk.conversations.runtime")
    service = InMemorySessionService()
    runner = _CancellableStreamingRunner()

    await service.create_session(
        agent_id="demo-agent",
        user_id="user-1",
        session_id="sess-resume-concurrent",
    )
    monkeypatch.setattr(server_app_module, "resolve_session_service", lambda: service)
    server_app_module.set_runner(runner)
    await conversation_runtime.append_run_checkpoint_event(
        session_id="sess-resume-concurrent",
        author="demo-agent",
        run_id="run-1",
        checkpoint_id="ckpt-1",
        framework="langgraph",
        framework_ref={
            "langgraph": {
                "thread_id": "tenant:agent:sess-resume-concurrent",
                "checkpoint_id": "ckpt-1",
            }
        },
        invocation_id="inv-checkpoint",
        session_service_provider=lambda: service,
    )

    original_detached_streaming_response = server_app_module._detached_streaming_response

    def start_detached_stream_and_return_accepted(source, *, invocation_id=None, **kwargs):
        original_detached_streaming_response(source, invocation_id=invocation_id, **kwargs)
        return Response(status_code=202)

    monkeypatch.setattr(
        server_app_module,
        "_detached_streaming_response",
        start_detached_stream_and_return_accepted,
    )

    transport = httpx.ASGITransport(app=server_app_module.app)
    async with httpx.AsyncClient(transport=transport, base_url="http://ksadk.local") as client:
        first_response = await client.post(
            "/agentengine/api/v1/ResumeRun",
            json={
                "AgentId": "demo-agent",
                "SessionId": "sess-resume-concurrent",
                "RunId": "run-1",
                "CheckpointId": "ckpt-1",
                "ResumeAttemptId": "resume-1",
                "InvocationId": "run-ui-resume-1",
                "Stream": True,
            },
        )
        second_response = await client.post(
            "/agentengine/api/v1/ResumeRun",
            json={
                "AgentId": "demo-agent",
                "SessionId": "sess-resume-concurrent",
                "RunId": "run-1",
                "CheckpointId": "ckpt-1",
                "ResumeAttemptId": "resume-2",
                "InvocationId": "run-ui-resume-2",
                "Stream": True,
            },
        )

    assert first_response.status_code == 202
    assert second_response.status_code == 409
    assert second_response.json()["detail"]["code"] == "resume_already_running"


@pytest.mark.asyncio
async def test_detached_resume_key_claim_is_atomic_for_concurrent_requests():
    """Two simultaneous resume requests must not both reserve the same run."""
    server_app_module = importlib.import_module("ksadk.server.app")
    streaming = importlib.import_module("ksadk.server.routes.streaming")
    registry = server_app_module.app.state.runtime.stream_registry
    registry.clear()
    resume_key = ("sess-resume-atomic", "run-1")

    results = await asyncio.gather(
        streaming._claim_detached_resume_key(resume_key, "resume-invocation-1"),
        streaming._claim_detached_resume_key(resume_key, "resume-invocation-2"),
        return_exceptions=True,
    )

    accepted = [result for result in results if result is None]
    rejected = [result for result in results if isinstance(result, HTTPException)]
    assert len(accepted) == 1
    assert len(rejected) == 1
    assert rejected[0].status_code == 409
    assert rejected[0].detail["code"] == "resume_already_running"
    assert registry.active_resume_invocation_by_key[resume_key] in {
        "resume-invocation-1",
        "resume-invocation-2",
    }
    registry.clear()


@pytest.mark.asyncio
async def test_resume_run_action_rejects_unknown_checkpoint(monkeypatch):
    server_app_module = importlib.import_module("ksadk.server.app")
    service = InMemorySessionService()
    runner = _CheckpointResumeRunner()

    await service.create_session(
        agent_id="demo-agent", user_id="user-1", session_id="sess-resume-missing"
    )
    monkeypatch.setattr(server_app_module, "resolve_session_service", lambda: service)
    server_app_module.set_runner(runner)

    transport = httpx.ASGITransport(app=server_app_module.app)
    async with httpx.AsyncClient(transport=transport, base_url="http://ksadk.local") as client:
        response = await client.post(
            "/agentengine/api/v1/ResumeRun",
            json={
                "AgentId": "demo-agent",
                "SessionId": "sess-resume-missing",
                "RunId": "run-unknown",
                "CheckpointId": "ckpt-unknown",
                "Stream": False,
            },
        )

    assert response.status_code == 404
    assert runner.calls == []
    events = await service.get_events("sess-resume-missing")
    assert events == []


@pytest.mark.asyncio
async def test_append_run_status_event_deduplicates_across_bounded_pages():
    conversation_runtime = importlib.import_module("ksadk.conversations.runtime")
    service = _BoundedReadSessionService()
    session_id = "sess-dedupe-status-bounded"
    await service.create_session(
        agent_id="demo-agent",
        user_id="user-1",
        session_id=session_id,
    )
    original = await service.append_event(
        session_id,
        SessionEvent(
            id="evt-original-status",
            author="demo-agent",
            event_type="run_status",
            content={"status": "in_progress"},
            metadata={"status": "in_progress"},
            invocation_id="inv-bounded-status",
        ),
    )
    for index in range(500):
        await service.append_event(
            session_id,
            SessionEvent(
                id=f"evt-filler-{index}",
                author="demo-agent",
                event_type="stage_progress",
                content={"index": index},
                invocation_id="inv-bounded-status",
            ),
        )

    duplicate = await conversation_runtime.append_run_status_event(
        session_id=session_id,
        author="demo-agent",
        status="in_progress",
        invocation_id="inv-bounded-status",
        session_service_provider=lambda: service,
    )

    assert duplicate.id == original.id
    # The invocation/type predicate is now pushed into bounded storage queries.
    assert service.event_read_limits == []
    assert service.event_query_limits == [500]
    assert await service.count_events(session_id) == 501


@pytest.mark.asyncio
@pytest.mark.parametrize("filtered_reads", [True, False])
async def test_append_run_checkpoint_event_deduplicates_across_bounded_pages(filtered_reads):
    conversation_runtime = importlib.import_module("ksadk.conversations.runtime")

    class CheckpointService(_BoundedReadSessionService):
        async def query_events(self, query):
            if not filtered_reads:
                raise NotImplementedError
            return await super().query_events(query)

    service = CheckpointService()
    session_id = "sess-dedupe-checkpoint-bounded"
    await service.create_session(
        agent_id="demo-agent",
        user_id="user-1",
        session_id=session_id,
    )
    original = await service.append_event(
        session_id,
        SessionEvent(
            id="evt-original-checkpoint",
            author="demo-agent",
            event_type="run_checkpoint",
            content={"status": "checkpointed"},
            metadata={
                "run_id": "run-bounded",
                "checkpoint_id": "ckpt-bounded",
                "framework": "langgraph",
            },
            invocation_id="inv-bounded-checkpoint",
        ),
    )
    for index in range(500):
        await service.append_event(
            session_id,
            SessionEvent(
                id=f"evt-checkpoint-filler-{index}",
                author="demo-agent",
                event_type="stage_progress",
                content={"index": index},
                invocation_id="inv-bounded-checkpoint",
            ),
        )

    duplicate = await conversation_runtime.append_run_checkpoint_event(
        session_id=session_id,
        author="demo-agent",
        run_id="run-bounded",
        checkpoint_id="ckpt-bounded",
        framework="langgraph",
        framework_ref={"langgraph": {"checkpoint_id": "ckpt-bounded"}},
        invocation_id="inv-bounded-checkpoint",
        session_service_provider=lambda: service,
    )

    assert duplicate.id == original.id
    if filtered_reads:
        assert not service.event_read_limits
    else:
        assert service.event_read_limits == [500, 1]


@pytest.mark.asyncio
async def test_append_run_checkpoint_event_deduplicates_same_checkpoint(monkeypatch):
    conversation_runtime = importlib.import_module("ksadk.conversations.runtime")
    service = InMemorySessionService()

    await service.create_session(
        agent_id="demo-agent",
        user_id="user-1",
        session_id="sess-dedupe-checkpoint",
    )

    first = await conversation_runtime.append_run_checkpoint_event(
        session_id="sess-dedupe-checkpoint",
        author="demo-agent",
        run_id="run-1",
        checkpoint_id="ckpt-1",
        framework="langgraph",
        framework_ref={
            "langgraph": {
                "thread_id": "tenant:agent:sess-dedupe-checkpoint",
                "checkpoint_id": "ckpt-1",
            }
        },
        phase="runner",
        invocation_id="inv-runner",
        session_service_provider=lambda: service,
    )
    second = await conversation_runtime.append_run_checkpoint_event(
        session_id="sess-dedupe-checkpoint",
        author="demo-agent",
        run_id="run-1",
        checkpoint_id="ckpt-1",
        framework="langgraph",
        framework_ref={
            "langgraph": {
                "thread_id": "tenant:agent:sess-dedupe-checkpoint",
                "checkpoint_id": "ckpt-1",
            }
        },
        phase="stream",
        invocation_id="inv-framework",
        session_service_provider=lambda: service,
    )

    events = await service.get_events("sess-dedupe-checkpoint")
    checkpoint_events = [event for event in events if event.event_type == "run_checkpoint"]
    assert len(checkpoint_events) == 1
    assert second.id == first.id


@pytest.mark.asyncio
async def test_get_checkpoint_resume_preview_summarizes_checkpoint_and_tool_receipts(monkeypatch):
    server_app_module = importlib.import_module("ksadk.server.app")
    conversation_runtime = importlib.import_module("ksadk.conversations.runtime")
    service = InMemorySessionService()
    runner = _CheckpointResumeRunner()

    await service.create_session(agent_id="demo-agent", user_id="user-1", session_id="sess-preview")
    monkeypatch.setattr(server_app_module, "resolve_session_service", lambda: service)
    server_app_module.set_runner(runner)
    await service.append_event(
        "sess-preview",
        SessionEvent(
            id="evt-tool",
            author="tool",
            event_type="tool_result",
            content={"role": "user", "parts": [{"text": "{'ok': True}"}]},
            metadata={
                "tool_name": "write_workspace_file",
                "tool_args": {"path": "notes.txt", "content": "hello"},
                "tool_output": {"ok": True, "path": "notes.txt"},
                "run_id": "run-1",
                "tool_receipt": {
                    "receipt_id": "tr_1",
                    "idempotency_key": "tool_receipt:abc",
                    "tool_name": "write_workspace_file",
                    "tool_call_id": "call_write",
                    "run_id": "run-1",
                    "checkpoint_id": "",
                    "status": "completed",
                    "created_at": 10.0,
                },
            },
            invocation_id="inv-tool",
        ),
    )
    await conversation_runtime.append_run_checkpoint_event(
        session_id="sess-preview",
        author="demo-agent",
        run_id="run-1",
        checkpoint_id="ckpt-1",
        framework="langgraph",
        framework_ref={
            "langgraph": {"thread_id": "tenant:agent:sess-preview", "checkpoint_id": "ckpt-1"}
        },
        phase="tool_result",
        invocation_id="inv-1",
        session_service_provider=lambda: service,
    )

    transport = httpx.ASGITransport(app=server_app_module.app)
    async with httpx.AsyncClient(transport=transport, base_url="http://ksadk.local") as client:
        response = await client.post(
            "/agentengine/api/v1/GetCheckpointResumePreview",
            json={
                "AgentId": "demo-agent",
                "SessionId": "sess-preview",
                "RunId": "run-1",
                "CheckpointId": "ckpt-1",
            },
        )

    assert response.status_code == 200
    preview = response.json()["Data"]["Preview"]
    assert preview["Checkpoint"]["CheckpointId"] == "ckpt-1"
    assert preview["Capabilities"]["CheckpointResume"] is True
    assert preview["Risk"]["Level"] == "medium"
    assert preview["Risk"]["DuplicateSideEffectRisk"] is True
    assert preview["ToolReceipts"][0]["ToolName"] == "write_workspace_file"
    assert preview["ToolReceipts"][0]["Status"] == "completed"


@pytest.mark.asyncio
async def test_checkpoint_preview_bounds_receipts_but_counts_full_risk(monkeypatch):
    server_app_module = importlib.import_module("ksadk.server.app")
    service = _BoundedReadSessionService()
    await service.create_session(
        agent_id="demo-agent",
        user_id="user-1",
        session_id="sess-preview-bounded",
    )
    monkeypatch.setattr(server_app_module, "resolve_session_service", lambda: service)
    for index in range(501):
        side_effect = index == 500
        await service.append_event(
            "sess-preview-bounded",
            SessionEvent(
                id=f"evt-receipt-{index}",
                author="tool",
                event_type="tool_result",
                content={"text": "failed" if side_effect else "ok"},
                metadata={
                    "tool_name": "write_workspace_file" if side_effect else "search",
                    "run_id": "run-bounded",
                    "tool_receipt": {
                        "receipt_id": f"tr-{index}",
                        "idempotency_key": f"receipt-{index}",
                        "tool_name": "write_workspace_file" if side_effect else "search",
                        "tool_call_id": f"call-{index}",
                        "run_id": "run-bounded",
                        "checkpoint_id": "",
                        "status": "failed" if side_effect else "completed",
                    },
                },
                invocation_id="inv-bounded",
            ),
        )
    await service.append_event(
        "sess-preview-bounded",
        SessionEvent(
            id="evt-checkpoint-bounded",
            author="demo-agent",
            event_type="run_checkpoint",
            content={"status": "checkpointed"},
            metadata={
                "run_id": "run-bounded",
                "checkpoint_id": "ckpt-bounded",
                "framework": "langgraph",
                "framework_ref": {"langgraph": {"checkpoint_id": "ckpt-bounded"}},
                "is_resumable": True,
                "resume_status": "resumable",
            },
            invocation_id="inv-bounded",
        ),
    )

    transport = httpx.ASGITransport(app=server_app_module.app)
    async with httpx.AsyncClient(transport=transport, base_url="http://ksadk.local") as client:
        response = await client.post(
            "/agentengine/api/v1/GetCheckpointResumePreview",
            json={
                "AgentId": "demo-agent",
                "UserId": "user-1",
                "SessionId": "sess-preview-bounded",
                "RunId": "run-bounded",
                "CheckpointId": "ckpt-bounded",
            },
        )

    assert response.status_code == 200
    preview = response.json()["Data"]["Preview"]
    assert len(preview["ToolReceipts"]) == 500
    assert preview["ToolReceiptsTruncated"] is True
    assert preview["Summary"]["ToolReceiptCount"] == 501
    assert preview["Risk"] == {
        "Level": "high",
        "DuplicateSideEffectRisk": True,
        "SideEffectReceiptCount": 1,
        "FailedReceiptCount": 1,
    }
    assert service.event_read_limits
    assert max(service.event_read_limits) <= 500


@pytest.mark.asyncio
async def test_list_tool_receipts_filters_by_agent_session_run_and_checkpoint(monkeypatch):
    server_app_module = importlib.import_module("ksadk.server.app")
    service = InMemorySessionService()
    runner = _DummyRunner()

    await service.create_session(
        agent_id="demo-agent", user_id="user-1", session_id="sess-receipts"
    )
    await service.create_session(
        agent_id="other-agent", user_id="user-1", session_id="sess-other-receipts"
    )
    monkeypatch.setattr(server_app_module, "resolve_session_service", lambda: service)
    server_app_module.set_runner(runner)

    await service.append_event(
        "sess-receipts",
        SessionEvent(
            id="evt-receipt-1",
            author="tool",
            event_type="tool_result",
            content={"role": "user", "parts": [{"text": "{'ok': True}"}]},
            metadata={
                "tool_name": "write_workspace_file",
                "run_id": "run-1",
                "tool_receipt": {
                    "receipt_id": "tr_1",
                    "idempotency_key": "tool_receipt:1",
                    "tool_name": "write_workspace_file",
                    "tool_call_id": "call-1",
                    "run_id": "run-1",
                    "checkpoint_id": "ckpt-1",
                    "status": "completed",
                    "replayed": False,
                },
            },
            invocation_id="inv-1",
        ),
    )
    await service.append_event(
        "sess-receipts",
        SessionEvent(
            id="evt-receipt-2",
            author="tool",
            event_type="tool_result",
            content={"role": "user", "parts": [{"text": "{'ok': True}"}]},
            metadata={
                "tool_name": "send_notification",
                "run_id": "run-2",
                "tool_receipt": {
                    "receipt_id": "tr_2",
                    "idempotency_key": "tool_receipt:2",
                    "tool_name": "send_notification",
                    "tool_call_id": "call-2",
                    "run_id": "run-2",
                    "checkpoint_id": "ckpt-2",
                    "status": "completed",
                },
            },
            invocation_id="inv-2",
        ),
    )

    transport = httpx.ASGITransport(app=server_app_module.app)
    async with httpx.AsyncClient(transport=transport, base_url="http://ksadk.local") as client:
        response = await client.post(
            "/agentengine/api/v1/ListToolReceipts",
            json={
                "AgentId": "demo-agent",
                "SessionId": "sess-receipts",
                "RunId": "run-1",
                "CheckpointId": "ckpt-1",
            },
        )
        wrong_agent = await client.post(
            "/agentengine/api/v1/ListToolReceipts",
            json={"AgentId": "other-agent", "SessionId": "sess-receipts"},
        )

    assert response.status_code == 200
    receipts = response.json()["Data"]["ToolReceipts"]
    assert [receipt["ReceiptId"] for receipt in receipts] == ["tr_1"]
    assert receipts[0]["ToolName"] == "write_workspace_file"
    assert receipts[0]["RunId"] == "run-1"
    assert receipts[0]["CheckpointId"] == "ckpt-1"
    assert wrong_agent.status_code == 404


@pytest.mark.asyncio
async def test_checkpoint_and_receipt_lists_page_from_latest_with_bounded_reads(monkeypatch):
    server_app_module = importlib.import_module("ksadk.server.app")
    service = _BoundedReadSessionService()
    await service.create_session(
        agent_id="demo-agent",
        user_id="user-1",
        session_id="sess-checkpoint-pages",
    )
    monkeypatch.setattr(server_app_module, "resolve_session_service", lambda: service)
    for index in range(3):
        await service.append_event(
            "sess-checkpoint-pages",
            SessionEvent(
                id=f"evt-receipt-page-{index}",
                author="tool",
                event_type="tool_result",
                content={"text": "ok"},
                metadata={
                    "tool_name": "search",
                    "run_id": "run-pages",
                    "tool_receipt": {
                        "receipt_id": f"tr-page-{index}",
                        "tool_name": "search",
                        "tool_call_id": f"call-page-{index}",
                        "run_id": "run-pages",
                        "checkpoint_id": f"ckpt-page-{index}",
                        "status": "completed",
                    },
                },
                invocation_id="inv-pages",
            ),
        )
        await service.append_event(
            "sess-checkpoint-pages",
            SessionEvent(
                id=f"evt-checkpoint-page-{index}",
                author="demo-agent",
                event_type="run_checkpoint",
                content={"status": "checkpointed"},
                metadata={
                    "run_id": "run-pages",
                    "checkpoint_id": f"ckpt-page-{index}",
                    "framework": "langgraph",
                    "framework_ref": {"langgraph": {"checkpoint_id": f"ckpt-page-{index}"}},
                    "is_resumable": True,
                    "resume_status": "resumable",
                },
                invocation_id="inv-pages",
            ),
        )

    transport = httpx.ASGITransport(app=server_app_module.app)
    async with httpx.AsyncClient(transport=transport, base_url="http://ksadk.local") as client:
        checkpoints = await client.post(
            "/agentengine/api/v1/ListSessionCheckpoints",
            json={
                "AgentId": "demo-agent",
                "UserId": "user-1",
                "SessionId": "sess-checkpoint-pages",
                "Offset": 1,
                "Limit": 1,
            },
        )
        receipts = await client.post(
            "/agentengine/api/v1/ListToolReceipts",
            json={
                "AgentId": "demo-agent",
                "UserId": "user-1",
                "SessionId": "sess-checkpoint-pages",
                "Offset": 1,
                "Limit": 1,
            },
        )

    checkpoint_data = checkpoints.json()["Data"]
    assert checkpoint_data["Total"] == 3
    assert checkpoint_data["Offset"] == 1
    assert checkpoint_data["Limit"] == 1
    assert [item["CheckpointId"] for item in checkpoint_data["Checkpoints"]] == ["ckpt-page-1"]
    receipt_data = receipts.json()["Data"]
    assert receipt_data["Total"] == 3
    assert receipt_data["Offset"] == 1
    assert receipt_data["Limit"] == 1
    assert [item["ReceiptId"] for item in receipt_data["ToolReceipts"]] == ["tr-page-1"]
    assert service.event_query_limits
    assert max(service.event_query_limits) <= 500


@pytest.mark.asyncio
async def test_run_agent_action_passes_model_options_to_runner(monkeypatch):
    server_app_module = importlib.import_module("ksadk.server.app")
    service = InMemorySessionService()
    runner = _DummyRunner()

    monkeypatch.setattr(server_app_module, "resolve_session_service", lambda: service)
    server_app_module.set_runner(runner)

    transport = httpx.ASGITransport(app=server_app_module.app)
    async with httpx.AsyncClient(transport=transport, base_url="http://ksadk.local") as client:
        response = await client.post(
            "/agentengine/api/v1/RunAgent",
            json={
                "AgentId": "demo-agent",
                "Messages": [{"role": "user", "content": "hello"}],
                "Stream": False,
                "Model": "glm-5.1",
                "ModelOptions": {"thinking": {"type": "disabled"}},
            },
        )

    assert response.status_code == 200
    assert runner.calls[-1]["model_options"] == {
        "thinking": {"type": "disabled"},
        "reasoning": {"effort": "none"},
        "max_reasoning_tokens": 0,
    }


@pytest.mark.asyncio
async def test_run_agent_exposes_nested_custom_metadata_to_runtime_context(monkeypatch):
    server_app_module = importlib.import_module("ksadk.server.app")
    service = InMemorySessionService()
    runner = _DummyRunner()

    monkeypatch.setattr(server_app_module, "resolve_session_service", lambda: service)
    server_app_module.set_runner(runner)

    custom_metadata = {
        "tenant": "acme",
        "trace_id": "caller-trace",
        "biz": {"order_id": "o-9"},
    }
    request_metadata = {
        **custom_metadata,
        "agentengine": {
            "invocation_id": "internal-invocation",
            "tool_approval_mode": "risk",
        },
    }
    transport = httpx.ASGITransport(app=server_app_module.app)
    async with httpx.AsyncClient(transport=transport, base_url="http://ksadk.local") as client:
        response = await client.post(
            "/agentengine/api/v1/RunAgent",
            json={
                "AgentId": "demo-agent",
                "Messages": [{"role": "user", "content": "hello"}],
                "Metadata": request_metadata,
                "ApiFormat": "responses",
                "Stream": False,
            },
        )

    assert response.status_code == 200
    response_metadata = response.json()["Data"]["metadata"]
    assert {
        key: value for key, value in response_metadata.items() if key != "agentengine"
    } == custom_metadata
    assert response_metadata["agentengine"] == {
        "invocation_id": "internal-invocation",
        "tool_approval_mode": "risk",
    }
    assert runner.calls[-1]["platform_context"]["metadata"] == custom_metadata
    assert runner.calls[-1]["request_metadata"]["tool_approval_mode"] == "risk"


@pytest.mark.asyncio
async def test_run_agent_chat_completions_stream_exposes_custom_metadata_internally(monkeypatch):
    server_app_module = importlib.import_module("ksadk.server.app")
    service = InMemorySessionService()
    runner = _DummyRunner()

    monkeypatch.setattr(server_app_module, "resolve_session_service", lambda: service)
    server_app_module.set_runner(runner)

    custom_metadata = {"tenant": "acme", "biz": {"order_id": "o-9"}}
    invocation_id = "run_chat_metadata_stream"
    transport = httpx.ASGITransport(app=server_app_module.app)
    async with httpx.AsyncClient(transport=transport, base_url="http://ksadk.local") as client:
        response = await client.post(
            "/agentengine/api/v1/RunAgent",
            json={
                "AgentId": "demo-agent",
                "Messages": [{"role": "user", "content": "hello"}],
                "Metadata": custom_metadata,
                "InvocationId": invocation_id,
                "ApiFormat": "chat_completions",
                "Stream": True,
            },
        )

    assert response.status_code == 200
    assert runner.calls[-1]["platform_context"]["metadata"] == custom_metadata
    assert runner.calls[-1]["invocation_id"] == invocation_id


@pytest.mark.asyncio
async def test_subscribe_run_events_streams_events_appended_after_subscription(monkeypatch):
    server_app_module = importlib.import_module("ksadk.server.app")
    service = InMemorySessionService()

    monkeypatch.setattr(server_app_module, "resolve_session_service", lambda: service)
    server_app_module.set_runner(_DummyRunner())

    session = await service.create_session(
        agent_id="demo-agent",
        user_id="user-1",
        session_id="sess-subscribe",
    )
    in_progress = await service.append_event(
        session.id,
        SessionEvent.from_dict(
            {
                "author": "demo-agent",
                "eventType": "run_status",
                "invocationId": "inv-live",
                "content": {"status": "in_progress"},
            },
            session_id=session.id,
        ),
    )

    async def append_later():
        await asyncio.sleep(0.02)
        await service.append_event(
            session.id,
            SessionEvent.from_dict(
                {
                    "author": "demo-agent",
                    "eventType": "assistant_message",
                    "invocationId": "inv-live",
                    "content": {"role": "model", "parts": [{"text": "hello"}]},
                },
                session_id=session.id,
            ),
        )
        await service.append_event(
            session.id,
            SessionEvent.from_dict(
                {
                    "author": "demo-agent",
                    "eventType": "run_status",
                    "invocationId": "inv-live",
                    "content": {"status": "completed"},
                },
                session_id=session.id,
            ),
        )

    task = asyncio.create_task(append_later())
    transport = httpx.ASGITransport(app=server_app_module.app)
    async with httpx.AsyncClient(transport=transport, base_url="http://ksadk.local") as client:
        response = await client.get(
            "/agentengine/api/v1/SubscribeRunEvents",
            params={
                "SessionId": session.id,
                "InvocationId": "inv-live",
                "AfterSeqId": str(in_progress.seq_id),
            },
        )
    await task

    assert response.status_code == 200
    payloads = [
        json.loads(line.removeprefix("data: "))
        for line in response.text.splitlines()
        if line.startswith("data: ") and line.strip() != "data: [DONE]"
    ]
    assert [payload["EventType"] for payload in payloads] == [
        "assistant_message",
        "run_status",
    ]
    assert payloads[0]["Content"]["parts"][0]["text"] == "hello"
    assert payloads[-1]["Content"]["status"] == "completed"


@pytest.mark.asyncio
async def test_subscribe_run_events_replays_admitted_responses_before_first_event(monkeypatch):
    from ksadk.events.session_event import SessionServiceEventStore
    from ksadk.kernel import ingress
    from ksadk.kernel.control import AgentKernel
    from ksadk.kernel.execution_grants import execution_grant_run_id
    from ksadk.kernel.memory_store import InMemoryAgentKernelStore

    server_app_module = importlib.import_module("ksadk.server.app")
    service = InMemorySessionService()
    session = await service.create_session("demo-agent", "user-1", session_id="sess-reconnect")
    unrelated = await service.create_session("demo-agent", "user-1", session_id="sess-other")
    monkeypatch.setattr(server_app_module, "resolve_session_service", lambda: service)
    server_app_module.set_runner(_DummyRunner())

    issuer = ingress.InProcessPermitIssuer()
    events = SessionServiceEventStore(service)
    kernel = AgentKernel(InMemoryAgentKernelStore(events), events, issuer.verifier())
    monkeypatch.setenv("AGENT_KERNEL_AUTHORITY_MODE", "local")
    monkeypatch.setenv("AGENT_KERNEL_ENABLED", "1")
    monkeypatch.setattr(ingress, "_default_issuer_singleton", issuer)
    monkeypatch.setattr(ingress, "_kernel", kernel)

    request_id = "run-browser-request"
    trusted = ingress.trusted_context(
        source_kind="responses", source_ref=request_id, session_id=session.id,
    )
    command = ingress.map_responses_request(
        session_id=session.id, idempotency_key=request_id, content="hello", trusted=trusted,
    )
    receipt = await kernel.submit(command, permit=trusted.permit)
    assert receipt.status == "accepted"
    run_id = execution_grant_run_id(command)
    store = RuntimeEventStore(service)
    response_started = asyncio.Event()

    async def app(scope, receive, send):
        async def send_and_signal(message):
            if message["type"] == "http.response.start" and message["status"] == 200:
                response_started.set()
            await send(message)
        await server_app_module.app(scope, receive, send_and_signal)

    async def publish_terminal():
        await response_started.wait()
        await store.append_one(
            session.id,
            RunCompleted(
                schema_version=2, event_id="terminal-reconnect", seq=1, timestamp=1.0,
                run_id=run_id, scope_id="scope-reconnect", source=SourceRef(framework="ksadk"),
                status="completed", output_refs=(),
            ),
        )

    path = "/agentengine/api/v1/SubscribeRunEvents"
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://ksadk.local") as client:
        rejected = await client.get(
            path, params={"SessionId": unrelated.id, "InvocationId": request_id},
        )
        assert rejected.status_code == 409
        first, _ = await asyncio.wait_for(asyncio.gather(
            client.get(path, params={"SessionId": session.id, "InvocationId": request_id}),
            publish_terminal(),
        ), timeout=5)
        # The first stream finished; check that a reconnect gets the same
        # persisted event, with the request ID kept on the public envelope.
        replay = await asyncio.wait_for(
            client.get(path, params={"SessionId": session.id, "InvocationId": request_id}),
            timeout=5,
        )

    assert first.status_code == replay.status_code == 200
    assert [line for line in first.text.splitlines() if line.startswith("data: ")] == [
        line for line in replay.text.splitlines() if line.startswith("data: ")
    ]
    line, done = [line for line in replay.text.splitlines() if line.startswith("data: ")]
    payload = json.loads(line.removeprefix("data: "))
    assert payload["InvocationId"] == request_id
    assert payload["EventType"] == "run.completed"
    assert payload["Content"]["runtime_event"]["run_id"] == run_id
    assert done == "data: [DONE]"


@pytest.mark.asyncio
async def test_subscribe_run_events_rejects_run_from_another_session(monkeypatch):
    server_app_module = importlib.import_module("ksadk.server.app")
    service = InMemorySessionService()
    monkeypatch.setattr(server_app_module, "resolve_session_service", lambda: service)
    server_app_module.set_runner(_DummyRunner())

    for session_id, invocation_id in (
        ("sess-subscribe-a", "run-a"),
        ("sess-subscribe-b", "run-b"),
    ):
        await service.create_session(
            agent_id="demo-agent",
            user_id="user-1",
            session_id=session_id,
        )
        await service.append_event(
            session_id,
            SessionEvent.from_dict(
                {
                    "author": "demo-agent",
                    "eventType": "run_status",
                    "invocationId": invocation_id,
                    "content": {"status": "in_progress"},
                },
                session_id=session_id,
            ),
        )

    transport = httpx.ASGITransport(app=server_app_module.app)
    async with httpx.AsyncClient(transport=transport, base_url="http://ksadk.local") as client:
        response = await client.get(
            "/agentengine/api/v1/SubscribeRunEvents",
            params={
                "SessionId": "sess-subscribe-a",
                "InvocationId": "run-b",
            },
        )

    assert response.status_code == 409


@pytest.mark.asyncio
async def test_subscribe_run_events_pages_forward_without_skipping_target_events(monkeypatch):
    server_app_module = importlib.import_module("ksadk.server.app")
    service = _BoundedReadSessionService()
    monkeypatch.setattr(server_app_module, "resolve_session_service", lambda: service)
    server_app_module.set_runner(_DummyRunner())
    session = await service.create_session(
        agent_id="demo-agent",
        user_id="user-1",
        session_id="sess-subscribe-bounded",
    )
    in_progress = await service.append_event(
        session.id,
        SessionEvent.from_dict(
            {
                "author": "demo-agent",
                "eventType": "run_status",
                "invocationId": "inv-target",
                "content": {"status": "in_progress"},
            },
            session_id=session.id,
        ),
    )
    for index in range(501):
        await service.append_event(
            session.id,
            SessionEvent.from_dict(
                {
                    "author": "demo-agent",
                    "eventType": "reasoning",
                    "invocationId": "inv-other",
                    "content": {"text": f"other-{index}"},
                },
                session_id=session.id,
            ),
        )
    terminal = await service.append_event(
        session.id,
        SessionEvent.from_dict(
            {
                "author": "demo-agent",
                "eventType": "run_status",
                "invocationId": "inv-target",
                "content": {"status": "completed"},
            },
            session_id=session.id,
        ),
    )

    transport = httpx.ASGITransport(app=server_app_module.app)
    async with httpx.AsyncClient(transport=transport, base_url="http://ksadk.local") as client:
        response = await client.get(
            "/agentengine/api/v1/SubscribeRunEvents",
            params={
                "SessionId": session.id,
                "InvocationId": "inv-target",
                "AfterSeqId": in_progress.seq_id,
            },
        )

    assert response.status_code == 200
    payloads = [
        json.loads(line.removeprefix("data: "))
        for line in response.text.splitlines()
        if line.startswith("data: ") and line.strip() != "data: [DONE]"
    ]
    assert [payload["SeqId"] for payload in payloads] == [terminal.seq_id]
    assert response.text.endswith("data: [DONE]\n\n")
    assert not service.event_read_limits
    assert service.event_query_limits
    assert max(service.event_query_limits) <= 32


@pytest.mark.asyncio
async def test_subscribe_run_events_keeps_idle_reconnect_alive(monkeypatch):
    server_app_module = importlib.import_module("ksadk.server.app")
    service = InMemorySessionService()

    monkeypatch.setattr(server_app_module, "resolve_session_service", lambda: service)
    monkeypatch.setattr(server_app_module, "SSE_HEARTBEAT_INTERVAL_SECONDS", 0)
    server_app_module.set_runner(_DummyRunner())

    session = await service.create_session(
        agent_id="demo-agent",
        user_id="user-1",
        session_id="sess-subscribe-heartbeat",
    )
    in_progress = await service.append_event(
        session.id,
        SessionEvent.from_dict(
            {
                "author": "demo-agent",
                "eventType": "run_status",
                "invocationId": "inv-heartbeat",
                "content": {"status": "in_progress"},
            },
            session_id=session.id,
        ),
    )

    async def append_completed_later():
        await asyncio.sleep(0.01)
        await service.append_event(
            session.id,
            SessionEvent.from_dict(
                {
                    "author": "demo-agent",
                    "eventType": "run_status",
                    "invocationId": "inv-heartbeat",
                    "content": {"status": "completed"},
                },
                session_id=session.id,
            ),
        )

    task = asyncio.create_task(append_completed_later())
    transport = httpx.ASGITransport(app=server_app_module.app)
    async with httpx.AsyncClient(transport=transport, base_url="http://ksadk.local") as client:
        response = await client.get(
            "/agentengine/api/v1/SubscribeRunEvents",
            params={
                "SessionId": session.id,
                "InvocationId": "inv-heartbeat",
                "AfterSeqId": str(in_progress.seq_id),
            },
        )
    await task

    assert response.status_code == 200
    assert ": heartbeat\n\n" in response.text
    assert '"status": "completed"' in response.text
    assert response.text.endswith("data: [DONE]\n\n")


@pytest.mark.asyncio
async def test_subscribe_run_events_reconnects_without_replaying_consumed_events(monkeypatch):
    server_app_module = importlib.import_module("ksadk.server.app")
    service = InMemorySessionService()

    monkeypatch.setattr(server_app_module, "resolve_session_service", lambda: service)
    server_app_module.set_runner(_DummyRunner())

    session = await service.create_session(
        agent_id="demo-agent",
        user_id="user-1",
        session_id="sess-subscribe-reconnect",
    )
    in_progress = await service.append_event(
        session.id,
        SessionEvent.from_dict(
            {
                "author": "demo-agent",
                "eventType": "run_status",
                "invocationId": "inv-reconnect",
                "content": {"status": "in_progress"},
            },
            session_id=session.id,
        ),
    )
    assistant = await service.append_event(
        session.id,
        SessionEvent.from_dict(
            {
                "author": "demo-agent",
                "eventType": "assistant_message",
                "invocationId": "inv-reconnect",
                "content": {"role": "model", "parts": [{"text": "halfway"}]},
            },
            session_id=session.id,
        ),
    )
    await service.append_event(
        session.id,
        SessionEvent.from_dict(
            {
                "author": "demo-agent",
                "eventType": "run_status",
                "invocationId": "other-invocation",
                "content": {"status": "completed"},
            },
            session_id=session.id,
        ),
    )

    async def append_completed_later():
        await asyncio.sleep(0.02)
        await service.append_event(
            session.id,
            SessionEvent.from_dict(
                {
                    "author": "demo-agent",
                    "eventType": "run_status",
                    "invocationId": "inv-reconnect",
                    "content": {"status": "completed"},
                },
                session_id=session.id,
            ),
        )

    task = asyncio.create_task(append_completed_later())
    transport = httpx.ASGITransport(app=server_app_module.app)
    async with httpx.AsyncClient(transport=transport, base_url="http://ksadk.local") as client:
        first_response = await client.get(
            "/agentengine/api/v1/SubscribeRunEvents",
            params={
                "SessionId": session.id,
                "InvocationId": "inv-reconnect",
                "AfterSeqId": 0,
            },
        )
        second_response = await client.get(
            "/agentengine/api/v1/SubscribeRunEvents",
            params={
                "SessionId": session.id,
                "InvocationId": "inv-reconnect",
                "AfterSeqId": str(assistant.seq_id),
            },
        )
    await task

    assert first_response.status_code == 200
    first_payloads = [
        json.loads(line.removeprefix("data: "))
        for line in first_response.text.splitlines()
        if line.startswith("data: ") and line.strip() != "data: [DONE]"
    ]
    assert [payload["SeqId"] for payload in first_payloads[:2]] == [
        in_progress.seq_id,
        assistant.seq_id,
    ]

    assert second_response.status_code == 200
    second_payloads = [
        json.loads(line.removeprefix("data: "))
        for line in second_response.text.splitlines()
        if line.startswith("data: ") and line.strip() != "data: [DONE]"
    ]
    assert [payload["EventType"] for payload in second_payloads] == ["run_status"]
    assert second_payloads[0]["SeqId"] > assistant.seq_id
    assert second_payloads[0]["Content"]["status"] == "completed"


@pytest.mark.asyncio
async def test_run_agent_stream_continues_after_client_disconnect(monkeypatch):
    server_app_module = importlib.import_module("ksadk.server.app")
    service = InMemorySessionService()
    runner = _SlowStreamingRunner()

    monkeypatch.setattr(server_app_module, "resolve_session_service", lambda: service)
    server_app_module.set_runner(runner)

    transport = httpx.ASGITransport(app=server_app_module.app)
    async with httpx.AsyncClient(transport=transport, base_url="http://ksadk.local") as client:
        async with client.stream(
            "POST",
            "/agentengine/api/v1/RunAgent",
            json={
                "AgentId": "demo-agent",
                "SessionId": "sess-detached-run",
                "Messages": [{"role": "user", "content": "hello"}],
                "Stream": True,
                "ApiFormat": "responses",
            },
        ) as response:
            assert response.status_code == 200
            async for line in response.aiter_lines():
                if line.startswith("data: ") and "response.created" in line:
                    break

    for _ in range(20):
        events = await service.get_events("sess-detached-run")
        if (
            events
            and events[-1].event_type == "run_status"
            and events[-1].content.get("status") == "completed"
        ):
            break
        await asyncio.sleep(0.02)

    events = await service.get_events("sess-detached-run")
    assert [event.event_type for event in events] == [
        "user_message",
        "run.started",
        "run_status",
        # text deltas and the terminal snapshot share one final-answer lifecycle.
        "item.started",
        "item.updated",
        "item.updated",
        "item.completed",
        "run.completed",
        "run_status",
    ]
    # final_answer item.completed carries the authoritative output text
    assert events[6].content["runtime_event"]["snapshot"]["parts"][0]["text"] == "hello"
    assert events[-1].content["status"] == "completed"


@pytest.mark.asyncio
async def test_background_run_exposes_partial_assistant_text_to_session_history(monkeypatch):
    """A refresh can recover the assistant text produced before the browser left."""
    server_app_module = importlib.import_module("ksadk.server.app")
    service = InMemorySessionService()
    runner = _PausedAfterFirstTextRunner()

    monkeypatch.setattr(server_app_module, "resolve_session_service", lambda: service)
    server_app_module.set_runner(runner)

    transport = httpx.ASGITransport(app=server_app_module.app)
    try:
        async with httpx.AsyncClient(transport=transport, base_url="http://ksadk.local") as client:
            started = await client.post(
                "/agentengine/api/v1/RunAgent",
                json={
                    "AgentId": "demo-agent",
                    "SessionId": "sess-partial-history",
                    "Messages": [{"role": "user", "content": "写一篇长文"}],
                    "InvocationId": "run-partial-history",
                    "ApiFormat": "responses",
                    "Background": True,
                },
            )
            assert started.status_code == 200
            await asyncio.wait_for(runner.first_delta_consumed.wait(), timeout=1)

            restored = await client.post(
                "/agentengine/api/v1/ListSessionMessages",
                json={
                    "AgentId": "demo-agent",
                    "SessionId": "sess-partial-history",
                    "IncludeReasoning": True,
                    "IncludeToolEvents": True,
                },
            )

        assert restored.status_code == 200
        messages = restored.json()["Data"]["Messages"]
        assert [(message["Role"], message["Content"]["text"]) for message in messages] == [
            ("user", "写一篇长文"),
            ("assistant", "第一段正在生成。"),
        ]
        events = await service.get_events("sess-partial-history")
        # The canonical streaming path persists partial assistant text as
        # item.updated (message delta) events.
        deltas = [event for event in events if event.event_type == "item.updated"]
        assert len(deltas) >= 1, (
            f"expected >=1 item.updated, got {len(deltas)}; event types: {[e.event_type for e in events]}"
        )
        # The partial text "第一段正在生成。" should be in the item.updated event.
        delta_event = deltas[0]
        runtime_event = delta_event.content.get("runtime_event", {})
        update = runtime_event.get("update", {})
        assert update.get("text") == "第一段正在生成。"
        assert all(event.event_type != "assistant_message" for event in events)
    finally:
        runner.release.set()


@pytest.mark.asyncio
async def test_cancel_run_cancels_detached_stream_and_writes_cancelled_status(monkeypatch):
    server_app_module = importlib.import_module("ksadk.server.app")
    service = InMemorySessionService()
    runner = _CancellableStreamingRunner()

    monkeypatch.setattr(server_app_module, "resolve_session_service", lambda: service)
    server_app_module.set_runner(runner)

    invocation_id = "inv-cancel-detached"
    transport = httpx.ASGITransport(app=server_app_module.app)
    async with httpx.AsyncClient(transport=transport, base_url="http://ksadk.local") as client:
        server_app_module._detached_streaming_response(
            conversation.stream_responses_conversation_turn(
                runner=runner,
                agent_id="demo-agent",
                user_id="user",
                messages=[{"role": "user", "content": "hello"}],
                session_id="sess-cancel-run",
                model=None,
                prepare_runner=lambda _runner, _model: None,
                invocation_id=invocation_id,
                session_service_provider=lambda: service,
            ),
            invocation_id=invocation_id,
        )

        for _ in range(20):
            events = await service.get_events("sess-cancel-run")
            statuses = [
                event.content.get("status") for event in events if event.event_type == "run_status"
            ]
            if statuses == ["in_progress"]:
                break
            await asyncio.sleep(0.02)

        cancel_response = await client.post(
            "/agentengine/api/v1/CancelRun",
            json={"AgentId": "demo-agent", "InvocationId": invocation_id},
        )

    assert cancel_response.status_code == 200
    cancel_data = cancel_response.json()["Data"]
    assert cancel_data["Found"] is True
    assert cancel_data["Cancelled"] is True
    assert cancel_data["Status"] == "cancelling"

    for _ in range(20):
        events = await service.get_events("sess-cancel-run")
        if (
            events
            and events[-1].event_type == "run_status"
            and events[-1].content.get("status") == "cancelled"
        ):
            break
        await asyncio.sleep(0.02)

    events = await service.get_events("sess-cancel-run")
    event_types = [event.event_type for event in events]
    statuses = [event.content.get("status") for event in events if event.event_type == "run_status"]
    assert statuses == ["in_progress", "cancelled"]
    assert "assistant_message" not in event_types
    assert runner.cancel_requests == []


@pytest.mark.asyncio
async def test_cancel_run_rejects_detached_run_owned_by_another_session(monkeypatch):
    server_app_module = importlib.import_module("ksadk.server.app")
    service = InMemorySessionService()
    monkeypatch.setattr(server_app_module, "resolve_session_service", lambda: service)
    server_app_module.set_runner(_DummyRunner())
    for session_id in ("sess-cancel-a", "sess-cancel-b"):
        await service.create_session(
            agent_id="demo-agent",
            user_id="user",
            session_id=session_id,
        )

    invocation_id = "inv-detached-a"
    detached = SimpleNamespace(
        session_id="sess-cancel-a",
        cancel=lambda: True,
    )
    server_app_module._DETACHED_STREAMS_BY_INVOCATION[invocation_id] = detached
    try:
        transport = httpx.ASGITransport(app=server_app_module.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://ksadk.local") as client:
            response = await client.post(
                "/agentengine/api/v1/CancelRun",
                json={
                    "AgentId": "demo-agent",
                    "UserId": "user",
                    "SessionId": "sess-cancel-b",
                    "InvocationId": invocation_id,
                },
            )
    finally:
        server_app_module._DETACHED_STREAMS_BY_INVOCATION.pop(invocation_id, None)

    assert response.status_code == 409
    assert response.json()["detail"] == "InvocationId does not belong to SessionId"


@pytest.mark.asyncio
async def test_cancel_run_scans_session_in_bounded_pages(monkeypatch):
    server_app_module = importlib.import_module("ksadk.server.app")
    service = _BoundedReadSessionService()
    monkeypatch.setattr(server_app_module, "resolve_session_service", lambda: service)
    server_app_module.set_runner(_DummyRunner())
    session = await service.create_session(
        agent_id="demo-agent",
        user_id="user",
        session_id="sess-cancel-bounded",
    )
    for index in range(501):
        await service.append_event(
            session.id,
            SessionEvent(
                author="demo-agent",
                event_type="reasoning",
                content={"text": f"other-{index}"},
                invocation_id="inv-other",
            ),
        )
    await service.append_event(
        session.id,
        SessionEvent(
            author="demo-agent",
            event_type="run_status",
            content={"status": "in_progress"},
            invocation_id="inv-target",
        ),
    )

    transport = httpx.ASGITransport(app=server_app_module.app)
    async with httpx.AsyncClient(transport=transport, base_url="http://ksadk.local") as client:
        response = await client.post(
            "/agentengine/api/v1/CancelRun",
            json={
                "AgentId": "demo-agent",
                "UserId": "user",
                "SessionId": session.id,
                "InvocationId": "inv-target",
            },
        )

    assert response.status_code == 200
    assert not service.event_read_limits
    assert service.event_query_limits
    assert max(service.event_query_limits) <= 32


@pytest.mark.asyncio
async def test_delete_session_cancels_active_detached_stream_before_removing_session(monkeypatch):
    server_app_module = importlib.import_module("ksadk.server.app")
    service = InMemorySessionService()
    runner = _CancellableStreamingRunner()

    monkeypatch.setattr(server_app_module, "resolve_session_service", lambda: service)
    server_app_module.set_runner(runner)

    invocation_id = "inv-delete-detached"
    session_id = "sess-delete-detached"
    transport = httpx.ASGITransport(app=server_app_module.app)
    async with httpx.AsyncClient(transport=transport, base_url="http://ksadk.local") as client:
        server_app_module._detached_streaming_response(
            conversation.stream_responses_conversation_turn(
                runner=runner,
                agent_id="demo-agent",
                user_id="user",
                messages=[{"role": "user", "content": "hello"}],
                session_id=session_id,
                model=None,
                prepare_runner=lambda _runner, _model: None,
                invocation_id=invocation_id,
                session_service_provider=lambda: service,
            ),
            invocation_id=invocation_id,
            session_id=session_id,
        )

        for _ in range(20):
            events = await service.get_events(session_id)
            if any(event.event_type == "run_status" for event in events):
                break
            await asyncio.sleep(0.02)

        response = await client.post(
            "/agentengine/api/v1/DeleteSession",
            json={"SessionId": session_id},
        )

    assert response.status_code == 200
    assert response.json()["Data"]["Deleted"] is True
    assert invocation_id not in server_app_module._DETACHED_STREAMS_BY_INVOCATION
    assert await service.get_session(session_id) is None


@pytest.mark.asyncio
async def test_cancel_run_reports_not_running_for_unknown_runtime_handle(monkeypatch):
    server_app_module = importlib.import_module("ksadk.server.app")
    service = InMemorySessionService()
    runner = _OverrideStreamingRunner()

    monkeypatch.setattr(server_app_module, "resolve_session_service", lambda: service)
    server_app_module.set_runner(runner)

    transport = httpx.ASGITransport(app=server_app_module.app)
    async with httpx.AsyncClient(transport=transport, base_url="http://ksadk.local") as client:
        response = await client.post(
            "/agentengine/api/v1/CancelRun",
            json={"AgentId": "demo-agent", "InvocationId": "inv-unsupported"},
        )

    assert response.status_code == 200
    cancel_data = response.json()["Data"]
    assert cancel_data["Found"] is False
    assert cancel_data["Cancelled"] is False
    assert cancel_data["Status"] == "not_running"
    assert cancel_data["RuntimeCancelStatus"] == "not_running"


async def test_iter_with_idle_heartbeat_survives_slow_generator_frames(monkeypatch):
    """单帧间隔 > idle timeout 时，helper 发 ping 但不关闭原生 async generator，
    后续 chunk 仍能拿到（回归 wait_for(__anext__) 会 cancel 关闭 generator 的坑）。
    """
    server_app_module = importlib.import_module("ksadk.server.app")

    monkeypatch.setattr(
        server_app_module,
        "SSE_HEARTBEAT_INTERVAL_SECONDS",
        0.05,
    )

    async def slow_native_gen():
        for i in range(3):
            await asyncio.sleep(0.15)  # 单帧间隔 > 0.05s timeout
            yield {"i": i}

    seen: list[tuple[str, object]] = []
    async for kind, chunk in server_app_module._iter_with_idle_heartbeat(slow_native_gen()):
        seen.append((kind, chunk))

    heartbeats = [c for k, c in seen if k == "heartbeat"]
    chunks = [c for k, c in seen if k == "chunk"]
    assert heartbeats, "应至少发一次心跳"
    assert chunks == [{"i": 0}, {"i": 1}, {"i": 2}], f"所有 chunk 必须完整到达，实际: {chunks}"


async def test_iter_with_idle_heartbeat_propagates_upstream_error():
    server_app_module = importlib.import_module("ksadk.server.app")

    async def failing_gen():
        yield {"i": 0}
        raise RuntimeError("upstream boom")

    with pytest.raises(RuntimeError, match="upstream boom"):
        async for _ in server_app_module._iter_with_idle_heartbeat(failing_gen()):
            pass


async def test_iter_with_idle_heartbeat_completes_normally():
    server_app_module = importlib.import_module("ksadk.server.app")

    async def quick_gen():
        yield {"a": 1}
        yield {"a": 2}

    out = [c async for k, c in server_app_module._iter_with_idle_heartbeat(quick_gen())]
    assert out == [{"a": 1}, {"a": 2}]


async def test_iter_with_idle_heartbeat_propagates_source_cancelled_error(monkeypatch):
    """source 自身取消时应及时传播，不能被误判成正常结束或无限 heartbeat。"""
    server_app_module = importlib.import_module("ksadk.server.app")
    monkeypatch.setattr(server_app_module, "SSE_HEARTBEAT_INTERVAL_SECONDS", 0.05)

    async def cancelling_gen():
        yield {"i": 0}
        await asyncio.sleep(0.01)
        raise asyncio.CancelledError()

    async def consume() -> None:
        async for kind, chunk in server_app_module._iter_with_idle_heartbeat(cancelling_gen()):
            del kind, chunk

    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(consume(), timeout=2.0)


async def test_iter_with_idle_heartbeat_cleans_pump_on_consumer_break():
    """队列已满时客户端断开，helper 也必须立即关闭 source，不能卡在终止通知。"""
    server_app_module = importlib.import_module("ksadk.server.app")
    source_closed = asyncio.Event()
    third_chunk_requested = asyncio.Event()

    async def tracked_gen():
        try:
            yield {"i": 0}
            yield {"i": 1}
            third_chunk_requested.set()
            yield {"i": 2}
        finally:
            source_closed.set()

    agen = server_app_module._iter_with_idle_heartbeat(tracked_gen())
    kind, chunk = await agen.__anext__()
    assert (kind, chunk) == ("chunk", {"i": 0})
    await asyncio.wait_for(third_chunk_requested.wait(), timeout=1.0)
    await asyncio.wait_for(agen.aclose(), timeout=1.0)
    await asyncio.wait_for(source_closed.wait(), timeout=1.0)


async def test_detached_stream_iter_for_client_emits_heartbeat_when_idle(monkeypatch):
    """detached 订阅边界：上游空闲时客户端收到 SSE comment 心跳，
    业务帧完整到达，且心跳不进入 _backlog（断线重连不回放心跳帧）。
    """
    server_app_module = importlib.import_module("ksadk.server.app")
    streaming_module = importlib.import_module("ksadk.server.routes.streaming")
    monkeypatch.setattr(streaming_module, "SSE_HEARTBEAT_INTERVAL_SECONDS", 0.05)

    async def slow_source():
        yield "data: one\n\n"
        await asyncio.sleep(0.2)  # > 0.05 idle timeout
        yield "data: two\n\n"

    detached = server_app_module._DetachedSSEStream(slow_source())
    frames: list[str] = []
    async for frame in detached.iter_for_client():
        frames.append(frame)

    assert ": ping\n\n" in frames
    assert "data: one\n\n" in frames
    assert "data: two\n\n" in frames
    assert ": ping\n\n" not in detached._backlog, "心跳不得进入 backlog"


@pytest.mark.asyncio
async def test_responses_stream_emits_heartbeat_when_runner_idle(monkeypatch):
    """端点级：/v1/responses(stream=true) 在 runner 单帧间隔超过心跳阈值时，
    客户端仍能持续收到心跳，且业务帧与终态完整（回归线上 30s 无响应场景）。
    """
    server_app_module = importlib.import_module("ksadk.server.app")
    service = InMemorySessionService()

    class _IdleThenStreamRunner(_DummyRunner):
        async def stream(self, input_data: dict):
            self.calls.append(input_data)
            yield {"type": "text", "delta": "hel"}
            await asyncio.sleep(0.2)  # 模拟 LLM 长思考，单帧间隔 > 心跳阈值
            yield {"type": "text", "delta": "lo"}
            yield {"type": "final", "output": "hello"}

    runner = _IdleThenStreamRunner()
    streaming_module = importlib.import_module("ksadk.server.routes.streaming")
    monkeypatch.setattr(server_app_module, "resolve_session_service", lambda: service)
    monkeypatch.setattr(streaming_module, "SSE_HEARTBEAT_INTERVAL_SECONDS", 0.05)
    server_app_module.set_runner(runner)

    transport = httpx.ASGITransport(app=server_app_module.app)
    body = ""
    async with httpx.AsyncClient(transport=transport, base_url="http://ksadk.local") as client:
        async with client.stream(
            "POST",
            "/v1/responses",
            json={"input": "hello", "stream": True},
        ) as response:
            assert response.status_code == 200
            async for line in response.aiter_lines():
                body += line + "\n"

    assert ": ping" in body, f"空闲期应有心跳，实际响应:\n{body[:500]}"
    assert "hel" in body and "lo" in body, f"业务帧必须完整，实际响应:\n{body[:500]}"


@pytest.mark.asyncio
async def test_list_session_events_without_session_id_returns_all_sessions(monkeypatch):
    server_app_module = importlib.import_module("ksadk.server.app")
    service = InMemorySessionService()
    monkeypatch.setattr(server_app_module, "resolve_session_service", lambda: service)
    server_app_module.set_runner(_DummyRunner())

    from ksadk.sessions.base import SessionEvent

    for session_id, text in (("sess-a", "hello-a"), ("sess-b", "hello-b")):
        await service.create_session(agent_id="demo-agent", user_id="user", session_id=session_id)
        await service.append_event(
            session_id,
            SessionEvent(
                session_id=session_id,
                author="user",
                event_type="user_message",
                content={"text": text},
            ),
        )

    transport = httpx.ASGITransport(app=server_app_module.app)
    async with httpx.AsyncClient(transport=transport, base_url="http://ksadk.local") as client:
        response = await client.post(
            "/agentengine/api/v1/ListSessionEvents",
            json={"AgentId": "demo-agent"},
        )

    assert response.status_code == 200
    data = response.json()["Data"]
    assert data["ScopedAllSessions"] is True
    assert data["Total"] == 2
    session_ids = {event["SessionId"] for event in data["Events"]}
    assert session_ids == {"sess-a", "sess-b"}


@pytest.mark.asyncio
async def test_list_session_events_without_session_id_filters_total_by_user(monkeypatch):
    server_app_module = importlib.import_module("ksadk.server.app")
    service = InMemorySessionService()
    monkeypatch.setattr(server_app_module, "resolve_session_service", lambda: service)
    server_app_module.set_runner(_DummyRunner())

    from ksadk.sessions.base import SessionEvent

    for session_id, user_id in (("sess-user-a", "user-a"), ("sess-user-b", "user-b")):
        await service.create_session(
            agent_id="demo-agent",
            user_id=user_id,
            session_id=session_id,
        )
        await service.append_event(
            session_id,
            SessionEvent(
                session_id=session_id,
                author="user",
                event_type="user_message",
                content={"text": user_id},
            ),
        )

    transport = httpx.ASGITransport(app=server_app_module.app)
    async with httpx.AsyncClient(transport=transport, base_url="http://ksadk.local") as client:
        response = await client.post(
            "/agentengine/api/v1/ListSessionEvents",
            json={"AgentId": "demo-agent", "UserId": "user-a"},
        )

    assert response.status_code == 200
    data = response.json()["Data"]
    assert data["Total"] == 1
    assert [event["SessionId"] for event in data["Events"]] == ["sess-user-a"]


@pytest.mark.asyncio
async def test_list_session_events_rejects_mismatched_session_user(monkeypatch):
    server_app_module = importlib.import_module("ksadk.server.app")
    service = InMemorySessionService()
    await service.create_session(
        agent_id="demo-agent",
        user_id="user-b",
        session_id="sess-owned-by-b",
    )
    monkeypatch.setattr(server_app_module, "resolve_session_service", lambda: service)
    server_app_module.set_runner(_DummyRunner())

    transport = httpx.ASGITransport(app=server_app_module.app)
    async with httpx.AsyncClient(transport=transport, base_url="http://ksadk.local") as client:
        response = await client.post(
            "/agentengine/api/v1/ListSessionEvents",
            json={
                "AgentId": "demo-agent",
                "SessionId": "sess-owned-by-b",
                "UserId": "user-a",
            },
        )

    assert response.status_code == 404


@pytest.mark.asyncio
async def test_list_session_checkpoints_without_session_id_returns_all_sessions(monkeypatch):
    server_app_module = importlib.import_module("ksadk.server.app")
    conversation_runtime = importlib.import_module("ksadk.conversations.runtime")
    service = InMemorySessionService()
    monkeypatch.setattr(server_app_module, "resolve_session_service", lambda: service)
    server_app_module.set_runner(_DummyRunner())

    for session_id, checkpoint_id in (("sess-a", "ckpt-a"), ("sess-b", "ckpt-b")):
        await service.create_session(agent_id="demo-agent", user_id="user", session_id=session_id)
        await conversation_runtime.append_run_checkpoint_event(
            session_id=session_id,
            author="demo-agent",
            run_id=f"run_{session_id}",
            checkpoint_id=checkpoint_id,
            framework="langgraph",
            framework_ref={
                "langgraph": {"thread_id": f"t:{session_id}", "checkpoint_id": checkpoint_id}
            },
            invocation_id=f"inv-{session_id}",
            session_service_provider=lambda: service,
        )

    transport = httpx.ASGITransport(app=server_app_module.app)
    async with httpx.AsyncClient(transport=transport, base_url="http://ksadk.local") as client:
        response = await client.post(
            "/agentengine/api/v1/ListSessionCheckpoints",
            json={"AgentId": "demo-agent"},
        )

    assert response.status_code == 200
    data = response.json()["Data"]
    assert data["Total"] == 2
    assert {cp["SessionId"] for cp in data["Checkpoints"]} == {"sess-a", "sess-b"}
    assert {cp["CheckpointId"] for cp in data["Checkpoints"]} == {"ckpt-a", "ckpt-b"}


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("path", ["/v1/responses", "/agentengine/api/v1/RunAgent"])
async def test_langgraph_timing_reaches_http_response(stream, path, monkeypatch):
    from contextlib import asynccontextmanager
    from typing import TypedDict

    from langchain_core.messages import AIMessage
    from langgraph.graph import END, START, StateGraph

    from ksadk.runners.langgraph_runner import LangGraphRunner
    from ksadk.runtime import runner_adapter

    recorded_spans = []

    @asynccontextmanager
    async def span_scope(name):
        attributes = {}
        recorded_spans.append(attributes)
        yield SimpleNamespace(set_attribute=lambda key, value: attributes.__setitem__(key, value))

    monkeypatch.setattr(runner_adapter, "_conversation_span_scope", span_scope)

    class State(TypedDict):
        messages: list
        answer: str
        timing: dict
        skill_eval_result: dict

    graph = StateGraph(State)
    graph.add_node(
        "answer",
        lambda state: {
            "answer": "TIMING_OK",
            "skill_eval_result": {"schema_version": "base_agent.skill_eval_result.v2", "run": {"trace_id": "a" * 32, "mode": "no_skill"}, "skill": {}},
            "messages": [
                AIMessage(
                    content="TIMING_OK",
                    usage_metadata={"input_tokens": 5, "output_tokens": 3, "total_tokens": 8},
                )
            ],
            "timing": {
                "agent_duration_ms": 999999,
                "answer_duration_ms": 2.5,
                "selection_duration_ms": None,
                "phase_status": {"selection": "skipped"},
            },
        },
    )
    graph.add_edge(START, "answer")
    graph.add_edge("answer", END)
    runner = LangGraphRunner(
        SimpleNamespace(
            entry_point="agent.py", agent_variable="agent", type=SimpleNamespace(value="langgraph")
        ),
        ".",
    )
    runner._agent = graph.compile()
    server = importlib.import_module("ksadk.server.app")
    server.set_runner(runner, loaded=True)
    request = (
        {"input": "hello", "stream": stream}
        if path == "/v1/responses"
        else {
            "AgentId": "agent-1",
            "ApiFormat": "responses",
            "ResponsesInput": "hello",
            "Stream": stream,
        }
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=server.app), base_url="http://ksadk.local"
    ) as client:
        response = await client.post(path, json=request)
    assert response.status_code == 200, response.text
    if stream:
        payload = next(
            data for name, data in _sse_events(response.text) if name == "response.completed"
        )
    else:
        payload = response.json()
        payload = payload.get("Data", payload)
    measured = payload["timing"]
    assert 0 <= measured["agent_duration_ms"] < 999999
    assert measured["answer_duration_ms"] == 2.5
    assert measured["selection_duration_ms"] is None
    assert measured["phase_status"]["selection"] == "skipped"
    assert payload["usage"]["total_tokens"] == 8
    assert payload["output_text"] == "TIMING_OK"
    assert "timing" not in json.dumps(payload["output"])

    assert payload["skill_eval_result"]["run"]["mode"] == "no_skill"
    assert payload["trace_id"] == "a" * 32
    assert "skill_eval_result" not in json.dumps(payload["output"])
    if stream:
        deltas = [data for name, data in _sse_events(response.text) if name == "response.output_text.delta"]
        assert "skill_eval_result" not in json.dumps(deltas)

    evidence_spans = [attrs for attrs in recorded_spans if "metadata" in attrs]
    assert evidence_spans
    for attrs in evidence_spans:
        assert json.loads(attrs["metadata"])["skill_eval_result"] == payload["skill_eval_result"]
        assert attrs["langfuse.trace.output"] == "TIMING_OK"


@pytest.mark.asyncio
async def test_list_session_events_filters_types_and_checkpoint_ids_before_pagination(monkeypatch):
    server_app_module = importlib.import_module("ksadk.server.app")
    service = InMemorySessionService()
    await service.create_session("demo-agent", "user-1", "events-filtered")
    for event_id, event_type, checkpoint_id, timestamp in (
        ("match-old", "user_message", "cp-a", 1),
        ("wrong-type", "assistant_message", "cp-a", 2),
        ("wrong-checkpoint", "user_message", "cp-b", 3),
        ("match-new", "user_message", "cp-a", 4),
    ):
        await service.append_event(
            "events-filtered",
            SessionEvent(
                id=event_id,
                event_type=event_type,
                timestamp=timestamp,
                metadata={"checkpoint_id": checkpoint_id},
            ),
        )
    monkeypatch.setattr(server_app_module, "resolve_session_service", lambda: service)

    transport = httpx.ASGITransport(app=server_app_module.app)
    async with httpx.AsyncClient(transport=transport, base_url="http://ksadk.local") as client:
        response = await client.post(
            "/agentengine/api/v1/ListSessionEvents",
            json={
                "SessionId": "events-filtered",
                "EventTypes": [" user_message ", "user_message"],
                "CheckpointIds": [" cp-a ", "cp-a"],
                "Limit": 1,
            },
        )

    assert response.status_code == 200
    data = response.json()["Data"]
    assert data["EventTypes"] == ["user_message"]
    assert data["CheckpointIds"] == ["cp-a"]
    assert data["Total"] == 2
    assert [event["EventId"] for event in data["Events"]] == ["match-new"]


@pytest.mark.asyncio
async def test_list_session_checkpoints_applies_multi_id_filters_before_pagination(monkeypatch):
    server_app_module = importlib.import_module("ksadk.server.app")
    conversation_runtime = importlib.import_module("ksadk.conversations.runtime")
    service = InMemorySessionService()
    monkeypatch.setattr(server_app_module, "resolve_session_service", lambda: service)
    for session_id in ("filtered-a", "filtered-b"):
        await service.create_session("demo-agent", "user-1", session_id)
        for checkpoint_id, framework in (("keep", "langgraph"), ("drop", "adk")):
            await conversation_runtime.append_run_checkpoint_event(
                session_id=session_id,
                author="demo-agent",
                run_id="run-filtered",
                checkpoint_id=f"{checkpoint_id}-{session_id}",
                framework=framework,
                framework_ref={},
                session_service_provider=lambda: service,
            )

    transport = httpx.ASGITransport(app=server_app_module.app)
    async with httpx.AsyncClient(transport=transport, base_url="http://ksadk.local") as client:
        response = await client.post(
            "/agentengine/api/v1/ListSessionCheckpoints",
            json={
                "AgentId": "demo-agent",
                "UserId": "user-1",
                "SessionId": ["filtered-a", "filtered-b"],
                "CheckpointId": ["keep-filtered-a", "keep-filtered-b"],
                "RunId": "run-filtered",
                "Framework": "langgraph",
                "Limit": 1,
            },
        )

    assert response.status_code == 200
    data = response.json()["Data"]
    assert data["Total"] == 2
    assert len(data["Checkpoints"]) == 1
    assert data["SessionId"] == ["filtered-a", "filtered-b"]
    assert data["CheckpointId"] == ["keep-filtered-a", "keep-filtered-b"]
