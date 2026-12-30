"""Coverage claims for the hosted caller, independently of body collection."""

from contextlib import contextmanager
from types import SimpleNamespace

import pytest
from opentelemetry.sdk.trace import TracerProvider

from ksadk.events.run_authority import RunEventAuthority, bind_run_event_authority
from ksadk.observability import multi_agent_evidence as evidence
from ksadk.observability.evidence_store import EvidenceStore
from ksadk.runtime._runner_adapter.evidence import runtime_evidence


@pytest.fixture
def caller(tmp_path, monkeypatch):
    tracer = TracerProvider().get_tracer("coverage")
    delivery = SimpleNamespace(
        source_id="src", project_id="p", capture=None, store=EvidenceStore(tmp_path / "db")
    )
    monkeypatch.setattr(evidence, "start_evidence_delivery", lambda: delivery)
    monkeypatch.setattr(evidence.trace, "get_tracer", lambda *_: tracer)
    monkeypatch.delenv("KSADK_EVIDENCE_EXCLUSIVE_A2A", raising=False)

    @contextmanager
    def start(*, outbound=True, owner="public-run", register=True):
        bootstrap = SimpleNamespace(outbound_enabled=outbound)
        runner = SimpleNamespace(_managed_a2a_bootstrap=bootstrap)
        handle = SimpleNamespace(session_id="s", native_ref={"agent_id": "main"})
        authority = RunEventAuthority(None, session_id="s", run_id=owner, guard=None)
        with (
            bind_run_event_authority(authority),
            tracer.start_as_current_span("main") as span,
            runtime_evidence(handle, "public-run", runner, span) as run,
            run.activate(),
        ):
            if register and outbound:
                authority.register_managed_a2a(bootstrap)
            yield run

    return start


def close(run):
    run.finish("completed")
    events = run.store.events(run.stream_id)
    assert [e["seq"] for e in events] == list(range(1, len(events) + 1))
    assert events[-1]["event_type"] == "run.evidence.closed"
    return events[-1]


@pytest.mark.parametrize(
    "setting,options,expected",
    [
        (None, {}, "complete"),
        ("  ", {}, "complete"),
        ("false", {}, "partial"),
        ("unexpected", {}, "partial"),
        (None, {"outbound": False}, "partial"),
        (None, {"owner": "other"}, "partial"),
        (None, {"register": False}, "partial"),
        ("true", {"outbound": False}, "complete"),
    ],
)
def test_empty_census_requires_managed_ownership_or_override(
    caller, monkeypatch, setting, options, expected
):
    if setting is not None:
        monkeypatch.setenv("KSADK_EVIDENCE_EXCLUSIVE_A2A", setting)
    with caller(**options) as run:
        data = close(run)["data"]
    assert data["local_attempt_count"] == 0 and data["delegation_manifest"] == []
    assert data["coverage"]["delegation"] == expected
    assert data["coverage"]["result_received"] == expected


@pytest.mark.parametrize("status", ["completed", "rejected", "failed", "cancelled", "timed_out"])
def test_missing_reply_is_not_a_missing_attempt(caller, monkeypatch, status):
    monkeypatch.setenv("KSADK_EVIDENCE_EXCLUSIVE_A2A", "true")
    with caller() as run:
        with run.delegation(call_id="one", attempt_id="a", agent_id="child") as call:
            call.received(output_id="id", output="first")
            call.finish("completed")
        with run.delegation(call_id="two", attempt_id="a", agent_id="child") as call:
            call.finish(status)
        closed = close(run)
    levels = closed["data"]["coverage"]
    assert levels["delegation"] == "complete"
    assert levels["result_received"] == ("partial" if status == "completed" else "complete")
    assert any(g["code"] == "result_evidence_incomplete" for g in closed["missing_evidence"]) == (
        status == "completed"
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("lose_one", [False, True])
async def test_managed_output_inventory_is_per_item_even_with_redaction(
    caller, monkeypatch, lose_one
):
    from a2a.types import Artifact, Part

    from ksadk.a2a.invocation_service import A2AInvocationService
    from tests.a2a.test_invocation_service_r85 import Wire, request, service, trigger

    wire = Wire()
    wire.task.artifacts.append(Artifact(artifact_id="second", parts=[Part(text="world")]))
    svc, _, _ = await service(wire)
    original = A2AInvocationService._observe_output

    def project(state, event, observation):
        if lose_one and state.received_outputs:
            return
        original(state, event, observation)

    monkeypatch.setattr(svc, "_observe_output", project)
    with caller() as run:
        run.delivery.capture = False
        _ = [event async for event in svc.invoke(request(), trigger_ref=trigger())]
        closed = close(run)
        replies = [
            e for e in run.store.events(run.stream_id) if e["event_type"] == "a2a.result.received"
        ]
    assert len(replies) == (1 if lose_one else 2)
    assert all(e["data"]["output_ref"]["state"] == "redacted" for e in replies)
    assert closed["data"]["coverage"]["delegation"] == "complete"
    assert closed["data"]["coverage"]["result_received"] == ("partial" if lose_one else "complete")
    assert closed["data"]["coverage"]["child_link"] == "partial"


def test_incomplete_attempt_and_prior_gaps_survive_resume(caller):
    with caller() as run:
        with run.delegation(call_id="c", attempt_id="a", agent_id="child"):
            pass
    with caller() as resumed:
        closed = close(resumed)
    assert closed["data"]["coverage"]["delegation"] == "partial"
    assert closed["data"]["coverage"]["result_received"] == "partial"
    assert any(g["code"] == "attempt_evidence_incomplete" for g in closed["missing_evidence"])


@pytest.mark.asyncio
async def test_direct_space_send_cannot_prove_zero_even_after_resume(caller):
    from unittest.mock import AsyncMock

    from ksadk.a2a.space_client import A2ASpaceClient

    client = SimpleNamespace(_resolve_agent=AsyncMock(side_effect=KeyError("unavailable")))
    with caller():
        with pytest.raises(KeyError):
            await A2ASpaceClient.send_message(client, "unknown", "work")
    with caller() as resumed:
        closed = close(resumed)
    assert closed["data"]["coverage"]["delegation"] == "partial"
    assert any(g["code"] == "untracked_a2a_call" for g in closed["missing_evidence"])


@pytest.mark.asyncio
@pytest.mark.parametrize("tool", ["call_a2a_agent", "list_a2a_agents"])
async def test_tool_request_survives_resume_without_a_delegation_event(caller, tool):
    from ksadk.events.canonical import ItemCompleted, SourceRef
    from ksadk.events.content import ContentSnapshot, ToolCallContent
    from ksadk.runtime._runner_adapter.evidence import observe_runtime_stream

    async def stream():
        yield ItemCompleted(
            schema_version=2,
            event_id="tool",
            seq=1,
            timestamp=1.0,
            run_id="public-run",
            scope_id="root",
            source=SourceRef(framework="adk"),
            item_id="item",
            item_kind="tool_call",
            snapshot=ContentSnapshot(
                parts=(ToolCallContent(part_id="part", call_id="c", name=tool, arguments={}),)
            ),
        )

    with caller() as run:
        handle = SimpleNamespace(native_ref={})
        _ = [
            e async for e in observe_runtime_stream(stream(), handle=handle, run=run, span=run.span)
        ]
    with caller() as resumed:
        closed = close(resumed)
    level = "partial" if tool == "call_a2a_agent" else "complete"
    assert closed["data"]["coverage"]["delegation"] == level


def test_output_ids_checked_after_resume_and_duplicates_are_idempotent(caller):
    with caller() as first:
        with first.delegation(call_id="c", attempt_id="a", agent_id="child") as call:
            first.expect_output(call.ref, "one")
            first.expect_output(call.ref, "one")
            first.expect_output(call.ref, "two")
            call.received(output_id="one", output="same")
    with caller() as resumed:
        with resumed.delegation(call_id="c", attempt_id="a", agent_id="child") as call:
            call.received(output_id="wrong", output="same")
            call.finish("completed")
        data = close(resumed)["data"]
    assert data["local_attempt_count"] == 1
    assert data["coverage"]["delegation"] == "complete"
    assert data["coverage"]["result_received"] == "partial"


def test_unconfirmed_managed_route_cannot_be_upgraded_by_resume(caller):
    with caller(register=False):
        pass
    with caller() as resumed:
        closed = close(resumed)
    assert closed["data"]["coverage"]["delegation"] == "partial"
    assert any(g["code"] == "managed_a2a_unconfirmed" for g in closed["missing_evidence"])
