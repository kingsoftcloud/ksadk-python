"""Public plan snapshots and interaction waits never finish the containing run."""

from ksadk.conversations.projector import project_conversation_item
from ksadk.events.canonical import SourceRef
from ksadk.events.canonical import ItemUpdated, RunInterrupted
from ksadk.events.content import TextContent


def test_plan_text_replacement_is_not_appended():
    event = ItemUpdated(
        schema_version=2,
        event_id="edit",
        run_id="run",
        scope_id="scope",
        seq=2,
        timestamp=2.0,
        source=SourceRef(framework="codex", metadata={"native_item_kind": "plan"}),
        item_id="item",
        item_kind="data",
        op="replace",
        update=TextContent(part_id="p", text="Updated"),
    )
    item = project_conversation_item(event)
    assert item.operation == "replace"
    assert item.payload == {"text": "Updated"}


def test_approval_wait_is_not_a_terminal_interruption():
    interrupt = RunInterrupted(
        schema_version=2,
        event_id="wait",
        run_id="run",
        scope_id="scope",
        seq=2,
        timestamp=2.0,
        source=SourceRef(framework="langgraph"),
        status="interrupted",
        interaction_id="approval",
    )
    waiting = project_conversation_item(interrupt)
    assert waiting.payload["status"] == "waiting_input"
    assert (waiting.lifecycle, waiting.operation) == ("pending", "replace")
    stopped = project_conversation_item(interrupt.model_copy(update={"interaction_id": None}))
    assert stopped.payload["status"] == "interrupted"
    assert (stopped.lifecycle, stopped.operation) == ("completed", "completed")
