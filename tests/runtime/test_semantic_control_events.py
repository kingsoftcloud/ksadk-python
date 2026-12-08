import pytest

from ksadk.events.canonical import (
    ApprovalRequest,
    InteractionRequested,
    RunInterrupted,
    RunStarted,
    SourceRef,
)
from ksadk.runtime import conversation_execution


def _events(closed):
    async def generate(**kwargs):
        kwargs["_execution_context"]["session_id"] = "session-1"
        common = {
            "schema_version": 2,
            "timestamp": 1.0,
            "run_id": "run-1",
            "scope_id": "root",
            "source": SourceRef(framework="langgraph"),
        }
        try:
            yield RunStarted(**common, event_id="e1", seq=1, status="running")
            yield InteractionRequested(
                **common,
                event_id="e2",
                seq=2,
                interaction_id="approval-1",
                interaction_kind="approval",
                request=ApprovalRequest(
                    call_id="call-1", kind="tool", detail={"name": "delete_file"}
                ),
            )
            yield RunInterrupted(
                **common,
                event_id="e3",
                seq=3,
                status="interrupted",
                reason="input_required",
                interaction_id="approval-1",
                continuation_id="checkpoint-1",
            )
        finally:
            closed.append(True)

    return generate


@pytest.mark.asyncio
async def test_control_events_are_opt_in_and_carry_public_identity(monkeypatch):
    monkeypatch.setattr(
        conversation_execution, "iter_runtime_conversation_events", _events([])
    )
    projected = [
        event
        async for event in conversation_execution.iter_runtime_conversation_semantic_events(
            _include_control_events=True
        )
    ]

    assert [event["type"] for event in projected] == ["started", "interaction", "interrupt"]
    assert projected[0]["run_id"] == "run-1"
    assert projected[1]["interaction_id"] == "approval-1"
    assert projected[1]["request"]["call_id"] == "call-1"
    assert projected[2]["continuation_id"] == "checkpoint-1"


@pytest.mark.asyncio
async def test_http_default_projection_does_not_emit_immediate_control_event(monkeypatch):
    monkeypatch.setattr(
        conversation_execution, "iter_runtime_conversation_events", _events([])
    )
    projected = [
        event async for event in conversation_execution.iter_runtime_conversation_semantic_events()
    ]
    assert [event["type"] for event in projected] == ["started", "interrupt"]
    assert "run_id" not in projected[0]


@pytest.mark.asyncio
async def test_closing_semantic_projection_also_closes_canonical_source(monkeypatch):
    closed = []
    monkeypatch.setattr(
        conversation_execution, "iter_runtime_conversation_events", _events(closed)
    )
    stream = conversation_execution.iter_runtime_conversation_semantic_events()
    assert (await anext(stream))["type"] == "started"
    await stream.aclose()
    assert closed == [True]
