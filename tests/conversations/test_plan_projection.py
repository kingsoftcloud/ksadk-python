"""Public plan snapshots and interaction waits never finish the containing run."""

from ksadk.conversations.projector import project_conversation_item
from ksadk.events.adapters.codex import CodexAdapterContext, CodexEventAdapter
from ksadk.events.canonical import ItemUpdated, RunInterrupted
from ksadk.events.content import TextContent


def _notification(steps):
    return CodexEventAdapter().map_protocol_message(
        {
            "method": "turn/plan/updated",
            "params": {
                "threadId": "thread",
                "turnId": "turn",
                "plan": steps,
                "extra": "opaque",
            },
        },
        CodexAdapterContext(run_id="run"),
        native_cursor="plan:1",
        timestamp=1.0,
    )


def test_plan_notification_projects_only_typed_public_steps():
    started, finished = _notification(
        [
            {"step": "Read", "status": "completed", "extra": "opaque"},
            {"step": "Check", "status": "inProgress"},
            {"step": "Write", "status": "pending"},
        ]
    )
    assert project_conversation_item(started).payload == {"text": ""}
    plan = project_conversation_item(finished)
    assert plan.kind == "plan"
    assert plan.payload_schema_ref == "conversation.item.plan/v1"
    assert plan.payload == {
        "text": "",
        "steps": [
            {"step": "Read", "status": "completed"},
            {"step": "Check", "status": "inProgress"},
            {"step": "Write", "status": "pending"},
        ],
    }
    assert finished.snapshot.parts[0].data["extra"] == "opaque"


def test_plan_clear_is_distinct_from_invalid_plan():
    assert project_conversation_item(_notification([])[1]).payload.get("steps") == []
    for malformed in (["opaque"], [{"step": "private", "status": []}], {"step": "opaque"}):
        assert project_conversation_item(_notification(malformed)[1]).payload == {"text": ""}


def test_plan_text_replacement_is_not_appended():
    started, _ = _notification([])
    event = ItemUpdated(
        schema_version=2,
        event_id="edit",
        run_id="run",
        scope_id="scope",
        seq=2,
        timestamp=2.0,
        source=started.source.model_copy(update={"metadata": {"native_item_kind": "plan"}}),
        item_id="item",
        item_kind="data",
        op="replace",
        update=TextContent(part_id="p", text="Updated"),
    )
    item = project_conversation_item(event)
    assert item.operation == "replace"
    assert item.payload == {"text": "Updated"}


def test_approval_wait_is_not_a_terminal_interruption():
    started, _ = _notification([])
    interrupt = RunInterrupted(
        schema_version=2,
        event_id="wait",
        run_id="run",
        scope_id="scope",
        seq=2,
        timestamp=2.0,
        source=started.source,
        status="interrupted",
        interaction_id="approval",
    )
    waiting = project_conversation_item(interrupt)
    assert waiting.payload["status"] == "waiting_input"
    assert (waiting.lifecycle, waiting.operation) == ("pending", "replace")
    stopped = project_conversation_item(interrupt.model_copy(update={"interaction_id": None}))
    assert stopped.payload["status"] == "interrupted"
    assert (stopped.lifecycle, stopped.operation) == ("completed", "completed")
