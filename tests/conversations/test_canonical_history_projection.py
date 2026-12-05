from __future__ import annotations

from ksadk.conversations.compaction_prompt import build_compaction_prompt_messages
from ksadk.conversations.context import (
    project_model_messages,
    project_responses_history,
)
from ksadk.events.canonical import ItemCompleted, SourceRef
from ksadk.events.canonical_store import runtime_event_to_session_event
from ksadk.events.content import ContentSnapshot, TextContent
from ksadk.sessions.base import SessionEvent


def _completed_message(*, event_id: str, item_id: str, seq: int, text: str):
    event = ItemCompleted(
        schema_version=2,
        event_id=event_id,
        seq=seq,
        timestamp=1_788_000_000.0 + seq,
        run_id="run-1",
        scope_id="scope-1",
        source=SourceRef(framework="ksadk"),
        item_id=item_id,
        item_kind="message",
        snapshot=ContentSnapshot(
            parts=(TextContent(part_id=f"{item_id}-text", text=text),)
        ),
    )
    return runtime_event_to_session_event("session-1", event)


def test_canonical_completed_messages_project_as_assistant_by_identity() -> None:
    first = _completed_message(
        event_id="completed-1",
        item_id="message-1",
        seq=1,
        text="same answer",
    )
    second = _completed_message(
        event_id="completed-2",
        item_id="message-2",
        seq=2,
        text="same answer",
    )

    # A replay of the same canonical fact must be idempotent, while a distinct
    # item with identical author/text remains a distinct assistant message.
    events = [first, first, second]

    assert project_model_messages(events, assistant_role="assistant") == [
        {"role": "assistant", "content": "same answer"},
        {"role": "assistant", "content": "same answer"},
    ]
    assert project_responses_history(events) == [
        {
            "role": "assistant",
            "content": [{"type": "input_text", "text": "same answer"}],
        },
        {
            "role": "assistant",
            "content": [{"type": "input_text", "text": "same answer"}],
        },
    ]


def test_legacy_progress_is_visible_in_storage_but_excluded_from_model_inputs() -> None:
    events = [
        SessionEvent(seq_id=1, event_type="user_message", content={"text": "question"}),
        SessionEvent(
            seq_id=2, event_type="progress", author="assistant",
            content={"role": "model", "parts": [{"text": "still working"}]},
        ),
        SessionEvent(seq_id=3, event_type="tool_call", content={"text": "lookup"}),
        SessionEvent(seq_id=4, event_type="tool_result", content={"text": "result"}),
        # Older message rows without an explicit type still use the role fallback.
        SessionEvent(seq_id=5, author="assistant", content={"text": "answer"}),
    ]
    transcript = [events[0], *events[2:]]
    assert project_model_messages(events) == project_model_messages(transcript)
    assert project_responses_history(events) == project_responses_history(transcript)
    summary_prompt = build_compaction_prompt_messages(
        previous_summary="", groups_to_compact=[events], pinned_state={}, model_metadata=None,
    )
    assert "still working" not in summary_prompt[-1]["content"]
    assert "answer" in summary_prompt[-1]["content"]
    assert events[1].content["parts"] == [{"text": "still working"}]
