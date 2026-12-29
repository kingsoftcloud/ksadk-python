"""The hosted A2A response must identify the root that actually ran in the Kernel."""

import json
from dataclasses import replace
from types import SimpleNamespace

import pytest
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

from ksadk.a2a.inbound_kernel import InboundKernelSubmission
from ksadk.a2a.kernel_task_adapter import ManagedKernelA2ATaskAdapter
from ksadk.a2a.resume_store import SQLiteA2AResumeStateStore
from ksadk.conversations import runtime_observability
from ksadk.events.run_authority import current_run_event_authority
from ksadk.kernel.contracts import ControlSource
from ksadk.kernel.sqlite_store import SQLiteAgentKernelStore
from ksadk.kernel.worker import AgentKernelWorker
from ksadk.observability import multi_agent_evidence
from ksadk.observability.evidence_store import EvidenceStore
from ksadk.observability.evidence_transport import CONTEXT_KEY, RECEIPT_KEY, verify_child_receipt
from ksadk.runtime.framework_adapters import ADKRuntimeAdapter
from ksadk.sessions.local_service import LocalSessionService
from tests.a2a.test_a2a_protocol_e2e import _EchoRunner
from tests.a2a.test_inbound_kernel import identity
from tests.kernel import control_harness
from tests.kernel.control_harness import AGENT, FakeAdapter, command, kernel_stack
from tests.runtime.test_multi_agent_evidence_wiring import signed_parent as _signed_parent_fixture

signed_parent_context = _signed_parent_fixture


@pytest.fixture
async def open_kernel_store(tmp_path, monkeypatch):
    stores = []

    def open_store(events):
        store = SQLiteAgentKernelStore(tmp_path / "kernel.sqlite", events)
        stores.append(store)
        return store

    monkeypatch.setattr(control_harness, "InMemoryAgentKernelStore", open_store)
    monkeypatch.setattr(
        control_harness,
        "InMemorySessionService",
        lambda: LocalSessionService(tmp_path / "sessions.sqlite"),
    )
    yield open_store
    for store in stores:
        await store.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "mode", ["valid", "failed", "bad_signature", "message_metadata", "no_root", "wrong_run"]
)
async def test_gateway_send_recovers_only_its_admitted_kernel_root(
    tmp_path, monkeypatch, signed_parent_context, open_kernel_store, mode
):
    session = "a2a-kernel-evidence"
    msg = {"messageId": "msg1", "parts": [{"text": "work"}]}
    target = identity({}).target_a2a_agent_id
    parent, sign = signed_parent_context
    monkeypatch.setenv(
        "KSADK_EVIDENCE_PEER_PROJECTS", json.dumps({"main": "project", target: "child"})
    )
    envelope = sign(target, msg["messageId"])
    if mode == "bad_signature":
        envelope["signature"] = "0" * 64
    params = {"message": msg, "metadata": {CONTEXT_KEY: envelope}}
    if mode == "message_metadata":
        msg["metadata"] = params.pop("metadata")
    ingress = identity({"jsonrpc": "2.0", "method": "message/send", "params": params})
    monkeypatch.setenv("KSADK_EVIDENCE_PROJECT_ID", "child")
    actual_root = {
        "source_id": "source",
        "project_id": "child",
        "trace_id": "4" * 32,
        "span_id": "5" * 16,
    }

    class Runtime(FakeAdapter):
        async def stream(self, handle):
            if mode != "no_root":
                run_id = current_run_event_authority().run_id
                handle.native_ref["execution_receipt"] = {
                    "schema_version": "ksadk.execution.receipt/v2",
                    "root_run_id": "unrelated" if mode == "wrong_run" else run_id,
                    "root_trace_ref": {
                        k: actual_root[k] for k in ("source_id", "project_id", "trace_id")
                    },
                    "root_span_id": actual_root["span_id"],
                }
            async for event in super().stream(handle):
                yield event

    class Runner(_EchoRunner):
        detection_result = SimpleNamespace(name="child")

        async def stream(self, input_data):
            if mode == "failed":
                raise RuntimeError("scripted provider failure")
            async for item in super().stream(input_data):
                yield item

    if mode in {"valid", "failed"}:
        provider, exported = TracerProvider(), InMemorySpanExporter()
        provider.add_span_processor(SimpleSpanProcessor(exported))
        monkeypatch.setattr(
            runtime_observability, "_get_conversation_tracer", lambda: provider.get_tracer("test")
        )
        delivery = SimpleNamespace(
            source_id="source",
            project_id="child",
            capture=False,
            store=EvidenceStore(tmp_path / "child-evidence.sqlite"),
        )
        monkeypatch.setattr(multi_agent_evidence, "start_evidence_delivery", lambda: delivery)
        runtime = ADKRuntimeAdapter(Runner())
    else:
        runtime = Runtime()
    stack = await kernel_stack(adapter=runtime, sessions=(session,))
    await stack.store.ensure_schema()
    lease = await stack.lease(session)
    worker = AgentKernelWorker(
        stack.store, adapter_factory=lambda: runtime, session_events=stack.events
    )

    class Server:
        async def submit_inbound_message(self, *, message, **kwargs):
            # Current Server admits the immutable Message without forwarding params.metadata.
            assert message == msg
            cmd = command(session_id=session).model_copy(
                update={"source": ControlSource(kind="a2a", ref="gateway")}
            )
            receipt = await stack.kernel.submit(
                cmd, permit=stack.permit("enqueue", session_id=session)
            )
            await worker.run_once(AGENT, lease)
            return InboundKernelSubmission(session, "ar-target", receipt)

    def adapter():
        return ManagedKernelA2ATaskAdapter(
            runtime,
            control_plane=Server(),
            session_events=SimpleNamespace(
                subscribe=stack.events.subscribe, load_run=open_kernel_store(stack.events).load_run
            ),
            resume_state_store=SQLiteA2AResumeStateStore(tmp_path / "resume.sqlite"),
        )

    context = SimpleNamespace(
        task_id="remote-task",
        context_id="ctx",
        current_task=None,
        call_context=SimpleNamespace(tenant="tenant", state={"a2a_identity": ingress}),
    )
    first = adapter()
    accepted = await first.start_task(task_id=context.task_id, context=context, input_data=None)
    events = [event.event_type async for event in first.stream_task(accepted)]
    assert ("run.failed" if mode == "failed" else "run.completed") in events
    # A new ingress process knows only its durable task handle and the shared Kernel store.
    second = adapter()
    context.current_task = SimpleNamespace(id=context.task_id, context_id=context.context_id)
    restored = await second._restore_handle_from_store(context.task_id, context)
    context.call_context.state["a2a_identity"] = replace(ingress, verified_request_body=None)
    status = await second.terminal_evidence_metadata(restored, context)
    if mode not in {"valid", "failed"}:
        assert status == {}
        return
    (root,) = [span for span in exported.get_finished_spans() if span.parent is None]
    actual_root = {
        "source_id": "source",
        "project_id": "child",
        "trace_id": format(root.context.trace_id, "032x"),
        "span_id": format(root.context.span_id, "016x"),
    }
    expected = {
        "run_id": restored.run_id,
        "session_id": session,
        "agent": {"agent_id": target, "version_id": "version"},
        "root_span": actual_root,
    }
    monkeypatch.setenv("KSADK_EVIDENCE_PROJECT_ID", "project")
    assert (
        verify_child_receipt(status[RECEIPT_KEY], parent, agent_id=target, message_id="msg1")
        == expected
    )
    monkeypatch.setenv("KSADK_EVIDENCE_PROJECT_ID", "child")
    # A different enqueue or session cannot supply proof, even with a genuine signed request.
    restored.native_ref["_ksadk_kernel_delegation"]["command_id"] = "another"
    assert await second.terminal_evidence_metadata(restored, context) == {}
