"""ACP starts from public message events and never echoes graph state."""

from uuid import uuid4

import pytest

from ksadk.acp.text import ReplyText
from ksadk.kernel.contracts import SessionEventEnvelope


def part(text, name="answer"):
    return {"content_type": "text", "part_id": name, "text": text}


def item(kind="completed", *, metadata=None, **fields):
    payload = {
        "schema_version": 2,
        "event_id": str(uuid4()),
        "seq": 2,
        "timestamp": 1.0,
        "event_type": f"item.{kind}",
        "scope_id": "scope",
        "run_id": "run",
        "item_id": "item",
        "item_kind": "message",
        "source": {"framework": "langgraph", "metadata": metadata or {}},
        **fields,
    }
    if kind == "completed":
        payload.setdefault("snapshot", {"parts": [part("hidden")]})
    return SessionEventEnvelope(
        event_id=uuid4(),
        session_id="session",
        seq=2,
        timestamp="2026-01-01T00:00:00Z",
        family="runtime",
        family_version=2,
        run_id="run",
        event_type=f"item.{kind}",
        payload=payload,
    )


def test_disjoint_items_keep_all_public_text_parts_without_repeating_the_streamed_prefix():
    reply = ReplyText()
    delta = item("updated", op="append", update=part("你"))
    assert reply.append(delta) == "你"
    assert reply.append(delta) == ""
    end = item(
        snapshot={
            "parts": [
                part("你好"),
                {"content_type": "data", "part_id": "state", "data": {"internal": True}},
                part(" 🌏", "tail"),
            ]
        }
    )
    assert reply.append(end) == "好 🌏"
    assert reply.append(end) == ""
    assert reply.append(item("updated", op="append", update=part("late"))) == ""
    assert reply.append(item(item_id="another", snapshot={"parts": [part("done")]})) == "\n\ndone"


@pytest.mark.parametrize(
    "fields",
    [
        {"item_kind": "reasoning"},
        {"item_kind": "tool_result"},
        {"metadata": {"conversation_visibility": "hidden"}},
        {"metadata": {"visibility": "internal"}},
        {"metadata": {"native_item_kind": "userMessage"}},
        {"metadata": {"role": "user"}},
        {"metadata": {"namespace": ["nested"]}},
        {"parent_scope_id": "outer"},
        {"run_id": "other"},
    ],
)
def test_private_or_foreign_content_is_not_an_agent_message(fields):
    assert ReplyText().append(item(**fields)) == ""


def test_invisible_item_remains_private_and_replace_streams_commit_only_once():
    reply = ReplyText()
    assert reply.append(item("started", metadata={"visibility": "internal"})) == ""
    assert reply.append(item()) == ""
    for step in range(50):
        assert (
            reply.append(item("updated", item_id="progress", op="replace", update=part(str(step))))
            == ""
        )
    assert reply.append(item("updated", item_id="progress", op="append", update=part("!"))) == ""
    assert reply.append(item(item_id="progress", snapshot={"parts": [part("ready")]})) == "ready"
