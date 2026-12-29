"""Exercise Runner → durable Kernel event → session history with real OTel spans."""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager

import pytest
from opentelemetry import trace
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from opentelemetry.sdk.trace.sampling import ALWAYS_OFF

from ksadk.events.canonical import RunCompleted, SourceRef
from ksadk.events.session_event import envelope_to_session_event
from ksadk.kernel.worker import AgentKernelWorker
from ksadk.runtime.adapter import StartRequest
from ksadk.runtime.runner_adapter import RunnerRuntimeAdapter
from ksadk.server.routes.projection import _event_to_action_payload
from tests.kernel.control_harness import AGENT, command, kernel_stack


@pytest.fixture
def captured(monkeypatch):
    provider = TracerProvider()
    exporter = InMemorySpanExporter()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    tracer = provider.get_tracer("test-conversation")
    # Patch the facade so teardown also restores the streaming module's tracer.
    monkeypatch.setattr("ksadk.conversations.runtime._get_conversation_tracer", lambda: tracer)
    yield tracer, exporter
    provider.shutdown()


@pytest.fixture
def evidence_store(tmp_path, monkeypatch):
    from types import SimpleNamespace

    from ksadk.observability import multi_agent_evidence
    from ksadk.observability.evidence_store import EvidenceStore

    delivery = SimpleNamespace(
        source_id="src", project_id="project", capture=None, store=EvidenceStore(tmp_path / "db")
    )
    monkeypatch.setenv("KSADK_EVIDENCE_ENABLED", "true")
    monkeypatch.setattr(multi_agent_evidence, "start_evidence_delivery", lambda: delivery)
    return delivery.store


class ChunkRunner:
    def __init__(self, tracer):
        self.tracer = tracer

    async def stream(self, _input):
        with self.tracer.start_as_current_span("lookup"):
            pass
        yield {"type": "final", "output": "done"}


class NativeRunner:
    def __init__(self, *, child=False):
        self.child = child

    async def stream_canonical_events(self, _input):
        yield RunCompleted(
            schema_version=2,
            timestamp=1.0,
            event_id="done",
            seq=1,
            run_id="runner-private-id",
            scope_id="native",
            parent_scope_id="outer" if self.child else None,
            source=SourceRef(
                framework="ksadk",
                metadata={
                    "keep": "yes",
                    "metrics": {"duration_ms": 4},
                    "trace_ref": {"trace_id": "f" * 32, "root_span_id": "a" * 16},
                },
            ),
            status="completed",
            output_refs=(),
        )


async def run_native(*, child=False):
    adapter = RunnerRuntimeAdapter(NativeRunner(child=child), runtime_type="ksadk")
    handle = await adapter.start(
        StartRequest(
            input="run", user_id="user", session_id="s1", metadata={"invocation_id": "client"}
        )
    )
    return [event async for event in adapter.stream(handle)][-1]


@pytest.mark.parametrize("kind", ["ksadk", "adk"])
async def test_kernel_links_each_completed_run_to_its_own_conversation_span(captured, kind):
    tracer, exporter = captured
    stack = await kernel_stack()
    adapter = RunnerRuntimeAdapter(ChunkRunner(tracer), runtime_type=kind)
    worker = AgentKernelWorker(
        stack.store,
        adapter_factory=lambda: adapter,
        session_events=stack.events,
    )
    lease = await stack.lease()
    run_ids = []
    for key in ("order-1", "order-2"):
        cmd = command(idempotency_key=key)
        await stack.kernel.submit(cmd, permit=stack.permit("enqueue"))
        result = await worker.run_once(AGENT, lease)
        assert result.outcome == "completed"
        assert result.run_id is not None
        execution = worker.execution_for(result.run_id)
        if execution is not None:
            await asyncio.wait_for(execution.stream_task, timeout=2)
        duplicate = await stack.kernel.submit(cmd, permit=stack.permit("enqueue"))
        assert duplicate.status == "duplicate"
        run_ids.append(result.run_id)

    rows = await stack.events.read("s1", 0, 100)
    completed = [row for row in rows if row.event_type == "run.completed"]
    assert [row.run_id for row in completed] == run_ids
    spans = exporter.get_finished_spans()
    roots = [s for s in spans if s.name != "lookup"]
    tools = [s for s in spans if s.name == "lookup"]
    assert len(roots) == len(tools) == 2
    assert roots[0].context.trace_id != roots[1].context.trace_id
    for row, root, tool in zip(completed, roots, tools, strict=True):
        ref = {
            "trace_id": f"{root.context.trace_id:032x}",
            "root_span_id": f"{root.context.span_id:016x}",
        }
        assert row.payload["source"]["metadata"]["trace_ref"] == ref
        assert root.attributes["session.id"] == "s1"
        assert tool.parent == root.context
        projected = _event_to_action_payload(envelope_to_session_event(row))
        assert projected["InvocationId"] == row.run_id
        assert projected["Content"]["runtime_event"]["source"]["metadata"]["trace_ref"] == ref
    assert not trace.get_current_span().get_span_context().is_valid


async def test_native_root_replaces_untrusted_reference_and_preserves_metrics(captured):
    _, exporter = captured
    event = await run_native()
    (root,) = exporter.get_finished_spans()
    assert event.source.metadata["trace_ref"] == {
        "trace_id": f"{root.context.trace_id:032x}",
        "root_span_id": f"{root.context.span_id:016x}",
    }
    assert event.source.metadata["keep"] == "yes"
    assert event.source.metadata["metrics"]["duration_ms"] == 4


async def test_child_completion_cannot_supply_the_run_receipt(captured):
    event = await run_native(child=True)
    assert "trace_ref" not in event.source.metadata


@pytest.mark.parametrize("mode", ["disabled", "unsampled", "invalid"])
async def test_unavailable_trace_preserves_completion_without_untrusted_ref(monkeypatch, mode):
    if mode == "invalid":

        class InvalidSpan:
            def is_recording(self):
                return True

            def get_span_context(self):
                return type("Context", (), {"trace_id": 0, "span_id": 0, "is_valid": True})()

        @asynccontextmanager
        async def invalid_scope(_name):
            yield InvalidSpan()

        monkeypatch.setattr("ksadk.runtime.runner_adapter._conversation_span_scope", invalid_scope)
    else:
        tracer = (
            None if mode == "disabled" else TracerProvider(sampler=ALWAYS_OFF).get_tracer("off")
        )
        monkeypatch.setattr("ksadk.conversations.runtime._get_conversation_tracer", lambda: tracer)
    event = await run_native()
    assert event.status == "completed"
    assert "trace_ref" not in event.source.metadata
    assert event.source.metadata["keep"] == "yes"


@pytest.mark.parametrize("capture", [False, True])
async def test_native_receipt_is_identical_over_sse_and_history(
    captured, monkeypatch, evidence_store, capture
):
    monkeypatch.setenv("KSADK_EVIDENCE_ENABLED", str(capture).lower())
    import json

    import httpx

    from ksadk.kernel import bootstrap, ingress
    from ksadk.server.composition import configure_runtime_app
    from ksadk.server.factory import RuntimeAppConfig, create_runtime_app
    from tests.kernel.control_harness import TENANT
    from tests.runners.test_adk_multi_llm_runtime_events import runner_for, two_llm_responses

    tracer, exporter = captured
    monkeypatch.setattr("ksadk.runners.adk_runner.tracer", tracer)
    stack = await kernel_stack()
    adapter = RunnerRuntimeAdapter(runner_for(two_llm_responses()), runtime_type="adk")
    worker = AgentKernelWorker(
        stack.store, adapter_factory=lambda: adapter, session_events=stack.events
    )
    lease = await stack.lease()
    await stack.kernel.submit(command(), permit=stack.permit("enqueue"))
    result = await worker.run_once(AGENT, lease)
    assert result.run_id is not None
    run = await stack.store.load_run(result.run_id)
    assert run.metadata["runtime_run_id"] != result.run_id
    execution = worker.execution_for(result.run_id)
    if execution is not None:
        await asyncio.wait_for(execution.stream_task, timeout=2)

    monkeypatch.setenv("AGENT_KERNEL_AUTHORITY_MODE", "hosted")
    monkeypatch.setattr(ingress, "get_agent_kernel", lambda: stack.kernel)
    monkeypatch.setattr(bootstrap, "get_agent_kernel_runtime", lambda: None)
    app = create_runtime_app(
        RuntimeAppConfig(
            route_groups={"sessions"}, session_service_provider=lambda: stack.session_service
        ),
        configure_runtime_app,
    )
    app.include_router(ingress.agent_kernel_router())
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://runtime.test"
    ) as client:
        response = await client.get(
            ingress.KERNEL_INGRESS_SESSION_EVENTS_PATH,
            params={
                "tenant_id": TENANT,
                "agent_instance_id": AGENT,
                "session_id": "s1",
                "timeout": 0.1,
            },
            headers={"X-Agent-Control-Permit": stack.permit("subscribe_events").model_dump_json()},
        )
        assert response.status_code == 200, response.text
        frames = [
            json.loads(line[6:]) for line in response.text.splitlines() if line.startswith("data: ")
        ]
        (terminal,) = [item for item in frames if item["event_type"] == "run.completed"]
        response = await client.post(
            "/agentengine/api/v1/ListSessionEvents",
            json={
                "AgentId": AGENT,
                "SessionId": "s1",
                "InvocationId": result.run_id,
                "EventTypes": ["run.completed"],
            },
        )
        assert response.status_code == 200, response.text
        (event,) = response.json()["Data"]["Events"]
    native, root = exporter.get_finished_spans()
    assert native.parent == root.context
    assert native.context.trace_id == root.context.trace_id
    assert terminal["run_id"] == event["InvocationId"] == result.run_id
    ref = terminal["source"]["metadata"]["trace_ref"]
    assert ref["trace_id"] == f"{root.context.trace_id:032x}"
    assert ref["root_span_id"] == f"{root.context.span_id:016x}"
    assert event["Content"]["runtime_event"]["source"]["metadata"]["trace_ref"] == ref

    receipt = evidence_store.receipt_for_run("src", "project", result.run_id)
    if capture:
        assert receipt["root_run_id"] == result.run_id
        assert receipt["root_trace_ref"]["trace_id"] == ref["trace_id"]
        assert receipt["root_span_id"] == ref["root_span_id"]
    else:
        assert receipt is None


async def test_resume_keeps_the_public_run_root_when_a_new_span_is_created(captured, evidence_store):
    _, exporter = captured
    request = StartRequest(
        input="run",
        user_id="user",
        session_id="s1",
        agent_id="main",
        metadata={"invocation_id": "public-run"},
    )
    # Simulate a worker stopping after run.started, before a terminal event.
    first = RunnerRuntimeAdapter(NativeRunner(), runtime_type="ksadk")
    handle = await first.start(request)
    stream = first.stream(handle)
    assert (await anext(stream)).event_type == "run.started"
    await stream.aclose()
    original = evidence_store.receipt_for_run("src", "project", "public-run")
    assert original is not None

    resumed = RunnerRuntimeAdapter(NativeRunner(), runtime_type="ksadk")
    handle = await resumed.start(request)
    handle.native_ref["execution_receipt"] = {"root_span_id": "a" * 16}
    events = [event async for event in resumed.stream(handle)]
    first_span, second_span = exporter.get_finished_spans()
    assert first_span.context.trace_id != second_span.context.trace_id
    assert handle.native_ref["execution_receipt"] == original
    assert events[-1].source.metadata["trace_ref"] == {
        "trace_id": f"{first_span.context.trace_id:032x}",
        "root_span_id": f"{first_span.context.span_id:016x}",
    }


async def test_evidence_root_uses_business_identity_only_inside_runner(
    captured, evidence_store, monkeypatch
):
    from ksadk.tracing.identity import current_trace_identity

    tracer, _ = captured
    seen = []
    original = tracer.start_span

    def start_span(*args, **kwargs):
        seen.append(current_trace_identity())
        return original(*args, **kwargs)

    monkeypatch.setattr(tracer, "start_span", start_span)
    adapter = RunnerRuntimeAdapter(NativeRunner(), runtime_type="ksadk")
    handle = await adapter.start(
        StartRequest(input="run", session_id="s1", user_id="customer", agent_id="main")
    )
    async for _ in adapter.stream(handle):
        assert current_trace_identity() is None
    assert seen == [("s1", "customer")]


async def test_nested_completion_does_not_close_root_evidence(captured, evidence_store):
    from ksadk.observability.multi_agent_evidence import current_evidence_run

    class NestedRunner(NativeRunner):
        async def stream_canonical_events(self, data):
            run = current_evidence_run()
            async for event in NativeRunner(child=True).stream_canonical_events(data):
                yield event
            assert evidence_store.fact(run.stream_id, "finish") is None
            async for event in super().stream_canonical_events(data):
                yield event.model_copy(update={"event_id": "root-done", "seq": 2})

    adapter = RunnerRuntimeAdapter(NestedRunner(), runtime_type="ksadk")
    handle = await adapter.start(
        StartRequest(input="run", user_id="user", agent_id="main", session_id="s1")
    )
    events = [event async for event in adapter.stream(handle)]
    assert "trace_ref" not in events[-2].source.metadata
    assert events[-1].source.metadata["trace_ref"]["root_span_id"] == (
        handle.native_ref["execution_receipt"]["root_span_id"]
    )


async def test_interleaved_streams_keep_spans_private_to_runner_tasks(captured):
    tracer, exporter = captured
    adapter = RunnerRuntimeAdapter(ChunkRunner(tracer), runtime_type="ksadk")
    streams = {}
    for session_id in ("s1", "s2"):
        handle = await adapter.start(
            StartRequest(input="run", user_id="user", session_id=session_id)
        )
        streams[session_id] = adapter.stream(handle)

    initial_context = trace.get_current_span().get_span_context()
    receipts = {}
    while streams:
        for session_id, stream in list(streams.items()):
            event = await anext(stream, None)
            assert trace.get_current_span().get_span_context() == initial_context
            if event is None:
                streams.pop(session_id)
            elif event.event_type == "run.completed":
                receipts[session_id] = event.source.metadata["trace_ref"]["trace_id"]

    roots = [span for span in exporter.get_finished_spans() if span.name != "lookup"]
    assert len(set(receipts.values())) == 2
    assert receipts == {
        span.attributes["session.id"]: f"{span.context.trace_id:032x}" for span in roots
    }
