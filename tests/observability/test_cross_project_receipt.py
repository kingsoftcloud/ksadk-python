import json
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager
from copy import deepcopy
from types import SimpleNamespace

import pytest
from a2a.types import Role, Task, TaskState, TaskStatusUpdateEvent
from opentelemetry.context import Context
from opentelemetry.sdk.trace import TracerProvider

from ksadk.a2a.collaboration_evidence import OutboundEvidence
from ksadk.a2a.interaction_wire import approval_metadata
from ksadk.a2a.invocation_types import A2AContinuationRequest, A2AInvocationMessage
from ksadk.a2a.task_adapter import A2ARuntimeTaskAdapter
from ksadk.events.canonical import ApprovalRequest
from ksadk.observability import evidence_admission as admission
from ksadk.observability import evidence_transport as transport
from ksadk.observability import multi_agent_evidence as evidence
from ksadk.observability.evidence_store import EvidenceStore
from tests.a2a.test_invocation_service_r85 import Wire, request, service, trigger


@pytest.fixture
def parties(monkeypatch, tmp_path):
    monkeypatch.setenv("KSADK_EVIDENCE_ENABLED", "true")
    monkeypatch.setenv("KSADK_EVIDENCE_SOURCE_ID", "lf")
    monkeypatch.setenv("KSADK_EVIDENCE_CONTEXT_KEY", "test-only")
    monkeypatch.setenv("KSADK_EVIDENCE_PEER_PROJECTS", '{"main":"parents","child":"children"}')
    provider = TracerProvider()
    tracer = provider.get_tracer("test")
    monkeypatch.setattr(evidence.trace, "get_tracer", lambda _: tracer)
    projects = {
        name: SimpleNamespace(
            source_id="lf", project_id=name, capture=True, store=EvidenceStore(tmp_path / name)
        )
        for name in ("parents", "children")
    }

    def select(project):
        monkeypatch.setenv("KSADK_EVIDENCE_PROJECT_ID", project)
        monkeypatch.setattr(evidence, "start_evidence_delivery", lambda: projects[project])
        return projects[project]

    return select, tracer


def test_signed_child_receipt_projects_actual_root_and_replays_once(parties, monkeypatch):
    select, tracer = parties
    caller = select("parents")
    with tracer.start_as_current_span("parent") as span:
        main = evidence._start(caller, "r-main", "s-main", "main", "v1", span, None)
        with main.delegation(
            call_id="call", attempt_id="a1", agent_id="child", version_id="v2"
        ) as attempt:
            outbound = OutboundEvidence(attempt, "child")
            request = outbound.metadata("m")[transport.CONTEXT_KEY]
            child = select("children")
            binding = admission.verified_binding(
                request, agent_id="child", version_id="v2", message_id="m"
            )
            assert binding, "authorized peer should admit the signed delegation"
            context = admission.child_context(binding, "r-child")
            with tracer.start_as_current_span("actual-child", context=Context()) as actual:
                run = evidence._start(child, "r-child", "s-child", "child", "v2", actual, context)
                assert run.linked
                run.finish(status="completed", output="ok")
                actual_span_id = format(actual.get_span_context().span_id, "016x")
            assert run.receipt["root_run_id"] == "r-child"
            assert child.store.ready_ids(10, "lf", "parents") == []
            handle = SimpleNamespace(
                native_ref={"_ksadk_delegation": binding, "_ksadk_linked_run_id": "r-child"}
            )
            assert not admission.child_receipt_metadata(handle, message_id="wrong-message")
            response = admission.child_receipt_metadata(handle, message_id="m")
            assert response and transport.ROSTER_KEY not in response
            resumed = SimpleNamespace(task_id="task", message=SimpleNamespace(message_id="next"))
            adapter = A2ARuntimeTaskAdapter(None)
            assert adapter.terminal_evidence_metadata(handle, resumed) == response
            select("parents")
            task = Task(id="task")
            task.status.state = TaskState.TASK_STATE_COMPLETED
            task.status.message.metadata.update(response)
            for _ in range(2):
                outbound.observe_status(task, "m")
            links = [
                e
                for e in caller.store.events(main.stream_id)
                if e["event_type"] == "a2a.child_run.linked"
            ]
            assert len(links) == 1
            (link,) = links
            assert link["evidence_span"]["project_id"] == "parents"
            assert link["data"]["child_run"]["root_span"]["project_id"] == "children"
            assert link["data"]["child_run"]["root_span"]["span_id"] == actual_span_id
            assert (
                link["data"]["child_run"]["root_span"]["trace_id"]
                != link["root_trace_ref"]["trace_id"]
            )
            assert link["delegation_ref"] == context["delegation_ref"]
            assert caller.store.ready_ids(10, "lf", "children") == []
            raw = response[transport.RECEIPT_KEY]
            for agent, msg, ctx in [
                ("wrong", "m", context),
                ("child", "x", context),
                (
                    "child",
                    "m",
                    {
                        **context,
                        "delegation_ref": {**context["delegation_ref"], "attempt_id": "a2"},
                    },
                ),
            ]:
                assert not transport.verify_child_receipt(raw, ctx, agent_id=agent, message_id=msg)
            tampered = deepcopy(raw)
            tampered["child_run"]["root_span"]["trace_id"] = "a" * 32
            assert not transport.verify_child_receipt(
                tampered, context, agent_id="child", message_id="m"
            )
            monkeypatch.setenv("KSADK_EVIDENCE_PEER_PROJECTS", '{"child":"elsewhere"}')
            assert not transport.verify_child_receipt(
                raw, context, agent_id="child", message_id="m"
            )
        main.finish(status="completed")
        (item,) = caller.store.events(main.stream_id)[-1]["data"]["delegation_manifest"]
        assert item["child_run_ids"] == ["r-child"] and item["child_enumeration"] == "partial"


@pytest.mark.asyncio
@pytest.mark.parametrize("interaction", ["structured_input", "approval"])
@pytest.mark.parametrize("source", ["stream", "get_task"])
@pytest.mark.parametrize("sign_with_initial", [True, False], ids=["original", "wrong-message"])
async def test_resumed_task_verifies_receipt_against_first_message(
    parties, monkeypatch, interaction, source, sign_with_initial
):
    select, tracer = parties
    initial = request()
    target = initial.spec.target_agent_id
    version = initial.spec.expected_version_id
    monkeypatch.setenv(
        "KSADK_EVIDENCE_PEER_PROJECTS", json.dumps({"main": "parents", target: "children"})
    )
    child = {
        "run_id": "child-run",
        "session_id": "child-session",
        "agent": {"agent_id": target, "version_id": version},
        "root_span": {
            "source_id": "lf",
            "project_id": "children",
            "trace_id": "4" * 32,
            "span_id": "5" * 16,
        },
    }
    bindings = []

    class ResumingWire(Wire):
        @asynccontextmanager
        async def open_prepared_message_stream(self, prepared, message, *, metadata):
            select("children")
            binding = admission.verified_binding(
                metadata[transport.CONTEXT_KEY],
                agent_id=target,
                version_id=version,
                message_id=message.message_id,
            )
            assert binding
            bindings.append(binding)
            if len(bindings) == 2:
                signer = bindings[0] if sign_with_initial else bindings[1]
                receipt = admission.signed_kernel_child_receipt(
                    signer, message_id=signer["message_id"], child_run=child
                )
                assert transport.RECEIPT_KEY in receipt
                terminal = TaskStatusUpdateEvent(
                    task_id=self.task.id, context_id=self.task.context_id, status=self.task.status
                )
                # A terminal stream is always reconciled. Only one path may carry the proof.
                carrier = terminal if source == "stream" else self.task
                carrier.metadata.update(receipt)
                self.events = [terminal]
            select("parents")
            async with super().open_prepared_message_stream(prepared, message) as events:
                yield events

    pending = Task(id="remote-1", context_id="context-1")
    pending.status.state = TaskState.TASK_STATE_INPUT_REQUIRED
    pending.status.message.message_id = "question"
    pending.status.message.role = Role.ROLE_AGENT
    pending.status.message.parts.add(text="Continue?")
    answer = "continue"
    if interaction == "approval":
        approval = ApprovalRequest(kind="tool", detail={"name": "expert", "args": {}})
        pending.status.message.metadata.update(approval_metadata(approval))
        answer = "approve"
    svc, _, wire = await service(ResumingWire(events=[pending]))
    caller = select("parents")
    with (
        tracer.start_as_current_span("main") as span,
        evidence.evidence_run(
            run_id=initial.handle.run_id, session_id="s", agent_id="main", span=span
        ) as run,
    ):
        _ = [event async for event in svc.invoke(initial, trigger_ref=trigger())]
        assert svc.snapshot(initial.handle).status == "input_required"
        assert (await svc.pending_input_request(initial.handle)).interaction_kind == interaction
        followup = A2AContinuationRequest(
            spec=initial.spec,
            handle=svc.handle(initial.scope_id),
            message=A2AInvocationMessage(message_id="followup", text_parts=(answer,)),
            context=initial.context,
            deadline_unix_seconds=initial.deadline_unix_seconds,
            idempotency_token="followup-idem",
        )
        _ = [event async for event in svc.continue_task(followup)]
        assert svc.snapshot(initial.handle).status == "completed"
        run.finish("completed")

    assert [b["message_id"] for b in bindings] == [initial.message.message_id, "followup"]
    assert any(kind == "get" for kind, _ in wire.calls)
    facts = caller.store.events(run.stream_id)
    links = [e for e in facts if e["event_type"] == "a2a.child_run.linked"]
    if not sign_with_initial:
        assert not links
        return
    assert len(links) == 1
    assert links[0]["delegation_ref"] == bindings[0]["envelope"]["context"]["delegation_ref"]
    assert links[0]["data"]["child_run"] == child
    assert facts[-1]["data"]["delegation_manifest"][0]["child_run_ids"] == ["child-run"]


def test_signed_delegation_rejects_different_receiving_project(parties, monkeypatch):
    select, tracer = parties
    caller = select("parents")
    with tracer.start_as_current_span("main") as span:
        main = evidence._start(caller, "r", "s", "main", None, span, None)
        with main.delegation(call_id="call", attempt_id="1", agent_id="child") as attempt:
            envelope = attempt.signed_context(message_id="m")
            select("children")
            assert admission.verified_binding(
                envelope, agent_id="child", version_id=None, message_id="m"
            )
            monkeypatch.setenv("KSADK_EVIDENCE_PROJECT_ID", "wrong-local-project")
            assert (
                admission.verified_binding(
                    envelope, agent_id="child", version_id=None, message_id="m"
                )
                is None
            )


def test_admitted_delegate_after_resume_can_point_to_another_local_trace(parties):
    select, tracer = parties
    parent = select("parents")
    with tracer.start_span("first business root") as first:
        evidence._start(parent, "run", "session", "main", None, first, None)
    with tracer.start_span("resumed root") as resumed:
        main = evidence._start(parent, "run", "session", "main", None, resumed, None)
        with main.delegation(call_id="later-call", attempt_id="a1", agent_id="child") as attempt:
            assert (
                attempt.context["root_trace_ref"]["trace_id"]
                != attempt.context["delegation_span"]["trace_id"]
            )
            envelope = attempt.signed_context(message_id="resume-message")
            select("children")
            assert (
                admission.verified_binding(
                    envelope, agent_id="child", version_id=None, message_id="resume-message"
                )
                is not None
            )


def test_several_kernel_child_receipts_use_one_immutable_fact_each(parties):
    select, tracer = parties
    caller = select("parents")
    with tracer.start_span("caller") as span:
        main = evidence._start(caller, "parent", "s", "main", None, span, None)
        with main.delegation(
            call_id="call", attempt_id="attempt", agent_id="child", version_id="v"
        ) as attempt:
            envelope = attempt.signed_context(message_id="msg")
            select("children")
            binding = admission.verified_binding(
                envelope, agent_id="child", version_id="v", message_id="msg"
            )

            def receipt(actual_run, actual_span):
                otel = actual_span.get_span_context()
                child = {
                    "run_id": actual_run,
                    "agent": {"agent_id": "child", "version_id": "v"},
                    "session_id": "session",
                    "root_span": {
                        "source_id": "lf",
                        "project_id": "children",
                        "trace_id": format(otel.trace_id, "032x"),
                        "span_id": format(otel.span_id, "016x"),
                    },
                }
                return admission.signed_kernel_child_receipt(
                    binding, message_id="msg", child_run=child
                )[transport.RECEIPT_KEY]

            with tracer.start_span("a") as first, tracer.start_span("b") as second:
                a, b = receipt("child-a", first), receipt("child-b", second)
                conflicting = receipt("child-a", second)
            select("parents")

            def append(signed):
                return caller.store.append_child_receipt(
                    main.stream_id,
                    signed,
                    context=attempt.context,
                    agent_id="child",
                    message_id="msg",
                )

            with ThreadPoolExecutor(4) as pool:
                refs = list(pool.map(append, [a, b, a, b]))
            assert len({ref["event_id"] for ref in refs}) == 2
            with pytest.raises(ValueError, match="conflict"):
                append(conflicting)
            with pytest.raises(ValueError, match="sealed enumeration omits"):
                caller.store.record_children(
                    main.stream_id, attempt.ref, ["child-a"], status="complete"
                )
            attempt.seal_children(["child-a", "child-b"])
        main.finish(status="completed")
        (item,) = caller.store.events(main.stream_id)[-1]["data"]["delegation_manifest"]
        assert item["child_run_ids"] == ["child-a", "child-b"]
        assert item["child_enumeration"] == "complete"


def test_cross_project_roster_without_a_root_is_partial_link_coverage(parties, monkeypatch):
    select, tracer = parties
    monkeypatch.setenv("KSADK_EVIDENCE_EXCLUSIVE_A2A", "true")
    parent = select("parents")
    with tracer.start_span("main") as span:
        main = evidence._start(parent, "main-r", "s", "main", None, span, None)
        with main.delegation(call_id="call", attempt_id="a", agent_id="child") as attempt:
            select("children")
            roster = transport.sign_child_roster(
                attempt.context, ["r"], agent_id="child", message_id="m"
            )
            select("parents")
            task = Task(id="task")
            task.status.state = TaskState.TASK_STATE_COMPLETED
            task.metadata.update({transport.ROSTER_KEY: roster})
            OutboundEvidence(attempt, "child").observe_status(task, "m")
        main.finish(status="completed")
    closed = parent.store.events(main.stream_id)[-1]
    assert closed["data"]["delegation_manifest"][0]["child_enumeration"] == "complete"
    assert closed["data"]["coverage"]["child_link"] == "partial"
    assert "peer_child_receipt_missing" in {gap["code"] for gap in closed["missing_evidence"]}
