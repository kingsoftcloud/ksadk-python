from types import SimpleNamespace

import pytest
from opentelemetry import trace
from opentelemetry.sdk.trace import TracerProvider

from ksadk.observability import multi_agent_evidence as api
from ksadk.observability.evidence_store import EvidenceStore


@pytest.fixture
def runtime(tmp_path, monkeypatch):
    tracer = TracerProvider().get_tracer("evidence-test")
    delivery = SimpleNamespace(
        source_id="source",
        project_id="project",
        capture=False,
        store=EvidenceStore(tmp_path / "journal"),
    )
    monkeypatch.setattr(api, "start_evidence_delivery", lambda: delivery)
    monkeypatch.setattr(trace, "get_tracer", lambda *_: tracer)
    monkeypatch.setenv("KSADK_EVIDENCE_EXCLUSIVE_A2A", "true")
    return tracer, delivery


def start(span, run_id, parent=None):
    return api.evidence_run(
        span=span, run_id=run_id, agent_id=run_id, session_id=run_id, parent=parent
    )


def test_main_closes_before_late_child_and_unsupported_second_level(runtime):
    tracer, delivery = runtime
    with tracer.start_as_current_span("main") as span, start(span, "main") as root:
        with root.delegation(
            call_id="c", attempt_id="a", agent_id="child", input="private"
        ) as call:
            ctx = call.context
            root.finish("completed", None)
            assert delivery.store.fact(root.stream_id, "finish") is not None
            assert delivery.store.events(root.stream_id)[-1]["event_type"] == "run.finished"
            call.finish("completed")
        assert delivery.store.events(root.stream_id)[-1]["event_type"] == "run.evidence.closed"
        with (
            tracer.start_as_current_span("child") as child_span,
            start(child_span, "child", ctx) as child,
        ):
            assert child.linked and child.receipt == root.receipt
            with child.delegation(
                call_id="deep", attempt_id="d", agent_id="grandchild"
            ) as unsupported:
                assert unsupported is None
            child.finish("completed", "sealed")
    facts = delivery.store.events(child.stream_id)
    assert facts[1]["event_type"] == "a2a.child_run.linked"
    assert (
        facts[1]["data"]["child_run"]["root_span"]["trace_id"]
        == root.receipt["root_trace_ref"]["trace_id"]
    )
    assert facts[-1]["data"]["coverage"]["delegation"] == "partial"
    assert facts[-2]["data"]["output_ref"]["state"] == "redacted"


def test_resume_keeps_original_root_and_reconciles_attempt_without_second_send(runtime):
    tracer, delivery = runtime
    kwargs = {"call_id": "c", "attempt_id": "a", "agent_id": "child", "input": "private"}
    with tracer.start_as_current_span("first") as span, start(span, "main") as first:
        with first.delegation(**kwargs, fresh_message_id="wire1") as attempt:
            original = attempt.context
            attempt.finish("timed_out")
    with tracer.start_as_current_span("resume") as span, start(span, "main") as resumed:
        assert first.receipt == resumed.receipt
        with resumed.delegation(**kwargs) as recovered:
            assert original == recovered.context
            recovered.finish("completed")
        with resumed.delegation(**kwargs, fresh_message_id="wire2") as duplicate:
            assert duplicate is None
        resumed.finish("completed")
    facts = delivery.store.events(first.stream_id)
    terminal = [x["data"]["status"] for x in facts if x["event_type"] == "a2a.delegation.finished"]
    assert terminal == ["timed_out"]
    assert facts[-1]["data"]["coverage"]["delegation"] == "partial"
    assert any(g["code"] == "attempt_identity_reused" for g in facts[-1]["missing_evidence"])
