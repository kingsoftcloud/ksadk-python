from types import SimpleNamespace

import pytest
from opentelemetry.sdk.trace import TracerProvider


@pytest.mark.asyncio
async def test_adapter_returns_business_root_and_keeps_evidence_out_of_consumer(monkeypatch):
    from contextlib import contextmanager
    from contextvars import ContextVar

    from ksadk.conversations import runtime_observability
    from ksadk.observability import multi_agent_evidence
    from ksadk.runtime.adapter import StartRequest
    from ksadk.runtime.framework_adapters import ADKRuntimeAdapter

    provider = TracerProvider()
    monkeypatch.setattr(
        runtime_observability, "_get_conversation_tracer", lambda: provider.get_tracer("test")
    )
    monkeypatch.setenv("KSADK_EVIDENCE_ENABLED", "true")
    active = ContextVar("test_active", default=False)
    finished = []
    started = []

    class Run:
        linked = False

        @contextmanager
        def activate(self):
            token = active.set(True)
            try:
                yield
            finally:
                active.reset(token)

        def finish(self, *, status, **fields):
            finished.append((status, fields))

    @contextmanager
    def start(**kwargs):
        assert kwargs["activate"] is False
        assert kwargs["agent_id"] == "main"
        assert kwargs["run_id"] == "main-run"
        span_context = kwargs["span"].get_span_context()
        assert span_context.is_valid
        run = Run()
        run.receipt = {"root_span_id": format(span_context.span_id, "016x")}
        started.append(run.receipt)
        yield run

    class Runner:
        detection_result = SimpleNamespace(name="main")

        async def stream(self, payload):
            assert active.get()
            yield {"type": "final", "output": "real final answer"}

    monkeypatch.setattr(multi_agent_evidence, "evidence_run", start)
    adapter = ADKRuntimeAdapter(Runner())
    handle = await adapter.start(
        StartRequest(
            input="go",
            user_id="u",
            session_id="session",
            agent_id="main",
            metadata={"invocation_id": "main-run"},
        )
    )
    observed = []
    async for event in adapter.stream(handle):
        observed.append(event.event_type)
        assert not active.get()
        assert handle.native_ref["execution_receipt"] == started[0]
    assert observed[0] == "run.started"
    assert observed[-1] == "run.completed"
    assert finished == [("completed", {"output": "real final answer"})]


@pytest.fixture
def signed_parent(monkeypatch):
    from ksadk.observability.multi_agent_evidence import sign_delegation_context

    monkeypatch.setenv("KSADK_EVIDENCE_ENABLED", "1")
    monkeypatch.setenv("KSADK_EVIDENCE_SOURCE_ID", "source")
    monkeypatch.setenv("KSADK_EVIDENCE_PROJECT_ID", "project")
    monkeypatch.setenv("KSADK_EVIDENCE_CONTEXT_KEY", "test-fixture-only")
    root = {"source_id": "source", "project_id": "project", "trace_id": "1" * 32}
    parent = {
        "schema_version": "ksadk.delegation.context/v2",
        "root_run_id": "parent",
        "root_trace_ref": root,
        "root_span_id": "2" * 16,
        "delegation_ref": {"caller_run_id": "parent", "call_id": "call", "attempt_id": "attempt"},
        "delegation_span": {**root, "span_id": "3" * 16},
    }

    def sign(agent, message_id):
        return sign_delegation_context(parent, agent_id=agent, message_id=message_id)

    return parent, sign


@pytest.mark.asyncio
async def test_same_project_child_has_its_own_runagent_trace(tmp_path, monkeypatch, signed_parent):
    from ksadk.conversations import runtime_observability
    from ksadk.observability import multi_agent_evidence
    from ksadk.observability.evidence_admission import verified_binding
    from ksadk.observability.evidence_store import EvidenceStore
    from ksadk.runtime.adapter import StartRequest
    from ksadk.runtime.runner_adapter import RunnerRuntimeAdapter

    parent, sign = signed_parent
    delivery = SimpleNamespace(
        source_id="source", project_id="project", capture=False, store=EvidenceStore(tmp_path / "db")
    )
    monkeypatch.setattr(multi_agent_evidence, "start_evidence_delivery", lambda: delivery)
    tracer = TracerProvider().get_tracer("child")
    monkeypatch.setattr(runtime_observability, "_get_conversation_tracer", lambda: tracer)
    roots = []

    class Runner:
        async def stream(self, payload):
            roots.append(multi_agent_evidence.current_evidence_run().span.get_span_context())
            yield {"type": "final", "output": "done"}

    adapter = RunnerRuntimeAdapter(Runner(), runtime_type="ksadk")
    handle = await adapter.start(
        StartRequest(input="go", user_id="u", session_id="s", agent_id="child")
    )
    handle.native_ref["_ksadk_delegation"] = verified_binding(
        sign("child", "m"), agent_id="child", message_id="m", version_id="v1"
    )
    events = [event async for event in adapter.stream(handle)]
    assert handle.native_ref["execution_receipt"]["root_run_id"] == parent["root_run_id"]
    assert events[-1].source.metadata["trace_ref"] == {
        "trace_id": f"{roots[0].trace_id:032x}",
        "root_span_id": f"{roots[0].span_id:016x}",
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["valid", "unsigned", "wrong_message", "wrong_target", "no_root"])
async def test_a2a_metadata_only_links_real_child_and_roster_round_trips(
    tmp_path,
    monkeypatch,
    signed_parent,
    mode,
):
    from a2a.types import GetTaskRequest, TaskState
    from google.protobuf.json_format import MessageToDict
    from opentelemetry import trace
    from opentelemetry.sdk.trace.export import SimpleSpanProcessor
    from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

    from ksadk.conversations import runtime_observability
    from ksadk.observability import multi_agent_evidence as facade
    from ksadk.observability.evidence_store import EvidenceStore
    from tests.a2a.test_a2a_protocol_e2e import _build_app, _client_for, _close, _EchoRunner, _send

    monkeypatch.setenv("KSADK_EVIDENCE_AUTHORITATIVE_CHILD_LEDGER", "true")
    provider = TracerProvider()
    exported = InMemorySpanExporter()
    provider.add_span_processor(SimpleSpanProcessor(exported))
    tracer = (
        trace.NoOpTracerProvider().get_tracer("off")
        if mode == "no_root"
        else provider.get_tracer("run")
    )
    monkeypatch.setattr(runtime_observability, "_get_conversation_tracer", lambda: tracer)
    delivery = SimpleNamespace(
        source_id="source",
        project_id="project",
        capture=True,
        store=EvidenceStore(tmp_path / "journal.db"),
    )
    monkeypatch.setattr(facade, "start_evidence_delivery", lambda: delivery)
    runner = _EchoRunner()
    runner.detection_result = SimpleNamespace(name="child")
    app, server = _build_app(f"sqlite+aiosqlite:///{tmp_path}/tasks.db", runner)
    client, http = await _client_for(app, card=server.agent_card)
    request = _send("hello")
    message_id = request.message.message_id
    parent, sign = signed_parent
    envelope = sign(
        "attacker" if mode == "wrong_target" else "child",
        "old-message" if mode == "wrong_message" else message_id,
    )
    request.metadata.update({facade.CONTEXT_KEY: parent if mode == "unsigned" else envelope})
    task_id = None
    try:
        async for response in client.send_message(request):
            if response.HasField("task"):
                task_id = response.task.id
        assert task_id
        task = await client.get_task(GetTaskRequest(id=task_id))
    finally:
        await _close(client, http)
    assert task.status.state == TaskState.TASK_STATE_COMPLETED
    assert runner.calls and facade.CONTEXT_KEY not in runner.calls[0]["metadata"]
    receipt = delivery.store.receipt_for_run("source", "project", task_id)
    metadata = MessageToDict(task.metadata)
    if mode != "valid":
        assert facade.ROSTER_KEY not in metadata
        if mode == "no_root":
            assert receipt is None
        else:
            assert receipt["root_run_id"] == task_id
        return
    assert receipt["root_run_id"] == "parent"
    assert facade.verify_child_roster(
        metadata[facade.ROSTER_KEY], parent, agent_id="child", message_id=message_id
    ) == [task_id]
    with delivery.store._db() as db:
        stream_id = db.execute(
            "SELECT stream_id FROM ev_stream WHERE run_id=?", (task_id,)
        ).fetchone()[0]
    events = delivery.store.events(stream_id)
    linked = next(e for e in events if e["event_type"] == "a2a.child_run.linked")
    root = linked["data"]["child_run"]["root_span"]
    assert linked["delegation_ref"] == parent["delegation_ref"]
    assert root["trace_id"] != receipt["root_trace_ref"]["trace_id"]
    assert any(
        format(span.context.span_id, "016x") == root["span_id"]
        and format(span.context.trace_id, "032x") == root["trace_id"]
        for span in exported.get_finished_spans()
    )
    assert [e["event_type"] for e in events] == [
        "run.started",
        "a2a.child_run.linked",
        "run.finished",
        "run.evidence.closed",
    ]


@pytest.mark.asyncio
async def test_kernel_claim_restores_verified_carrier_outside_runner_input(signed_parent):
    from ksadk.kernel.contracts import ControlSource
    from ksadk.kernel.worker import AgentKernelWorker
    from tests.kernel.control_harness import AGENT, FakeAdapter, command, kernel_stack

    parent, sign = signed_parent
    request = command(idempotency_key="a2a", content="business input")
    request = request.model_copy(
        update={
            "source": ControlSource(kind="a2a", ref="task"),
            "payload": {
                **request.payload,
                "ksadk_evidence_carrier": {
                    "message_id": "message",
                    "envelope": sign(AGENT, "message"),
                },
            },
        }
    )
    from ksadk.kernel.store import command_digest

    business_payload = dict(request.payload)
    del business_payload["ksadk_evidence_carrier"]
    without_evidence = request.model_copy(update={"payload": business_payload})
    assert command_digest(without_evidence) == command_digest(request)
    links = []

    class Inspect(FakeAdapter):
        async def stream(self, handle):
            links.append(handle.native_ref["_ksadk_delegation"])
            async for event in super().stream(handle):
                yield event

    adapter = Inspect()
    stack = await kernel_stack(adapter=adapter)
    lease = await stack.lease()
    await stack.kernel.submit(request, permit=stack.permit("enqueue"))
    worker = AgentKernelWorker(
        stack.store, adapter_factory=lambda: adapter, session_events=stack.events
    )
    assert (await worker.run_once(AGENT, lease)).outcome == "completed"
    assert links[0]["envelope"]["context"] == parent
    assert "delegation" not in str(adapter.start_requests[0].model_dump())


@pytest.mark.asyncio
async def test_a2a_resume_loads_original_parent_even_if_new_message_claims_another(
    tmp_path,
    monkeypatch,
    signed_parent,
):
    from ksadk.a2a.resume_store import SQLiteA2AResumeStateStore
    from ksadk.a2a.task_adapter import A2ARuntimeTaskAdapter
    from ksadk.observability.multi_agent_evidence import CONTEXT_KEY, sign_delegation_context
    from ksadk.sessions import bind_session_service
    from ksadk.sessions.local_service import LocalSessionService
    from tests.a2a.test_executor_resume_runtime_adapter import (
        _RecordingRuntimeAdapter,
        _ResumeContext,
    )

    parent, sign = signed_parent
    agent = "child"
    monkeypatch.setenv("KSADK_A2A_AGENT_ID", agent)
    monkeypatch.delenv("KSADK_EVIDENCE_AUTHORITATIVE_CHILD_LEDGER", raising=False)
    context = _ResumeContext("start")
    context.current_task = None
    context.message = SimpleNamespace(message_id="original")
    context.metadata = {CONTEXT_KEY: sign(agent, "original")}
    path = tmp_path / "resume.db"
    first = A2ARuntimeTaskAdapter(
        _RecordingRuntimeAdapter(),
        runtime_type="test",
        resume_state_store=SQLiteA2AResumeStateStore(path),
    )
    with bind_session_service(LocalSessionService(tmp_path / "session.db")):
        handle = await first.start_task(
            task_id=context.task_id, context=context, input_data="start"
        )
    await first.persist_resume_state(
        task_id=context.task_id,
        context=context,
        handle=handle,
        checkpoint_id=None,
        call_id=None,
        payload_kind="free_text",
    )
    context.current_task = SimpleNamespace(id=context.task_id, context_id=context.context_id)
    context.message = SimpleNamespace(message_id="resume")
    other = {
        **parent,
        "root_run_id": "other",
        "delegation_ref": {**parent["delegation_ref"], "caller_run_id": "other"},
    }
    context.metadata = {
        CONTEXT_KEY: sign_delegation_context(other, agent_id=agent, message_id="resume")
    }
    second = A2ARuntimeTaskAdapter(
        _RecordingRuntimeAdapter(),
        runtime_type="test",
        resume_state_store=SQLiteA2AResumeStateStore(path),
    )
    resumed = await second.resume_task(context.task_id, context, answer="continue")
    assert resumed.native_ref["_ksadk_delegation"]["envelope"]["context"] == parent
    assert resumed.native_ref["_ksadk_delegation"]["message_id"] == "original"


@pytest.mark.asyncio
@pytest.mark.parametrize("streaming", [False, True])
async def test_main_conversation_returns_real_receipt_in_response_metadata(
    tmp_path, monkeypatch, streaming
):
    import json

    from ksadk.conversations import runtime
    from ksadk.observability import multi_agent_evidence as facade
    from ksadk.observability.evidence_store import EvidenceStore
    from ksadk.server.routes.models import _run_agent_response_metadata
    from ksadk.sessions.in_memory import InMemorySessionService

    class Runner:
        detection_result = SimpleNamespace(name="main")

        async def invoke(self, input_data):
            return {"output": "hello"}

        async def stream(self, input_data):
            yield {"type": "text", "delta": "hello"}
            yield {"type": "final", "output": "hello"}

    provider = TracerProvider()
    monkeypatch.setattr(runtime, "_get_conversation_tracer", lambda: provider.get_tracer("test"))
    store = EvidenceStore(tmp_path / "evidence.db")
    delivery = SimpleNamespace(source_id="source", project_id="project", capture=True, store=store)
    monkeypatch.setattr(facade, "start_evidence_delivery", lambda: delivery)
    service = InMemorySessionService()
    custom = {"execution_receipt": {"root_run_id": "forged"}, "caller_key": "caller value"}
    options = dict(
        runner=Runner(),
        agent_id="main",
        user_id="u",
        session_id=None,
        invocation_id="main-run",
        model=None,
        custom_metadata=custom,
        request_metadata=custom,
        messages=[{"role": "user", "content": "go"}],
        prepare_runner=lambda *_: None,
        session_service_provider=lambda: service,
    )
    if streaming:
        chunks = [chunk async for chunk in runtime.stream_responses_conversation_turn(**options)]
        payloads = [
            json.loads(c.split("data: ", 1)[1])
            for c in chunks
            if c.startswith(("event: response.created\n", "event: response.completed\n"))
        ]
        assert len(payloads) == 2
        assert payloads[0]["metadata"] == payloads[1]["metadata"]
        metadata = payloads[-1]["metadata"]
    else:
        _, result = await runtime.invoke_conversation_once(**options)
        metadata = _run_agent_response_metadata(custom, result)
    assert metadata["caller_key"] == "caller value"
    receipt = metadata["execution_receipt"]
    assert receipt["root_run_id"] == "main-run"
    assert receipt == store.receipt_for_run("source", "project", "main-run")
