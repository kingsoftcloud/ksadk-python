"""The same unmodified LangGraph hook must work for RunAgent and AG-UI."""

import asyncio
import json
from types import SimpleNamespace

import pytest
from ag_ui.core import RunAgentInput

from ksadk.agui import hosted
from ksadk.agui.agent import KsadkAGUIAgent
from ksadk.events.store import RuntimeEventStore
from ksadk.kernel.conversation_input import conversation_input
from ksadk.runners.langgraph_runner import LangGraphRunner
from ksadk.runtime.adapter import RuntimeLaunchContext, RuntimeRegistry, StartRequest
from ksadk.runtime.executor import RuntimeExecutor
from ksadk.runtime.runner_adapter import RunnerRuntimeAdapter
from ksadk.sessions import InMemorySessionService
from tests.agui.test_kernel_native_input import stack
from tests.agui.test_runtime_preprocessing import _CapturingRunner

TEXT = {"type": "text", "text": "核对金额"}
PNG = "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII="
IMAGE = {"type": "image", "source": {"type": "data", "mimeType": "image/png", "value": PNG}}
DOC = {
    "type": "document",
    "source": {"type": "data", "mimeType": "text/plain", "value": "dG90YWwgNDI="},
    "metadata": {"filename": "明细.txt"},
}
BLOCKS = [
    {"type": "input_text", "text": TEXT["text"]},
    {"type": "input_image", "image_url": f"data:image/png;base64,{PNG}"},
    {"type": "input_file", "filename": "明细.txt", "file_data": "dG90YWwgNDI="},
]
META = {"context_window_tokens": 8192}
OPTIONS = {"temperature": 0.3}


def request(content, run_id="first"):
    return RunAgentInput.model_validate(
        {
            "threadId": "thread-1",
            "runId": run_id,
            "messages": [
                {"id": "old", "role": "user", "content": [IMAGE]},
                {"id": "answer", "role": "assistant", "content": "ok"},
                {"id": run_id, "role": "user", "content": content},
            ],
            "tools": [],
            "context": [],
            "forwardedProps": {
                "userId": "user-1",
                "modelMetadata": META,
                "modelOptions": OPTIONS,
            },
        }
    )


def hook(payload, session_context):
    # Existing agents call strip before looking at attachments, even for files alone.
    return {
        "text": payload["input"].strip(),
        **{
            key: payload[key]
            for key in (
                "input_content",
                "input_messages",
                "input_parts",
                "current_attachments",
                "current_attachment_results",
                "has_current_files",
                "model_metadata",
                "model_options",
            )
        },
    }


@pytest.fixture
def service(monkeypatch):
    sessions = InMemorySessionService()
    monkeypatch.setattr(
        "ksadk.conversations.runtime_preparation.resolve_session_service", lambda: sessions
    )
    monkeypatch.setattr("ksadk.conversations.attachments.perform_ocr", lambda *_: {})
    return sessions


def direct_agent(runner, service=None):
    registry = RuntimeRegistry()
    adapter = RunnerRuntimeAdapter(runner, runtime_type="langgraph")
    registry.register("langgraph", lambda _: adapter)
    return KsadkAGUIAgent(
        name="agent",
        executor=RuntimeExecutor(registry),
        launch_context=RuntimeLaunchContext(runtime_type="langgraph", project_dir="."),
        event_store_factory=(lambda: RuntimeEventStore(service)) if service else None,
        session_service_factory=(lambda: service) if service else None,
    )


async def test_direct_hook_and_history(service, tmp_path):
    runner = _CapturingRunner()
    agent = direct_agent(runner, service)
    events = [e async for e in agent.run(request([TEXT, IMAGE, DOC]))]
    assert events[-1].type == "RUN_FINISHED"
    graph = LangGraphRunner(SimpleNamespace(), str(tmp_path))
    graph._module = SimpleNamespace(ksadk_prepare_state=hook)
    state = graph._prepare_state_with_hook(runner.inputs[0], "thread-1", [])
    assert state["text"].startswith(TEXT["text"]) and "total 42" in state["text"]
    assert state["input_content"] == BLOCKS
    assert state["model_options"] == OPTIONS
    assert len(state["current_attachments"]) == 2
    assert PNG not in events[0].model_dump_json()
    saved = await service.get_events("thread-1")
    assert len([e for e in saved if e.event_type == "user_message"]) == 1
    assert not any(e.metadata.get("source") == "ag-ui" for e in saved)
    session = await service.get_session("thread-1")
    assert TEXT["text"] in session.first_prompt
    assert PNG not in session.title and "DataSource" not in session.title
    events = [e async for e in agent.run(request("继续", "next"))]
    assert events[-1].type == "RUN_FINISHED"
    assert runner.inputs[-1]["input"] == "继续"
    follow = graph._prepare_state_with_hook(runner.inputs[-1], "thread-1", [])
    assert follow["input_parts"] == [{"text": "继续"}]
    assert follow["input_content"] == [{"type": "input_text", "text": "继续"}]
    assert not follow["has_current_files"]
    assert follow["current_attachments"] == follow["current_attachment_results"] == []
    assert (
        len([e for e in await service.get_events("thread-1") if e.event_type == "user_message"])
        == 2
    )
    assert PNG not in events[0].model_dump_json()


async def prepared(content, thread, options, service, graph, *, kind="agui"):
    command = SimpleNamespace(
        source=SimpleNamespace(kind=kind),
        payload={"content": content, "runtime_options": options},
    )
    conversation = conversation_input(command, invocation_identity=None, invocation_id="first")
    assert conversation is not None
    assert len(conversation["messages"]) == 1
    assert conversation["messages"][0]["role"] == "user"
    runner = _CapturingRunner()
    adapter = RunnerRuntimeAdapter(runner, runtime_type="langgraph")
    handle = await adapter.start(
        StartRequest(
            input=content,
            user_id="user-1",
            agent_id="agent",
            session_id=thread,
            metadata={"conversation_request": conversation, "invocation_id": "first"},
        )
    )
    events = [e async for e in adapter.stream(handle)]
    assert events[-1].event_type == "run.completed"
    assert len(await service.get_events(thread)) == 1
    return graph._prepare_state_with_hook(runner.inputs[0], thread, [])


@pytest.mark.parametrize(
    "order",
    ["image", "doc", "text image", "text doc", "text image doc", "doc image text image doc"],
)
async def test_hosted_agui_matches_runagent_hook(order, service, tmp_path, monkeypatch):
    agent = direct_agent(_CapturingRunner())
    agent._session = SimpleNamespace(agent_id="agent")
    agent._identity = SimpleNamespace(is_empty=False)
    monkeypatch.setattr(hosted, "hosted_runtime", lambda: SimpleNamespace())
    parts = {"text": TEXT, "image": IMAGE, "doc": DOC}
    reference = dict(zip(parts, BLOCKS, strict=True))
    wire = request([parts[name] for name in order.split()])
    digest = hosted.request_digest(wire)
    result = await hosted.prepare(agent, wire, tenant_id="account")
    assert result["request_digest"] == digest == hosted.request_digest(wire)
    [action] = result["actions"]
    [message] = action["body"]["Messages"]
    assert message["role"] == "user"
    blocks = [reference[name] for name in order.split()]
    graph = LangGraphRunner(SimpleNamespace(), str(tmp_path))
    graph._module = SimpleNamespace(ksadk_prepare_state=hook)
    options = {"conversation": {"model_metadata": META, "model_options": OPTIONS}}
    # Ordinary RunAgent can arrive already wrapped. Hosted AG-UI sends bare blocks.
    ordinary = await prepared(
        [{"role": "user", "content": blocks}], "wrapped", options, service, graph
    )
    responses = await prepared(blocks, "responses", options, service, graph, kind="responses")
    native = await prepared(message["content"], "native", options, service, graph)
    assert native == ordinary == responses
    assert native["input_content"] == blocks
    assert len(native["current_attachments"]) == sum(name != "text" for name in order.split())
    assert native["has_current_files"] and PNG not in native["text"]
    assert "DataSource" not in native["text"]


async def test_http_attachment_runs_and_resumes_once(tmp_path, monkeypatch):
    before, answers, captured = [], [], []

    def prepare(payload, session_context):
        captured.append(hook(payload, session_context))
        return {"messages": [("user", captured[-1]["text"])]}

    async with stack(tmp_path, monkeypatch, before, answers) as s:
        service = s.runtime.config.session_service
        monkeypatch.setattr(
            "ksadk.conversations.runtime_preparation.resolve_session_service", lambda: service
        )
        monkeypatch.setattr("ksadk.conversations.attachments.perform_ocr", lambda *_: {})
        # The fixture reuses one adapter. Mirror the app's lifetime for its SQLite saver.
        s.adapter.adopt_app_lifetime()
        s.adapter._runner._module = SimpleNamespace(ksadk_prepare_state=prepare)

        async def post(wire):
            async with asyncio.timeout(10):
                response = await s.client.post("/agentengine/agui", json=wire)
            assert response.status_code == 200
            assert PNG not in response.text
            return [
                json.loads(line[5:])
                for line in response.text.splitlines()
                if line.startswith("data:")
            ]

        wire = request([TEXT, IMAGE, DOC]).model_dump(mode="json", by_alias=True, exclude_none=True)
        first = await post(wire)
        assert first[-1]["type"] == "RUN_FINISHED", first[-1]
        interrupt = first[-1]["outcome"]["interrupts"][0]
        assert captured[0]["input_content"] == BLOCKS
        assert captured[0]["text"].startswith(TEXT["text"])
        resumed = await post(
            {
                **wire,
                "runId": "resume",
                "resume": [{"interruptId": interrupt["id"], "status": "resolved", "payload": 0}],
            }
        )
        assert resumed[-1]["outcome"]["type"] == "success"
        assert answers == [0] and before == [1]
        assert len(captured) == 1

        async def echoes():
            return [
                e for e in await service.get_events("thread-1") if e.event_type == "user_message"
            ]

        assert len(await echoes()) == 1
        follow = await post(request("继续", "follow").model_dump(mode="json", by_alias=True))
        assert follow[-1]["outcome"]["type"] == "interrupt"
        assert len(captured) == 2
        assert captured[-1]["text"] == "继续"
        assert not captured[-1]["has_current_files"]
        assert not captured[-1]["current_attachments"]
        assert len(await echoes()) == 2


@pytest.mark.parametrize(
    "part",
    [
        {**DOC, "source": {"type": "url", "value": "https://example.invalid/private"}},
        {**DOC, "source": {"type": "file", "value": "unverified-id"}},
        {**DOC, "source": {**DOC["source"], "value": "invalid-data"}},
        {**DOC, "source": {**DOC["source"], "value": ""}},
        {**DOC, "metadata": {"filename": "../private"}},
        {**IMAGE, "source": DOC["source"]},
        {**IMAGE, "type": "audio"},
    ],
)
async def test_invalid_attachment_rejects_whole_turn_without_echo(part, service):
    runner = _CapturingRunner()
    agent = direct_agent(runner)
    events = [e async for e in agent.run(request([TEXT, IMAGE, part]))]
    assert events[-1].code == "INVALID_ATTACHMENT"
    assert not runner.inputs and not await service.get_session("thread-1")
    assert PNG not in "".join(e.model_dump_json() for e in events)


async def test_hosted_rejects_unverified_file_before_admission(monkeypatch):
    agent = direct_agent(_CapturingRunner())
    agent._session = SimpleNamespace(agent_id="agent")
    agent._identity = SimpleNamespace(is_empty=False)
    monkeypatch.setattr(hosted, "hosted_runtime", lambda: SimpleNamespace())
    wire = request([TEXT, {**DOC, "source": {"type": "file", "value": "unverified-id"}}])
    with pytest.raises(ValueError, match="inline AG-UI") as error:
        await hosted.prepare(agent, wire, tenant_id="account")
    assert "unverified-id" not in str(error.value)


def test_inline_limit_applies_to_combined_decoded_bytes(monkeypatch):
    monkeypatch.setattr("ksadk.agui._input._MAX_PROCESS_BYTES", 8)
    assert KsadkAGUIAgent._latest_user_input(request([DOC]))[0]["type"] == "input_file"
    with pytest.raises(ValueError, match="size limit"):
        KsadkAGUIAgent._latest_user_input(request([DOC, DOC]))


def test_text_parts_keep_order_and_do_not_reuse_previous_files():
    assert (
        KsadkAGUIAgent._latest_user_input(request([TEXT, {"type": "text", "text": "!"}]))
        == "核对金额!"
    )
    assert KsadkAGUIAgent._input_text(BLOCKS) == TEXT["text"]


def test_kernel_bare_blocks_and_explicit_history():
    def convert(content, **options):
        cmd = SimpleNamespace(
            source=SimpleNamespace(kind="agui"),
            payload={"content": content, "runtime_options": options},
        )
        return conversation_input(cmd, invocation_identity=None, invocation_id="first")

    assert convert(BLOCKS)["messages"] == [{"role": "user", "content": BLOCKS}]
    history = [{"role": "assistant", "content": "ok"}, {"role": "user", "content": BLOCKS}]
    assert convert(history, conversation={})["messages"] == history
    aliases = [{"type": "text", "text": "check"}, {"type": "image_url", "image_url": "fixture"}]
    assert convert(aliases, conversation={})["messages"] == [{"role": "user", "content": aliases}]
    assert convert("hello") is None


async def test_upload_reference_requires_hosted_scoped_admission(monkeypatch):
    agent = direct_agent(_CapturingRunner())
    agent._session = SimpleNamespace(agent_id="agent")
    agent._identity = SimpleNamespace(is_empty=False)
    monkeypatch.setattr(hosted, "hosted_runtime", lambda: SimpleNamespace())
    uri = "ae-upload://" + "a" * 32 + ".txt"
    wire = request([TEXT, {**DOC, "source": {"type": "file", "value": uri}}])
    with pytest.raises(ValueError, match="inline AG-UI"):
        agent._latest_user_input(wire)
    [action] = (await hosted.prepare(agent, wire, tenant_id="account"))["actions"]
    assert action["body"]["Messages"][0]["content"][1] == {"type": "input_file", "file_url": uri}
    assert action["body"]["Extensions"]["ksadk.agui"]["options"]["scoped_uploads"] is True


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "meta,send_file,send_image",
    [
        (None, True, False),  # Self-managed ADK model, legacy file handling.
        ({"id": "custom"}, True, False),
        ({"capabilities": {"multimodal_input_file": False}}, False, False),
        ({"capabilities": {"multimodal_input_file": True}}, True, False),
        ({"architecture": {"input_modalities": ["text", "image"]}}, False, True),
        ({"architecture": {"input_modalities": ["text", "file"]}}, True, False),
        ({"architecture": {"input_modalities": ["image", "file"]},
          "capabilities": {"multimodal_input_file": False}}, False, True),
        ({"architecture": {"input_modalities": ["text"]},
          "capabilities": {"multimodal_input_file": True}}, True, False),
    ],
)
async def test_adk_file_and_image_declarations_are_independent(tmp_path, meta, send_file, send_image):
    from ksadk.conversations.runtime import build_run_input
    from ksadk.runners.adk_runner import ADKRunner

    runner = ADKRunner(
        SimpleNamespace(entry_point="agent.py", agent_variable="root_agent", name="test"),
        str(tmp_path),
    )
    store = InMemorySessionService()
    turn = await build_run_input(
        agent_id="test", user_id="user", session_id=None, runtime_type="adk", runner=runner,
        session_service_provider=lambda: store, model_metadata=meta,
        messages=[{"role": "user", "content": [
            {"type": "input_text", "text": "read"},
            {"type": "input_file", "filename": "notes.txt", "file_data": "c2FtcGxlLXRleHQ="},
            {"type": "input_image", "image_url": "data:image/png;base64," + PNG},
        ]}],
    )
    message = runner._build_adk_content(turn.user_input, turn.attachments, model_metadata=turn.model_metadata)
    kinds = [part.inline_data.mime_type for part in message.parts if part.inline_data]
    assert ("text/plain" in kinds) == send_file
    assert ("image/png" in kinds) == send_image
    text = "".join(part.text or "" for part in message.parts)
    assert text.count("sample-text") == 1
    assert ("未向模型发送原文件" in text) == (not send_file)
    assert len(turn.current_attachments) == len(turn.attachments) == 2


def test_adk_disabled_file_without_excerpt_does_not_reopen_reference(monkeypatch, tmp_path):
    from ksadk.runners.adk_runner import ADKRunner

    def unexpected_read(*args, **kwargs):
        pytest.fail("ADK must not reopen an unsupported document")

    monkeypatch.setattr("ksadk.runners.adk_runner.read_attachment_uri_bytes", unexpected_read)
    runner = ADKRunner(
        SimpleNamespace(entry_point="agent.py", agent_variable="root_agent", name="test"),
        str(tmp_path),
    )
    ref = {"mime_type": "application/octet-stream", "display_name": "opaque.bin",
           "transport": "reference", "file_uri": "fixture://unread"}
    attachments = [ref.copy()]
    message = runner._build_adk_content(
        "", attachments, model_metadata={"capabilities": {"multimodal_input_file": False}},
    )
    [part] = message.parts
    assert part.inline_data is None and "未向模型发送原文件" in part.text
    assert "缺少内容" in part.text and ref["file_uri"] not in part.text
    assert attachments == [ref]


@pytest.mark.asyncio
async def test_adk_cached_catalog_distinguishes_missing_file_policy_from_false(monkeypatch):
    from ksadk.conversations import runtime_metadata as metadata

    monkeypatch.setattr(metadata, "_MODEL_CATALOG_CACHE", {})
    monkeypatch.setenv("OPENAI_BASE_URL", "https://example.invalid")
    monkeypatch.setenv("OPENAI_API_KEY", "")
    calls = []

    async def get(self, url, **kwargs):
        calls.append(url)
        return SimpleNamespace(
            raise_for_status=lambda: None,
            json=lambda: {"data": ["legacy", {"name": "limited", "capabilities": {
                "multimodal_input_file": False,
            }}]},
        )

    monkeypatch.setattr(metadata.httpx.AsyncClient, "get", get)
    resolve = metadata._resolve_runtime_model_metadata
    standard = await resolve("legacy")
    legacy = await resolve("legacy", preserve_unknown_file_input=True)
    limited = await resolve("limited", preserve_unknown_file_input=True)
    assert standard["capabilities"]["multimodal_input_file"] is False
    assert "multimodal_input_file" not in legacy["capabilities"]
    assert limited["capabilities"]["multimodal_input_file"] is False
    assert len(calls) == 1


@pytest.mark.parametrize("mime", ["audio/wav", "video/mp4"])
def test_adk_file_policy_does_not_change_media_handling(tmp_path, mime):
    from ksadk.runners.adk_runner import ADKRunner

    runner = ADKRunner(
        SimpleNamespace(entry_point="agent.py", agent_variable="root_agent", name="test"),
        str(tmp_path),
    )
    message = runner._build_adk_content(
        "", [{"mime_type": mime, "transport": "inline", "data": "dGVzdA=="}],
        model_metadata={"capabilities": {"multimodal_input_file": False}},
    )
    [part] = message.parts
    assert part.inline_data.mime_type == mime


@pytest.mark.asyncio
async def test_adk_model_catalog_roundtrip_preserves_unspecified_files(monkeypatch):
    from ksadk.conversations.runtime_metadata import _resolve_runtime_model_metadata
    from ksadk.server.routes import common, workspace

    monkeypatch.setattr(common, "get_state", lambda: SimpleNamespace(
        launch_context=SimpleNamespace(runtime_type="adk"),
    ))
    monkeypatch.setenv("OPENAI_MODEL_NAME", "legacy")
    monkeypatch.delenv("OPENAI_BASE_URL", raising=False)
    monkeypatch.delenv("OPENAI_API_BASE", raising=False)
    bootstrap = common._build_bootstrap_model_payload()
    [fallback] = (await workspace._build_models_payload())["data"]
    [catalog, limited] = workspace._normalize_model_catalog_items([
        "legacy", {"id": "limited", "capabilities": {"multimodal_input_file": False}},
    ])
    for source in (bootstrap, fallback, catalog, limited):
        resolved = await _resolve_runtime_model_metadata(
            source["id"], model_metadata=source, preserve_unknown_file_input=True,
        )
        assert resolved["capabilities"].get("multimodal_input_file") is (
            False if source is limited else None
        )
