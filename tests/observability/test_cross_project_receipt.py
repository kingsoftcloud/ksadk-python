from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from types import SimpleNamespace

import pytest
from a2a.types import Task, TaskState
from opentelemetry.context import Context
from opentelemetry.sdk.trace import TracerProvider

from ksadk.a2a.collaboration_evidence import OutboundEvidence
from ksadk.observability import evidence_admission as admission
from ksadk.observability import evidence_transport as transport
from ksadk.observability import multi_agent_evidence as evidence
from ksadk.observability.evidence_store import EvidenceStore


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
