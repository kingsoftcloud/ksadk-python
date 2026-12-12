"""Authoritative reasoning snapshots must not replay streamed thinking."""
from types import SimpleNamespace

import pytest

from ksadk.agui._agent_types import _ThreadRun, _WireState
from ksadk.agui.agent import KsadkAGUIAgent
from ksadk.events.canonical import ItemCompleted, ItemSnapshotReplaced, ItemUpdated, SourceRef
from ksadk.events.content import ContentSnapshot, TextContent
from ksadk.runtime import RunHandle


def event(kind, text, *, item="thought", part="part", scope="scope"):
    common = dict(schema_version=2, event_id="event", seq=1, timestamp=1,
                  run_id="run", scope_id=scope, item_id=item, item_kind="reasoning",
                  source=SourceRef(framework="langgraph"))
    content = TextContent(part_id=part, text=text)
    if kind in {"append", "replace"}:
        return ItemUpdated(**common, op=kind, update=content)
    cls = ItemCompleted if kind == "completed" else ItemSnapshotReplaced
    return cls(**common, snapshot=ContentSnapshot(parts=(content,)))


async def project(events):
    agent = KsadkAGUIAgent(name="test", _shared=SimpleNamespace())
    wire = _WireState("session", "run", "assistant", "reasoning")
    run = _ThreadRun(RunHandle(run_id="run", session_id="session", runtime_type="langgraph"))
    result = []
    for item in events:
        result.extend([value async for value in agent._project(item, wire, run)])
    return result, wire


@pytest.mark.parametrize("kind", ["replace", "snapshot", "completed"])
async def test_same_snapshot_is_not_another_reasoning_delta(kind):
    output, wire = await project([event("append", "Plan "), event("append", "carefully"),
                                 event(kind, "Plan carefully"), event("completed", "Plan carefully")])
    assert [e.delta for e in output if e.type == "REASONING_MESSAGE_CONTENT"] == ["Plan ", "carefully"]
    assert wire.reasoning_content == "Plan carefully"
    assert [e.type for e in output].count("REASONING_MESSAGE_START") == 1
    assert [e.type for e in output].count("REASONING_MESSAGE_END") == 1


@pytest.mark.parametrize("kind", ["replace", "snapshot", "completed"])
async def test_snapshot_extension_sends_only_missing_suffix(kind):
    output, wire = await project([event("append", "Plan"), event(kind, "Plan safely"),
                                 event("completed", "Plan safely")])
    assert [e.delta for e in output if e.type == "REASONING_MESSAGE_CONTENT"] == ["Plan", " safely"]
    assert wire.reasoning_content == "Plan safely"


@pytest.mark.parametrize("corrected", ["corrected", "o", ""])
async def test_rewrite_replaces_only_the_reasoning_lane(corrected):
    output, wire = await project([event("append", "old"), event("replace", corrected),
                                 event("append", "!"), event("completed", corrected + "!")])
    snapshots = [e.value for e in output if e.type == "CUSTOM"]
    assert snapshots == [{"version": 1, "threadId": "session", "runId": "run",
                          "messageId": "reasoning", "content": corrected}]
    assert wire.reasoning_content == corrected + "!"
    assert not any(e.type == "MESSAGES_SNAPSHOT" for e in output)


async def test_distinct_items_and_legitimate_repeated_deltas_are_retained():
    output, wire = await project([event("append", "ha"), event("append", "ha"),
                                 event("completed", "haha"),
                                 event("completed", "haha", item="second"),
                                 event("completed", "haha", scope="another")])
    assert [e.delta for e in output if e.type == "REASONING_MESSAGE_CONTENT"] == ["ha", "ha", "haha", "haha"]
    assert wire.reasoning_content == "hahahahahaha"


async def test_empty_reasoning_does_not_create_a_phantom_disclosure():
    output, wire = await project([event("replace", ""), event("completed", "")])
    assert output == [] and wire.reasoning_content == ""
