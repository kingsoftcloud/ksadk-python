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


def test_only_initial_empty_model_part_is_a_streaming_placeholder():
    reply = ReplyText()
    meta = {"channel": "messages", "namespace": []}
    assert reply.append(item("started", phase="final_answer", metadata=meta)) == ""
    assert reply.append(item("updated", op="replace", metadata=meta, update=part(""))) == ""
    assert reply.append(item("updated", op="append", metadata=meta, update=part("A"))) == "A"
    assert reply.append(item("updated", op="replace", metadata=meta, update=part(""))) == ""
    assert reply.append(item("updated", op="append", metadata=meta, update=part("draft"))) == ""
    assert reply.append(item(snapshot={"parts": [part("AB")]})) == "B"
    for channel in ("custom", "updates"):
        reply = ReplyText()
        meta = {"channel": channel}
        assert reply.append(item("updated", op="replace", metadata=meta, update=part(""))) == ""
        assert reply.append(item("updated", op="append", metadata=meta, update=part("draft"))) == ""
        assert reply.append(item(snapshot={"parts": [part("answer")]})) == "answer"


def test_only_failed_messages_with_visible_chunks_are_marked_interrupted():
    reply = ReplyText()
    error = {"code": "test", "source": "langgraph", "scope_id": "scope", "message": "private-error"}
    assert reply.append(item("failed", item_id="empty", error=error)) == ""
    assert reply.append(item("updated", op="append", update=part("partial"))) == "partial"
    assert reply.append(item("failed", error=error)) == "\n\n[Response interrupted.]"
    assert reply.append(item("failed", error=error)) == ""
    assert reply.append(item(item_id="new", snapshot={"parts": [part("answer")]})) == "\n\nanswer"


def terminal(refs, **fields):
    envelope = item()
    payload = {
        key: value
        for key, value in envelope.payload.items()
        if key not in {"item_id", "item_kind", "snapshot"}
    }
    payload.update(event_type="run.completed", status="completed", output_refs=refs, **fields)
    return envelope.model_copy(update={"event_type": "run.completed", "payload": payload})


def test_only_an_explicit_child_reference_can_release_a_completed_public_snapshot():
    reply = ReplyText()
    child = {"scope_id": "nested", "parent_scope_id": "root", "metadata": {"namespace": ["step"]}}
    ref = {"scope_id": "nested", "item_id": "item"}
    assert reply.append(item("started", phase="final_answer", **child)) == ""
    assert reply.append(item("updated", op="append", update=part("draft"), **child)) == ""
    assert reply.append(item(snapshot={"parts": [part("ok"), part("tail", "b")]}, **child)) == ""
    assert reply.append(terminal([])) == ""
    assert reply.append(terminal([{**ref, "item_id": "other"}])) == ""
    assert reply.append(terminal([ref], run_id="foreign")) == ""
    assert reply.append(terminal([ref]).model_copy(update={"session_id": "other"})) == ""
    assert reply.append(terminal([ref], parent_scope_id="nested")) == ""
    assert reply.append(terminal([ref, {**ref, "scope_id": "unknown"}])) == ""
    assert reply.append(terminal([ref])) == "oktail"
    assert reply.append(terminal([ref])) == ""


@pytest.mark.parametrize("variant", ["internal", "commentary", "partial", "orphan", "lost-scope"])
def test_child_reference_alone_cannot_override_visibility_or_lifecycle(variant):
    reply = ReplyText()
    child = {"scope_id": "nested", "parent_scope_id": "root", "metadata": {"namespace": ["step"]}}
    if variant != "orphan":
        phase = "commentary" if variant == "commentary" else "final_answer"
        start_fields = {**child, "metadata": {**child["metadata"]}}
        if variant == "internal":
            start_fields["metadata"]["visibility"] = "internal"
        start = item("started", phase=phase, **start_fields)
        assert reply.append(start) == ""
    if variant != "partial":
        if variant == "lost-scope":
            child = {"scope_id": "nested"}
        assert reply.append(item(**child)) == ""
    assert reply.append(terminal([{"scope_id": "nested", "item_id": "item"}])) == ""


def execution(event="started", *, call="private-id", metadata=None, **fields):
    return item(
        event,
        item_kind="tool_result",
        source={
            "framework": "langgraph",
            "native_item_id": call,
            "metadata": {"channel": "tools", "tool_name": "save", **(metadata or {})},
        },
        **fields,
    )


def test_tool_outcomes_match_an_execution_even_when_the_provider_reuses_call_ids():
    pytest.importorskip("acp")
    from ksadk.acp.tools import ToolExecutions

    tools = ToolExecutions()
    result = {
        "parts": [
            {
                "content_type": "tool_result",
                "part_id": "part",
                "call_id": "private-id",
                "result": "private-output",
                "is_error": False,
            }
        ]
    }
    started = tools.update(execution())
    assert started.title == "save" and "private" not in started.model_dump_json()
    assert tools.update(execution()) is None
    assert tools.update(execution("completed", scope_id="other", snapshot=result)) is None
    assert tools.update(execution("completed", call="different", snapshot=result)) is None
    assert tools.update(execution("completed", snapshot={"parts": []})) is None
    assert (
        tools.update(execution("completed", metadata={"visibility": "internal"}, snapshot=result))
        is None
    )
    other = tools.update(execution(item_id="other"))
    assert other.tool_call_id != started.tool_call_id
    done = tools.update(execution("completed", snapshot=result))
    assert done.tool_call_id == started.tool_call_id and done.status == "completed"
    assert "private" not in done.model_dump_json()
    assert tools.update(execution("completed", snapshot=result)) is None
    assert tools.update(execution()) is None
    failed = tools.update(
        execution(
            "failed",
            item_id="other",
            error={
                "code": "test",
                "source": "langgraph",
                "scope_id": "scope",
                "message": "private-failure",
            },
        )
    )
    assert failed.tool_call_id == other.tool_call_id and failed.status == "failed"
    assert "private" not in failed.model_dump_json()
    assert not list(tools.finish())


def test_tool_visibility_rejects_graph_messages_child_scopes_and_hidden_executions():
    pytest.importorskip("acp")
    from ksadk.acp.tools import ToolExecutions

    tools = ToolExecutions()
    assert tools.update(item("started", item_kind="tool_call")) is None
    assert tools.update(execution(metadata={"channel": "messages"})) is None
    assert tools.update(execution(parent_scope_id="outer")) is None
    assert tools.update(execution(metadata={"namespace": ["private"]})) is None
    assert tools.update(execution(run_id="other")) is None
    assert tools.update(execution(metadata={"conversation_visibility": "internal"})) is None
    assert tools.update(execution()) is None
    assert not list(tools.finish())
