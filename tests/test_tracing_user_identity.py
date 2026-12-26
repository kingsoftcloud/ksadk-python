"""Check the identity on exported spans at the actual runtime boundaries."""

import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from opentelemetry import trace
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

from ksadk.runtime import RuntimeExecutor, RuntimeLaunchContext, RuntimeRegistry, StartRequest
from ksadk.runtime.runner_adapter import RunnerRuntimeAdapter
from ksadk.runtime_context import (
    TRUSTED_IDENTITY_METADATA_KEY,
    PlatformIdentityContext,
    get_current_invocation_context,
    get_current_tool_execution_context_or_default,
    platform_invocation_scope,
    session_invocation_context,
    tool_execution_scope,
)
from ksadk.sessions import InMemorySessionService, bind_session_service
from ksadk.sessions.invocation_identity import identity_native_user_id
from ksadk.tracing import setup

IDENTITY = PlatformIdentityContext("fixture", "tenant", "user", "business-user")
OWNER = identity_native_user_id(IDENTITY)
USER_KEYS = ("ksadk.user_id", "user.id", "langfuse.user.id")
DEFAULT_NAMES = (
    "user", "local-user", "ksadk_user", "agent-kernel",
    "agui-user", "draft-user", "local", "unknown",
)


@pytest.fixture
def spans(monkeypatch):
    provider = TracerProvider()
    exporter = InMemorySpanExporter()
    monkeypatch.setattr(trace, "_TRACER_PROVIDER", provider)
    monkeypatch.setattr(setup, "_managed_span_processors", [])
    setup._register_span_processor(provider, SimpleSpanProcessor(exporter))
    try:
        yield exporter.get_finished_spans
    finally:
        provider.shutdown()


class Runner:
    detection_result = SimpleNamespace(name="fixture_agent", type=SimpleNamespace(value="ksadk"))

    async def invoke(self, input_data):
        assert "trace_user_id" not in input_data
        with trace.get_tracer(__name__).start_as_current_span("model"):
            return {"output": "fixture answer"}

    async def stream(self, input_data):
        yield {"type": "final", **await self.invoke(input_data)}


def assert_identity(spans, expected, session_id):
    selected = [s for s in spans if s.name in {"fixture_agent", "model"}]
    assert {s.name for s in selected} == {"fixture_agent", "model"}
    for span in selected:
        assert span.attributes["session.id"] == session_id
        for key in USER_KEYS:
            assert span.attributes.get(key) == expected, (span.name, key)


@pytest.mark.parametrize("trace_user_id", [None, "", "business-user"])
def test_trace_projection_round_trips_in_private_snapshot_only(trace_user_id):
    request = StartRequest(
        input="hello", user_id=OWNER, session_id="sess", trace_user_id=trace_user_id
    )
    snapshot = request.model_dump(mode="json")
    assert ("trace_user_id" in snapshot) == (trace_user_id is not None)
    restored = StartRequest.model_validate(snapshot)
    assert restored.trace_user_id == trace_user_id
    assert restored.user_id == OWNER
    assert restored.metadata == {}


@pytest.mark.parametrize("owner", [*DEFAULT_NAMES, "account"])
def test_only_unmarked_legacy_snapshots_use_the_legacy_owner_filter(owner):
    from ksadk.tracing.identity import runtime_user_id

    old = {
        "session_id": "sess", "input": "hello", "user_id": owner,
        "metadata": {"conversation_request": {"account_id": "account"}},
    }
    for marker, expected in [
        ({}, ""), ({"trace_user_id": ""}, ""), ({"trace_user_id": owner}, owner),
    ]:
        restored = StartRequest.from_kernel_snapshot({**old, **marker}, tenant_id="tenant")
        assert restored.user_id == owner
        assert runtime_user_id(restored, None) == expected


@pytest.mark.asyncio
@pytest.mark.parametrize("prepared", [False, True])
@pytest.mark.parametrize(
    "owner,expected",
    [
        (OWNER, "business-user"),
        ("legacy", "legacy"),
        *((value, value) for value in DEFAULT_NAMES),
        ("aeu_customer", "aeu_customer"),
        ("aei_customer", "aei_customer"),
        ("local_user", "local_user"),
        ("local_user_42", "local_user_42"),
    ],
)
async def test_runtime_start_with_and_without_conversation_preprocessing(
    spans, prepared, owner, expected
):
    session = InMemorySessionService()
    await session.create_session("fixture_agent", owner, "sess")
    adapter = RunnerRuntimeAdapter(Runner(), runtime_type="ksadk")
    metadata = {"invocation_id": "invocation"}
    if owner == OWNER:
        metadata[TRUSTED_IDENTITY_METADATA_KEY] = IDENTITY.to_payload()
    if prepared:
        metadata["conversation_request"] = {"messages": [{"role": "user", "content": "hello"}]}
    with bind_session_service(session):
        handle = await adapter.start(
            StartRequest(
                agent_id="fixture_agent",
                session_id="sess",
                user_id=owner,
                trace_user_id="stale" if owner == OWNER else None,
                input="hello",
                metadata=metadata,
            )
        )
        events = [event async for event in adapter.stream(handle)]
    assert events[-1].event_type == "run.completed"
    assert handle.native_ref["user_id"] == owner
    assert (await session.get_session_metadata("sess")).user_id == owner
    assert_identity(spans(), expected, "sess")
    root = next(s for s in spans() if s.name == "fixture_agent")
    if prepared:
        assert root.attributes["ksadk.invocation_id"] == "invocation"
        assert root.attributes["openinference.span.kind"] == "AGENT"
    else:
        assert not {
            "gen_ai.prompt", "openinference.span.kind", "ksadk.agent_id",
            "ksadk.invocation_id", "ksadk.runner", "langfuse.trace.name",
        }.intersection(root.attributes)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "options,expected",
    [({}, None), *(({"user_id": u}, u) for u in ("local_user", "alice", *DEFAULT_NAMES))],
)
async def test_tui_only_hides_its_implicit_session_owner(spans, tmp_path, options, expected):
    from ksadk.cli.runtime_bootstrap import LocalRuntimeComposition
    from ksadk.tui.runtime_runner import CanonicalRuntimeRunner

    service = InMemorySessionService()
    registry = RuntimeRegistry()
    registry.register("ksadk", lambda _: RunnerRuntimeAdapter(Runner(), runtime_type="ksadk"))
    composition = LocalRuntimeComposition(
        launch_context=RuntimeLaunchContext(
            runtime_type="ksadk", project_dir=tmp_path, detection=Runner.detection_result
        ),
        executor=RuntimeExecutor(registry),
    )
    runner = CanonicalRuntimeRunner(
        composition, agent_id="fixture_agent", session_service_provider=lambda: service, **options
    )
    session_id = runner.session_id
    try:
        with bind_session_service(service):
            chunks = [chunk async for chunk in runner.stream({"input": "hello"})]
            assert chunks[-1]["output"] == "fixture answer"
            assert_identity(spans(), expected, session_id)
            previous = len(spans())
            assert (await runner.invoke({"input": "again"}))["output"] == "fixture answer"
            assert_identity(spans()[previous:], expected, session_id)
    finally:
        await runner.aclose()
    owner = options.get("user_id", "local_user")
    assert runner.user_id == (await service.get_session_metadata(session_id)).user_id == owner


@pytest.mark.asyncio
async def test_trace_user_cannot_authorize_an_existing_session(spans):
    from fastapi import HTTPException

    service = InMemorySessionService()
    await service.create_session("fixture_agent", "owner", "sess")
    adapter = RunnerRuntimeAdapter(Runner(), runtime_type="ksadk")
    request = StartRequest(
        agent_id="fixture_agent",
        session_id="sess",
        user_id="different-user",
        trace_user_id="owner",
        input="hello",
        metadata={"conversation_request": {"messages": [{"role": "user", "content": "hi"}]}},
    )
    with bind_session_service(service), pytest.raises(HTTPException) as denied:
        await adapter.start(request)
    assert denied.value.status_code == 409
    assert (await service.get_session_metadata("sess")).user_id == "owner"
    assert not await service.get_events("sess")
    assert not spans()


@pytest.fixture
async def http_runtime():
    from ksadk.server.app import RuntimeAppConfig, configure_runtime_app, create_runtime_app

    service = InMemorySessionService()
    registry = RuntimeRegistry()
    registry.register("ksadk", lambda _: RunnerRuntimeAdapter(Runner(), runtime_type="ksadk"))
    executor = RuntimeExecutor(registry)
    app = create_runtime_app(
        RuntimeAppConfig(
            runtime_executor=executor,
            launch_context=RuntimeLaunchContext(
                runtime_type="ksadk",
                project_dir=Path("."),
                detection=Runner.detection_result,
                deployment_mode="external_managed",
            ),
            session_service_provider=lambda: service,
            auto_tracing=False,
            route_groups={"run", "openai_compat"},
        ),
        configure_runtime_app,
    )
    try:
        with bind_session_service(service):
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://test"
            ) as client:
                yield app, client, service
    finally:
        await executor.close_all()


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize(
    "verified,user_id",
    [
        *((False, u) for u in ("explicit", "local_user", *DEFAULT_NAMES, "aeu_test", "aei_test")),
        (True, "user"), (None, None), (None, ""), (None, "  "),
    ],
)
@pytest.mark.parametrize(
    "route,field",
    [
        ("/v1/responses", "safety_identifier"),
        ("/v1/responses", "user"),
        ("/v1/chat/completions", "user"),
        ("/agentengine/api/v1/RunAgent", "UserId"),
    ],
)
async def test_compatibility_routes_export_verified_or_explicit_user(
    spans, http_runtime, stream, verified, user_id, route, field
):
    from ksadk.server.invocation_identity import resolve_trusted_invocation_identity

    app, client, service = http_runtime
    if verified:
        app.dependency_overrides[resolve_trusted_invocation_identity] = lambda: IDENTITY
    payload = {
        "/v1/responses": dict(
            input="hello",
            session_id="sess",
            stream=stream,
        ),
        "/v1/chat/completions": dict(
            messages=[{"role": "user", "content": "hello"}],
            session_id="sess",
            stream=stream,
        ),
        "/agentengine/api/v1/RunAgent": dict(
            AgentId="fixture_agent",
            SessionId="sess",
            ResponsesInput="hello",
            Stream=stream,
        ),
    }[route]
    if user_id is not None:
        payload[field] = user_id
    if field == "safety_identifier" and verified is not None:
        payload["user"] = "other"
    if user_id == "explicit":
        payload["AccountId" if field == "UserId" else "account_id"] = user_id
    if verified is None:
        payload["Metadata" if route.endswith("RunAgent") else "metadata"] = {
            "user_id": "forged",
            "trace_user_id": "forged",
            TRUSTED_IDENTITY_METADATA_KEY: "forged",
        }
    response = await client.post(route, json=payload)
    assert response.status_code == 200 and "fixture answer" in response.text, (
        response.text
    )
    if verified:
        # Matching user ids across tenants must never grant session access.
        foreign = PlatformIdentityContext("fixture", "other", "user", "business-user")
        app.dependency_overrides[resolve_trusted_invocation_identity] = lambda: foreign
        runs = sum(span.name == "model" for span in spans())
        denied = await client.post(route, json=payload)
        assert denied.status_code == 404
        assert sum(span.name == "model" for span in spans()) == runs
    storage, expected = {
        True: (OWNER, "business-user"),
        False: (user_id, user_id),
        None: ("user", None),
    }[verified]
    assert (await service.get_session_metadata("sess")).user_id == storage
    assert_identity(spans(), expected, "sess")


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize(
    "owner,requested,expected",
    [("user", "", None), (OWNER, "", None), ("alice", "", "alice"), ("user", "user", "user")],
)
async def test_run_sse_distinguishes_existing_owner_from_explicit_user(
    spans, http_runtime, stream, owner, requested, expected
):
    _, client, service = http_runtime
    await service.create_session("fixture_agent", owner, "sess")
    response = await client.post("/run_sse", json={
        "appName": "fixture_agent", "sessionId": "sess", "userId": requested,
        "streaming": stream, "newMessage": {"parts": [{"text": "hello"}]},
    })
    assert response.status_code == 200 and "fixture answer" in response.text
    assert (await service.get_session_metadata("sess")).user_id == owner
    assert_identity(spans(), expected, "sess")


@pytest.mark.asyncio
async def test_plugin_storage_scope_is_limited_to_the_studio_turn(spans):
    from ksadk.runtime.conversation_execution import invoke_runtime_conversation_once
    from ksadk.tracing.identity import storage_only_turn

    service = InMemorySessionService()
    registry = RuntimeRegistry()
    registry.register("ksadk", lambda _: RunnerRuntimeAdapter(Runner(), runtime_type="ksadk"))
    executor = RuntimeExecutor(registry)
    context = RuntimeLaunchContext(
        runtime_type="ksadk", project_dir=Path("."), detection=Runner.detection_result
    )

    async def run(invocation_id, expected):
        previous = len(spans())
        await invoke_runtime_conversation_once(
            executor=executor, launch_context=context, agent_id="fixture_agent",
            user_id="local-user", session_id="sess", invocation_id=invocation_id,
            messages=[{"role": "user", "content": "hello"}], model=None,
            session_service_provider=lambda: service,
        )
        assert_identity(spans()[previous:], expected, "sess")

    try:
        with bind_session_service(service):
            with storage_only_turn("sess", "studio", "local-user"):
                await run("studio", None)
                await run("nested", "local-user")
            await run("explicit", "local-user")
    finally:
        await executor.close_all()


@pytest.mark.asyncio
@pytest.mark.parametrize("key", ["userId", "user_id"])
@pytest.mark.parametrize("user", [None, *DEFAULT_NAMES])
async def test_agui_marks_only_its_own_fallback(spans, key, user):
    agui = pytest.importorskip("ag_ui.core")
    from ksadk.agui.agent import KsadkAGUIAgent

    registry = RuntimeRegistry()
    registry.register("ksadk", lambda _: RunnerRuntimeAdapter(Runner(), runtime_type="ksadk"))
    executor = RuntimeExecutor(registry)
    agent = KsadkAGUIAgent(
        name="fixture_agent",
        executor=executor,
        launch_context=RuntimeLaunchContext(
            runtime_type="ksadk", project_dir=Path("."), detection=Runner.detection_result
        ),
    )
    request = agui.RunAgentInput(
        threadId="sess", runId="agui", state={}, tools=[], context=[],
        messages=[agui.UserMessage(id="msg", content="hello")],
        forwardedProps={key: user} if user else {},
    )
    try:
        with bind_session_service(InMemorySessionService()):
            events = [event async for event in agent.run(request)]
        assert not any("ERROR" in str(event.type) for event in events)
        assert_identity(spans(), user, "sess")
    finally:
        await executor.close_all()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "source,expected",
    [("verified", "business-user"), ("tenant", None), ("account", None), ("explicit", "account")],
)
async def test_kernel_worker_distinguishes_subject_and_storage_owner(spans, source, expected):
    from ksadk.kernel.contracts import TRACE_USER_ID_KEY, ControlSource
    from ksadk.kernel.worker import AgentKernelWorker
    from tests.kernel.control_harness import AGENT, TENANT, command, kernel_stack

    stack = await kernel_stack()
    lease = await stack.lease()
    service = InMemorySessionService()
    owner = TENANT
    payload = {"content": "hello", "trace_user_id": "forged", "user_id": "forged"}
    if source == "verified":
        owner = OWNER
        payload["invocation_identity"] = IDENTITY.to_payload()
    elif source in {"account", "explicit"}:
        owner = "account"
        await service.create_session(AGENT, owner, "s1")
        payload["runtime_options"] = {"conversation": {"account_id": owner}}
        if source == "explicit":
            payload[TRACE_USER_ID_KEY] = owner
    cmd = command(idempotency_key="trace-worker", payload=payload).model_copy(
        update={"source": ControlSource(kind="system", ref="run")}
    )
    await stack.kernel.submit(cmd, permit=stack.permit("enqueue"))
    worker = AgentKernelWorker(
        stack.store,
        adapter_factory=lambda: stack.adapter,
        session_service=service,
        start_request_defaults={"agent_id": AGENT},
    )
    assert (await worker.run_once(AGENT, lease)).outcome == "completed"
    request = stack.adapter.start_requests[-1]
    assert request.user_id == owner
    assert request.trace_user_id == (expected or "")
    adapter = RunnerRuntimeAdapter(Runner(), runtime_type="ksadk")
    with bind_session_service(service):
        handle = await adapter.start(request)
        events = [event async for event in adapter.stream(handle)]
    assert events[-1].event_type == "run.completed"
    assert_identity(spans(), expected, handle.session_id)


@pytest.mark.asyncio
async def test_a2a_tenant_and_caller_metadata_are_not_users(spans, tmp_path):
    from ksadk.a2a.context_store import SQLiteA2AContextStore
    from ksadk.a2a.task_adapter import A2ARuntimeTaskAdapter
    from tests.a2a.test_context_adapter import _context

    context = _context("external")
    context.metadata = {
        "user_id": "fake",
        "user": "fake",
        "trace_user_id": "fake",
        TRUSTED_IDENTITY_METADATA_KEY: IDENTITY.to_payload(),
        "conversation_request": {
            "request_metadata": {TRUSTED_IDENTITY_METADATA_KEY: IDENTITY.to_payload()},
        },
    }
    runtime = RunnerRuntimeAdapter(Runner(), runtime_type="ksadk")
    adapter = A2ARuntimeTaskAdapter(
        runtime,
        runtime_type="ksadk",
        context_store=SQLiteA2AContextStore(tmp_path / "ctx.db"),
    )
    with bind_session_service(InMemorySessionService()):
        handle = await adapter.start_task(task_id="task", context=context, input_data="hello")
        assert [event async for event in runtime.stream(handle)][-1].event_type == "run.completed"
    assert_identity(spans(), None, handle.session_id)


@pytest.mark.asyncio
async def test_anonymous_nested_runtime_does_not_inherit_caller(spans):
    service = InMemorySessionService()
    adapter = RunnerRuntimeAdapter(Runner(), runtime_type="ksadk")
    outer = session_invocation_context({}, session_id="outer", user_id=OWNER, identity=IDENTITY)
    with bind_session_service(service), platform_invocation_scope(outer):
        handle = await adapter.start(
            StartRequest(session_id="inner", user_id="user", trace_user_id="", input="hello")
        )
        assert [event async for event in adapter.stream(handle)][-1].event_type == "run.completed"
        assert get_current_invocation_context() is outer
    assert_identity(spans(), None, "inner")


@pytest.mark.asyncio
async def test_interleaved_runs_release_identity_before_yielding(spans):
    adapter = RunnerRuntimeAdapter(Runner(), runtime_type="ksadk")

    async def start(user):
        identity = {**IDENTITY.to_payload(), "subject_id": user}
        request = StartRequest(
            session_id=f"s-{user}",
            input="hello",
            user_id=identity_native_user_id(identity),
            metadata={TRUSTED_IDENTITY_METADATA_KEY: identity},
        )
        return adapter.stream(await adapter.start(request))

    streams = [await start("one"), await start("two")]
    while streams:
        for stream in streams.copy():
            if await anext(stream, None) is None:
                streams.remove(stream)
            assert get_current_invocation_context() is None
            with trace.get_tracer(__name__).start_as_current_span("consumer"):
                pass
    for user in ("one", "two"):
        session_id = f"s-{user}"
        assert_identity(
            [s for s in spans() if s.attributes.get("session.id") == session_id], user, session_id
        )
    for span in spans():
        if span.name == "consumer":
            assert "user.id" not in span.attributes


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("user_id", [None, *DEFAULT_NAMES])
async def test_direct_conversation_exports_business_user(spans, stream, user_id):
    from ksadk.conversations.runtime import (
        invoke_conversation_once,
        stream_responses_conversation_turn,
    )

    class StreamingRunner(Runner):
        async def stream(self, input_data):
            yield {"type": "text", "delta": "fixture answer"}
            assert get_current_invocation_context().session_id == "sess"
            assert get_current_tool_execution_context_or_default().session_id == "sess"
            yield {"type": "final", **await self.invoke(input_data)}

    session = InMemorySessionService()
    verified = user_id is None
    kwargs = dict(
        runner=StreamingRunner(),
        agent_id="fixture_agent",
        user_id="explicit" if verified else user_id,
        session_id="sess",
        messages=[{"role": "user", "content": "hello"}],
        model=None,
        request_metadata={TRUSTED_IDENTITY_METADATA_KEY: IDENTITY.to_payload()} if verified else {},
        session_service_provider=lambda: session,
        prepare_runner=lambda *_: None,
    )
    outer = session_invocation_context({}, session_id="outer", user_id="outer-user")
    with (
        bind_session_service(session),
        platform_invocation_scope(outer),
        tool_execution_scope("outer") as outer_tool,
    ):
        if stream:
            events = []
            async for event in stream_responses_conversation_turn(**kwargs):
                assert get_current_invocation_context() is outer
                assert get_current_tool_execution_context_or_default() is outer_tool
                events.append(event)
            assert events
        else:
            await invoke_conversation_once(**kwargs)
        assert get_current_invocation_context() is outer
    assert_identity(spans(), "business-user" if verified else user_id, "sess")


@pytest.mark.asyncio
async def test_approval_interrupt_releases_identity_before_each_sse_event():
    from ksadk.conversations.runtime import stream_responses_conversation_turn

    class ApprovalRunner(Runner):
        async def stream(self, input_data):
            call = {
                "tool_name": "write_workspace_file",
                "tool_args": {"path": "notes.txt"},
                "run_id": "run-approval",
            }
            yield {"type": "tool_call", **call}
            yield {
                "type": "tool_result",
                **call,
                "tool_output": {
                    "ok": False,
                    "type": "approval_required",
                    "approval_request": {
                        "id": "appr_write",
                        "tool_name": call["tool_name"],
                        "risk_level": "medium",
                        "side_effects": ["workspace_write"],
                    },
                },
            }
            yield {"type": "final", "output": "should not complete"}

    service = InMemorySessionService()
    saw_interrupt = False
    with bind_session_service(service):
        async for chunk in stream_responses_conversation_turn(
            runner=ApprovalRunner(),
            agent_id="fixture_agent",
            user_id="user-1",
            session_id="sess-approval",
            messages=[{"role": "user", "content": "write a note"}],
            model=None,
            prepare_runner=lambda *_: None,
            session_service_provider=lambda: service,
        ):
            if chunk.startswith("event: response.incomplete\n"):
                saw_interrupt = True
            assert get_current_invocation_context() is None
            assert get_current_tool_execution_context_or_default().session_id == ""
    assert saw_interrupt


def _legacy_run_record(framework):
    from ksadk.kernel.state import RunState
    from ksadk.kernel.store import RunRecord
    from ksadk.runtime import RunHandle

    request = StartRequest(
        input="original prompt",
        user_id="native-user",
        agent_id="agent",
        session_id="session",
        config={"approval_mode": "manual"},
        metadata={
            "run_id": "public-run",
            "command_id": "command",
            TRUSTED_IDENTITY_METADATA_KEY: {
                "identity_namespace": "test",
                "tenant_id": "tenant",
                "subject_type": "user",
                "subject_id": "subject",
            },
        },
    )
    native_ref = {"user_id": request.user_id, "agent_id": request.agent_id}
    if framework == "langgraph":
        native_ref["managed_a2a_takeover"] = True
        native_ref["framework_ref"] = {
            "langgraph": {"checkpoint_id": "checkpoint", "thread_id": "thread"}
        }
    handle = RunHandle(
        run_id="private-run",
        session_id=request.session_id,
        runtime_type=framework,
        native_ref=native_ref,
    )
    record = RunRecord(
        run_id="public-run",
        session_id=request.session_id,
        agent_instance_id=request.agent_id,
        state=RunState.RUNNING,
        metadata={
            "runtime_run_id": handle.run_id,
            "command_id": "command",
            "start_request": request.model_dump(mode="json"),
        },
    )
    return handle, record


@pytest.mark.asyncio
@pytest.mark.parametrize("framework", ["adk", "langgraph"])
@pytest.mark.parametrize("verified", [False, True])
async def test_restore_pre_fix_kernel_snapshot_keeps_storage_and_trace_separate(
    spans, framework, verified
):
    from ksadk.runtime.framework_adapters import ADKRuntimeAdapter, LangGraphRuntimeAdapter
    from tests.runtime.test_capability_matrix import _AttachableRunner

    adapter = (
        ADKRuntimeAdapter(_AttachableRunner())
        if framework == "adk"
        else LangGraphRuntimeAdapter(_AttachableRunner())
    )
    if framework == "langgraph":
        adapter.configure_managed_a2a(SimpleNamespace(outbound_enabled=True))
    handle, record = _legacy_run_record(framework)
    raw = record.metadata["start_request"]
    assert "trace_user_id" not in raw
    if not verified:
        raw["metadata"].pop(TRUSTED_IDENTITY_METADATA_KEY)
    record.metadata["tenant_id"] = raw["user_id"] if not verified else "tenant"
    await adapter.attach(handle)
    await adapter.restore_run_record(handle, record)
    run = adapter._active_runs[handle.run_id]
    assert run._start_request.user_id == handle.native_ref["user_id"] == "native-user"
    runner_input = adapter._build_runner_input(handle, run._start_request)
    assert runner_input["input"] is None and runner_input["checkpoint_resume"] is True
    _ = [event async for event in adapter._map_runner_stream(handle, runner_input)]
    (span,) = spans()
    assert span.attributes["session.id"] == handle.session_id
    for key in USER_KEYS:
        assert span.attributes.get(key) == ("subject" if verified else None)


@pytest.mark.asyncio
@pytest.mark.parametrize("verified", [False, True])
async def test_managed_codex_expert_keeps_tenant_out_of_trace(spans, monkeypatch, verified):
    from ksadk.a2a.codex_runtime import managed_codex_events

    authority = SimpleNamespace(
        session_id="sess",
        register_managed_a2a=lambda _: None,
        managed_invocation_policy=lambda: None,
    )
    monkeypatch.setattr("ksadk.a2a.codex_runtime.current_run_event_authority", lambda: authority)
    request = StartRequest(
        input="hello",
        session_id="sess",
        user_id="tenant",
        trace_user_id="",
        metadata={TRUSTED_IDENTITY_METADATA_KEY: IDENTITY.to_payload()} if verified else {},
    )

    async def native_events():
        assert get_current_invocation_context().user_id == "tenant"
        with trace.get_tracer(__name__).start_as_current_span("native"):
            yield SimpleNamespace(event_type="run.started", source=SimpleNamespace())

    client = SimpleNamespace(_a2a_expert_bridge=SimpleNamespace(experts={}))
    bootstrap = SimpleNamespace(
        outbound_enabled=True, runtime_metadata=SimpleNamespace(agent_id="a")
    )
    events = managed_codex_events(client, bootstrap, native_events(), request=request)
    assert len([event async for event in events]) == 1
    (span,) = spans()
    assert span.attributes["session.id"] == "sess"
    assert span.attributes.get("user.id") == ("business-user" if verified else None)


@pytest.mark.asyncio
async def test_real_mcp_client_spans_with_independent_roots(spans, monkeypatch):
    Client = pytest.importorskip("mcp.client.client").Client
    MCPServer = pytest.importorskip("mcp.server.mcpserver").MCPServer
    # The MCP module caches its tracer on import, before this test binds the provider.
    monkeypatch.setattr("mcp.shared._otel._tracer", trace.get_tracer("mcp-python-sdk"))
    server = MCPServer("fixture")

    @server.tool()
    def echo(text: str) -> str:
        """Return the input."""
        return text

    context = session_invocation_context({}, session_id="sess", user_id=OWNER, identity=IDENTITY)
    with platform_invocation_scope(context):
        async with Client(server, mode="legacy") as client:
            await client.list_tools()
            await client.call_tool("echo", {"text": "hello"})
    sent = [s for s in spans() if s.name.startswith("MCP send")]
    assert len(sent) >= 3
    for span in sent:
        assert span.attributes["session.id"] == "sess"
        for key in USER_KEYS:
            assert span.attributes[key] == "business-user"


def test_langgraph_family_exports_independent_framework_spans(tmp_path):
    """Isolate global LangChain instrumentation and run actual graphs without a network model."""
    pytest.importorskip("openinference.instrumentation.langchain")
    pytest.importorskip("deepagents")
    script = r"""
import asyncio
from types import SimpleNamespace

from deepagents import create_deep_agent
from langchain.agents import create_agent
from langchain_core.language_models.fake_chat_models import FakeMessagesListChatModel
from langchain_core.messages import AIMessage
from langgraph.graph import END, START, MessagesState, StateGraph

from ksadk.runners.deepagents_runner import DeepAgentsRunner
from ksadk.runners.langchain_runner import LangChainRunner
from ksadk.runners.langgraph_runner import LangGraphRunner
from ksadk.runtime import StartRequest
from ksadk.runtime.framework_adapters import LangGraphRuntimeAdapter
from ksadk.runtime_context import TRUSTED_IDENTITY_METADATA_KEY
from ksadk.sessions import InMemorySessionService, bind_session_service
from ksadk.sessions.invocation_identity import identity_native_user_id
from ksadk.tracing import setup_tracing, shutdown_tracing

class Model(FakeMessagesListChatModel):
    def bind_tools(self, tools, **kwargs):
        return self

async def check(framework, runner_type, graph):
    detection = SimpleNamespace(
        name="fixture_agent", type=SimpleNamespace(value=framework),
        entry_point="agent.py", agent_variable="root_agent", package_path=".",
    )
    runner = runner_type(detection, ".")
    runner._agent = graph
    adapter = LangGraphRuntimeAdapter(runner)
    identity = dict(identity_namespace="app", tenant_id="tenant", subject_type="user",
                    subject_id="user-" + framework)
    owner = identity_native_user_id(identity)
    service = InMemorySessionService()
    with bind_session_service(service):
        await service.create_session("fixture_agent", owner, framework)
        handle = await adapter.start(StartRequest(
            input="hello", agent_id="fixture_agent", user_id=owner, session_id=framework,
            metadata={TRUSTED_IDENTITY_METADATA_KEY: identity},
        ))
        events = [event async for event in adapter.stream(handle)]
        assert events[-1].event_type == "run.completed", events[-1]
    await runner.close()
    spans = exporter.get_finished_spans()
    assert any(s["name"] == "fixture_agent" for s in spans), spans
    assert any(s["name"] == "LangGraph" for s in spans), spans
    for span in spans:
        attrs = span["attributes"]
        assert attrs["session.id"] == framework, span
        for key in ("ksadk.user_id", "user.id", "langfuse.user.id"):
            assert attrs[key] == identity["subject_id"], span
    exporter.clear()

async def main():
    graph = StateGraph(MessagesState)
    graph.add_node("answer", lambda state: {"messages": [AIMessage(content="done")]})
    graph.add_edge(START, "answer")
    graph.add_edge("answer", END)
    await check("langgraph", LangGraphRunner, graph.compile())
    for name, runner, create in (("langchain", LangChainRunner, create_agent),
                                 ("deepagents", DeepAgentsRunner, create_deep_agent)):
        model = Model(responses=[AIMessage(content="done")], disable_streaming=True)
        await check(name, runner, create(model=model))

exporter = setup_tracing()
try:
    asyncio.run(main())
finally:
    shutdown_tracing()
"""
    result = subprocess.run(
        [sys.executable, "-c", script],
        cwd=tmp_path,
        env={"PATH": os.environ["PATH"], "PYTHONPATH": str(Path(__file__).resolve().parents[1])},
        capture_output=True,
        text=True,
        timeout=45,
    )
    assert result.returncode == 0, result.stdout + result.stderr
