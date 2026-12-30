"""Evidence starts at admission, travels outside the logical Message, and follows ADK input."""

from contextlib import asynccontextmanager, contextmanager

import httpx
import pytest

from ksadk.a2a import collaboration_evidence as wire_evidence
from ksadk.a2a.invocation_policy import A2AInvocationPolicy, A2AInvocationPolicyDecision
from ksadk.a2a.message_digest import canonical_message_sha256
from tests.a2a.test_a2a_protocol_e2e import _build_app
from tests.a2a.test_invocation_service_r85 import Wire, request, service, trigger


class RecordingRun:
    run_id = "public-run"

    def __init__(self):
        self.starts = []
        self.finishes = []
        self.outputs = []
        self.expected = []
        self.consumptions = []
        self.seals = []
        self.statuses = []
        self.model_input_hook = False
        self.gaps = []

    @contextmanager
    def delegation(self, **fields):
        self.starts.append(fields)
        self.context = {
            "delegation_ref": {
                "caller_run_id": self.run_id,
                "call_id": fields["call_id"],
                "attempt_id": fields["attempt_id"],
            }
        }
        yield self

    def signed_context(self, *, message_id):
        return {"test_message_id": message_id}

    def expect_output(self, ref, output_id):
        self.expected.append((ref, output_id))

    def received(self, **fields):
        self.outputs.append(fields)
        return {"stream_id": self.run_id, "event_id": fields["output_id"]}

    def incomplete_delegation(self, *, reason):
        self.gaps.append(reason)

    def observe_model_inputs(self):
        self.model_input_hook = True

    def consumed(self, **fields):
        self.consumptions.append(fields)

    def status(self, **fields):
        self.statuses.append(fields)

    def seal_children(self, run_ids):
        self.seals.append(run_ids)

    def finish(self, status, reason=None):
        self.finishes.append(status)


@pytest.fixture
def recording(monkeypatch):
    run = RecordingRun()
    monkeypatch.setattr(wire_evidence, "current_evidence_run", lambda: run)
    from ksadk.a2a import adk_evidence

    monkeypatch.setattr(adk_evidence, "current_evidence_run", lambda: run)
    return run


@pytest.mark.asyncio
async def test_managed_denial_records_attempt_before_admission(recording):
    policy = A2AInvocationPolicy(evaluator=lambda *_: A2AInvocationPolicyDecision("deny"))
    svc, _, wire = await service(policy=policy)
    with pytest.raises(PermissionError):
        _ = [e async for e in svc.invoke(request(), trigger_ref=trigger())]
    assert not wire.calls
    assert recording.starts == [
        {
            "call_id": "call_1",
            "attempt_id": "attempt-1",
            "agent_id": request().spec.target_agent_id,
            "version_id": request().spec.expected_version_id,
            "scope_id": request().scope_id,
            "input": [{"text": "hello"}],
        }
    ]
    assert recording.finishes == ["rejected"]


@pytest.mark.asyncio
async def test_managed_carrier_preserves_digest_and_seals_only_verified_roster(
    recording, monkeypatch
):
    req = request()

    class SignedWire(Wire):
        @asynccontextmanager
        async def open_prepared_message_stream(self, prepared, message, *, metadata):
            assert metadata[wire_evidence.CONTEXT_KEY] == {
                "test_message_id": req.message.message_id
            }
            assert not message.HasField("metadata")
            assert canonical_message_sha256(message) == req.message_sha256
            async with super().open_prepared_message_stream(prepared, message) as events:
                yield events

    wire = SignedWire()
    wire.task.metadata.update({wire_evidence.ROSTER_KEY: {"proof": "test"}})
    checks = []

    def verify(envelope, context, *, agent_id, message_id):
        checks.append((envelope, context, agent_id, message_id))
        return ["actual-child"] if envelope == {"proof": "test"} else None

    monkeypatch.setattr(wire_evidence, "verify_child_roster", verify)
    svc, _, _ = await service(wire=wire)
    _ = [e async for e in svc.invoke(req, trigger_ref=trigger())]
    assert sum(command == "send" for command, _ in wire.calls) == 1
    assert all(check[2:] == (req.spec.target_agent_id, req.message.message_id) for check in checks)
    assert (
        checks and recording.seals and all(roster == ["actual-child"] for roster in recording.seals)
    )
    assert [output["output"] for output in recording.outputs] == ["hello"]
    assert recording.expected == [
        (recording.context["delegation_ref"], recording.outputs[0]["output_id"])
    ]
    assert recording.finishes == ["completed"]
    assert recording.consumptions == []


@pytest.mark.asyncio
@pytest.mark.parametrize("short_circuit", [False, True])
async def test_standalone_http_and_native_model_consumption(
    recording, tmp_path, monkeypatch, short_circuit
):
    from google.adk.agents import LlmAgent
    from google.adk.apps import App
    from google.adk.flows.llm_flows import base_llm_flow
    from google.adk.models.base_llm import BaseLlm
    from google.adk.models.llm_response import LlmResponse
    from google.adk.runners import Runner
    from google.adk.sessions import InMemorySessionService
    from google.adk.telemetry import tracing as adk_tracing
    from google.genai import types
    from opentelemetry import trace
    from opentelemetry.sdk.trace import TracerProvider

    from ksadk.a2a import standalone_handoff_tool

    tracer = TracerProvider().get_tracer("adk-test")
    monkeypatch.setattr(trace, "get_tracer", lambda *args, **kwargs: tracer)
    monkeypatch.setattr(adk_tracing, "tracer", tracer)
    if hasattr(base_llm_flow, "tracer"):  # Earlier ADK versions import the tracer directly.
        monkeypatch.setattr(base_llm_flow, "tracer", tracer)
    app, _ = _build_app(f"sqlite+aiosqlite:///{tmp_path}/tasks.db")
    messages = []

    class Model(BaseLlm):
        model: str = "fixture"

        async def generate_content_async(self, llm_request, stream=False):
            parts = [
                p.function_response
                for c in llm_request.contents
                for p in c.parts
                if p.function_response
            ]
            messages.append(parts)
            if parts:
                yield LlmResponse(
                    content=types.Content(role="model", parts=[types.Part(text="done")])
                )
            else:
                yield LlmResponse(
                    content=types.Content(
                        role="model",
                        parts=[
                            types.Part(
                                function_call=types.FunctionCall(
                                    id="call_f", name="ask_echo", args={"message": "ping"}
                                )
                            )
                        ],
                    )
                )

    def before_model_callback(callback_context, llm_request):
        if short_circuit and any(
            p.function_response for c in llm_request.contents for p in c.parts
        ):
            return LlmResponse(
                content=types.Content(role="model", parts=[types.Part(text="cached")])
            )

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app)) as http:
        tool = standalone_handoff_tool(
            "http://testserver",
            agent_id="echo-agent",
            name="ask_echo",
            httpx_client=http,
        )
        agent = LlmAgent(
            name="caller", model=Model(), tools=[tool], before_model_callback=before_model_callback
        )
        sessions = InMemorySessionService()
        runner = Runner(app=App(name="caller", root_agent=agent), session_service=sessions)
        session = await sessions.create_session(app_name="caller", user_id="u")
        _ = [
            e
            async for e in runner.run_async(
                user_id="u",
                session_id=session.id,
                new_message=types.Content(role="user", parts=[types.Part(text="test")]),
            )
        ]
    assert [start["call_id"] for start in recording.starts] == ["call_f"]
    assert [output["output"] for output in recording.outputs] == ["echo:ping"]
    assert recording.finishes == ["completed"]
    assert recording.model_input_hook
    assert len(messages) == (1 if short_circuit else 2)
    if short_circuit:
        assert recording.consumptions == []
    else:
        assert messages[1][0].response == {"reply": "echo:ping"}
        [use] = recording.consumptions
        assert use["consumer_span"].get_span_context().is_valid
        assert use["consumer_span"].name in {"call_llm", "adk.model_input"}
        assert use["output_id"] == recording.outputs[0]["output_id"]
        assert use["received_event"]["event_id"] == use["output_id"]
        assert use["consumer_input"]["response"] == {"reply": "echo:ping"}


@pytest.mark.asyncio
async def test_concurrent_model_inputs_on_one_agent_span(recording, monkeypatch):
    from types import SimpleNamespace

    from google.adk.models.llm_response import LlmResponse
    from google.genai import types
    from opentelemetry import trace
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export import SimpleSpanProcessor
    from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

    from ksadk.a2a.adk_evidence import A2AModelInputPlugin

    exporter = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    tracer = provider.get_tracer("test")
    monkeypatch.setattr(trace, "get_tracer", lambda *args, **kwargs: tracer)
    plugin = A2AModelInputPlugin()
    invocation = SimpleNamespace(invocation_id="i", run_config=SimpleNamespace())
    parts = []
    for output_id in ("one", "two", "three"):
        tool = SimpleNamespace(invocation_id="i", function_call_id=output_id)
        receipt = SimpleNamespace(delegation_ref={}, output_id=output_id, received_event=output_id)
        plugin.remember(tool, "ask", {"reply": output_id}, receipt)
        response = types.FunctionResponse(id=output_id, name="ask", response={"reply": output_id})
        parts.append(types.Part(function_response=response))

    async def before(inputs):
        context = SimpleNamespace(
            invocation_id="i", _invocation_context=invocation, _event_actions=object()
        )
        request = SimpleNamespace(contents=[types.Content(parts=inputs)])
        await plugin.before_model_callback(callback_context=context, llm_request=request)
        return context

    async def after(context, **fields):
        await plugin.after_model_callback(
            callback_context=context, llm_response=LlmResponse(**fields)
        )

    with tracer.start_as_current_span("invoke_agent main") as agent_span:
        first = await before(parts[:2])
        second = await before(parts[2:])
        await before(parts)  # A before-model cache hit has no after callback.
        await after(await before([types.Part(text="unrelated")]))
        await after(await before(parts), error_code="test-error")
        await after(second, partial=True)
        assert not exporter.get_finished_spans()
        await after(second)
        await after(first)
        await after(first)  # Redelivery cannot duplicate a consumption.
        with tracer.start_as_current_span("call_llm") as native_span:
            await before(parts[2:])
            # ADK 1.x builds a fresh callback context for the same call_llm span.
            fresh = SimpleNamespace(invocation_id="i", _event_actions=object())
            with tracer.start_as_current_span("call_llm"):
                await before(parts[:2])
                await plugin.on_model_error_callback(
                    callback_context=fresh, llm_request=None, error=RuntimeError("model failed")
                )
                await after(fresh)  # Failed requests cannot consume a tool reply.
            await after(fresh, partial=True)
            await after(fresh)
            await after(fresh)  # Redelivery cannot duplicate a native consumption.

    assert [c["output_id"] for c in recording.consumptions] == ["three", "one", "two", "three"]
    consumers = [c["consumer_span"] for c in recording.consumptions]
    assert consumers[0] is not consumers[1]
    assert consumers[1] is consumers[2]
    assert consumers[3] is native_span
    inputs = [span for span in exporter.get_finished_spans() if span.name == "adk.model_input"]
    assert [span.context for span in inputs] == [span.get_span_context() for span in consumers[:2]]
    assert all(span.parent == agent_span.get_span_context() for span in inputs)
    await plugin.after_run_callback(invocation_context=invocation)
    assert not plugin._requests


@pytest.mark.asyncio
async def test_parallel_calls_denial_and_business_retry_survive_replay(tmp_path, monkeypatch):
    import asyncio
    from types import SimpleNamespace

    from a2a.types import Message, Part, Role
    from opentelemetry.sdk.trace import TracerProvider

    from ksadk.observability import multi_agent_evidence as facade
    from ksadk.observability.evidence_store import EvidenceStore

    tracer = TracerProvider().get_tracer("caller-test")
    delivery = SimpleNamespace(
        source_id="local",
        project_id="suite",
        capture=True,
        store=EvidenceStore(tmp_path / "attempts.db"),
    )
    monkeypatch.setattr(facade, "start_evidence_delivery", lambda: delivery)
    monkeypatch.setattr(facade.trace, "get_tracer", lambda *args, **kwargs: tracer)
    wire = Wire(events=[Message(role=Role.ROLE_AGENT, message_id="m", parts=[Part(text="reply")])])

    def policy(req, _):
        return A2AInvocationPolicyDecision(
            "deny" if (req.handle.call_id, req.handle.attempt_id) == ("A", "first") else "allow"
        )

    svc, _, _ = await service(wire, A2AInvocationPolicy(evaluator=policy))

    def build(call_id, attempt_id):
        req = request()
        handle = req.handle.model_copy(update={"call_id": call_id, "attempt_id": attempt_id})
        return req.model_copy(
            update={
                "handle": handle,
                "idempotency_token": f"request-{call_id}-{attempt_id}",
            }
        )

    async def invoke(req):
        source = trigger().model_copy(update={"call_id": req.handle.call_id})
        return [event async for event in svc.invoke(req, trigger_ref=source)]

    with (
        tracer.start_as_current_span("root") as span,
        facade.evidence_run(
            run_id="public-run",
            session_id="s",
            agent_id="caller",
            span=span,
        ) as run,
    ):
        rejected, second, other = build("A", "first"), build("A", "retry"), build("B", "first")
        with pytest.raises(PermissionError):
            await invoke(rejected)
        await asyncio.gather(invoke(second), invoke(other))
        await invoke(other)
        run.finish("completed")
        events = delivery.store.events(run.stream_id)

    assert sum(command == "send" for command, _ in wire.calls) == 2
    expected = {("A", "first"), ("A", "retry"), ("B", "first")}
    started = [e for e in events if e["event_type"] == "a2a.delegation.started"]
    assert len(started) == 3
    assert {
        (e["delegation_ref"]["call_id"], e["delegation_ref"]["attempt_id"]) for e in started
    } == expected
    assert sorted(
        e["data"]["status"] for e in events if e["event_type"] == "a2a.delegation.finished"
    ) == [
        "completed",
        "completed",
        "rejected",
    ]
    assert sum(e["event_type"] == "a2a.result.received" for e in events) == 2
    assert events[-1]["data"]["local_attempt_count"] == 3


@pytest.mark.asyncio
async def test_known_endpoint_lookup_failure_and_unconfigured_card_identity(recording):
    from a2a.client.errors import AgentCardResolutionError

    from ksadk.a2a.langgraph import stream_a2a_agent_events

    calls = []

    def unavailable(request):
        calls.append(request.method)
        return httpx.Response(503)

    async with httpx.AsyncClient(transport=httpx.MockTransport(unavailable)) as http:
        for target in ("configured-agent", None):
            with pytest.raises(AgentCardResolutionError):
                _ = [
                    e
                    async for e in stream_a2a_agent_events(
                        "https://test.invalid",
                        "hello",
                        httpx_client=http,
                        agent_id=target,
                    )
                ]
    assert calls == ["GET", "GET"]
    assert recording.gaps == ["missing_target_identity"]
    assert [start["agent_id"] for start in recording.starts] == ["configured-agent"]
    assert recording.finishes == ["failed"]
    assert recording.outputs == []


@pytest.mark.asyncio
async def test_standalone_fresh_claims_match_each_http_send(recording, tmp_path):
    import json

    from ksadk.a2a.langgraph import stream_a2a_agent_events

    wire_ids = []

    async def record_send(request):
        if request.method == "POST":
            body = json.loads(request.content)
            message = body.get("params", body).get("message")
            if message is not None:
                wire_ids.append(message["messageId"])

    app, _ = _build_app(f"sqlite+aiosqlite:///{tmp_path}/tasks.db")
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), event_hooks={"request": [record_send]}
    ) as http:
        for text in ("first question", "changed question"):
            events = [
                e
                async for e in stream_a2a_agent_events(
                    "http://testserver",
                    text,
                    agent_id="echo-agent",
                    call_id="same-call",
                    attempt_id="same-attempt",
                    httpx_client=http,
                )
            ]
            assert any(e["type"] == "text" for e in events)

    assert len(set(wire_ids)) == 2
    assert [entry["fresh_message_id"] for entry in recording.starts] == wire_ids
    assert [(entry["call_id"], entry["attempt_id"]) for entry in recording.starts] == [
        ("same-call", "same-attempt"),
        ("same-call", "same-attempt"),
    ]
