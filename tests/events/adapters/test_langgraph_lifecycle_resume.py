"""A LangGraph interrupt preserves the task namespace across interaction turns."""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.graph import END, START, MessagesState, StateGraph
from langgraph.types import interrupt

from ksadk.events.adapters.langgraph import (
    LangGraphAdapterContext,
    LangGraphEventAdapter,
    LangGraphMappingError,
)
from ksadk.events.canonical import dump_runtime_event, parse_runtime_event
from ksadk.events.reducer import StreamConformanceError, StreamReducer
from ksadk.runners.langgraph_runner import LangGraphRunner


def _map(*states, epoch=None, offset=0):
    adapter = LangGraphEventAdapter()
    context = LangGraphAdapterContext(
        run_id="r", graph_run_id="g", initial_seq=offset + 1, publication_epoch=epoch
    )
    events = []
    for seq, state in enumerate(states, offset + 1):
        raw = {
            "type": "event",
            "method": "lifecycle",
            "seq": seq,
            "params": {
                "namespace": [],
                "timestamp": 1000 + seq,
                "data": {"event": state, "namespace": ["child:task"]},
            },
        }
        events.extend(adapter.map_protocol_event(raw, context))
    return events


@pytest.mark.parametrize("terminal", ["completed", "failed", "drained", "interrupted"])
def test_lifecycle_identity_is_stable_per_turn_and_paired_with_terminal(terminal):
    before = _map("started", "interrupted", epoch="before")
    after = _map("started", terminal, epoch="resume", offset=10)
    assert before[1].scope_id == after[1].scope_id
    assert before[1].item_id != after[1].item_id == after[-1].item_id
    assert after == _map("started", terminal, epoch="resume", offset=10)
    reducer = StreamReducer()
    for event in before + after:
        reducer.apply(event)
    assert len(reducer.snapshot().items) == 2


def test_repeated_lifecycles_in_one_stream_are_distinct_but_cannot_overlap():
    events = _map("started", "interrupted", "started", "completed")
    assert events[1].item_id == events[2].item_id
    assert events[4].item_id == events[-1].item_id != events[1].item_id
    with pytest.raises(LangGraphMappingError) as error:
        _map("started", "started")
    assert error.value.code == "lifecycle_already_started"


def test_legacy_interrupted_history_replays_without_rewriting_stored_events():
    # Two fresh adapters without epochs reproduce the v0.9.0 scope-only ID.
    events = _map("started", "interrupted") + _map("started", "completed", offset=10)
    assert events[1].item_id == events[4].item_id == "item_4300b7cde4c638fc0b0e0207"
    original = [dump_runtime_event(event) for event in events]
    reducer = StreamReducer()
    for raw in original:
        event = parse_runtime_event(raw)
        reducer.preview(event)
        reducer.apply(event)
        assert dump_runtime_event(event) == raw
    (latest,) = reducer.snapshot().items
    assert latest.status == "completed"
    assert latest.parts[0].data["event"] == "completed"


@pytest.mark.parametrize("case", ["open", "completed", "wrong_channel", "wrong_target", "modern"])
def test_non_resume_duplicates_still_fail(case):
    epoch = "same-epoch" if case == "modern" else None
    states = ["started"]
    if case != "open":
        states.append("completed" if case == "completed" else "interrupted")
    reducer = StreamReducer()
    for event in _map(*states, epoch=epoch):
        reducer.apply(event)
    start = _map("started", epoch=epoch, offset=10)[1]
    if case == "wrong_channel":
        start.source.metadata["channel"] = "tools"
    if case == "wrong_target":
        start.source.metadata["target_namespace"] = ["other:task"]
    with pytest.raises(StreamConformanceError) as error:
        reducer.apply(start)
    assert error.value.code == "item_already_started"


async def test_native_runner_resumes_same_subgraph_in_a_new_epoch(tmp_path):
    def approve(state):
        interrupt("Confirm?")
        return {"messages": []}

    def graph(node):
        builder = StateGraph(MessagesState)
        builder.add_node("child", node)
        builder.add_edge(START, "child")
        builder.add_edge("child", END)
        return builder

    runner = LangGraphRunner(
        SimpleNamespace(entry_point="agent.py", agent_variable="graph"), str(tmp_path)
    )
    runner.prepare_runtime_capabilities = AsyncMock()
    runner._agent = graph(graph(approve).compile()).compile(checkpointer=InMemorySaver())
    request = {"run_id": "r", "session_id": "thread", "input": "start"}
    try:
        first = [event async for event in runner.stream_canonical_events(request)]
        assert first[-1].event_type == "run.interrupted"
        ref = next(event.ref for event in first if event.event_type == "continuation.created")
        resume = {
            **request,
            "input": "yes",
            "checkpoint_resume": True,
            "framework_ref": {"langgraph": ref},
            "resume_payload_provided": True,
        }
        second = [event async for event in runner.stream_canonical_events(resume)]
        assert second[-1].event_type == "run.completed"
        before, after = [
            event
            for event in first + second
            if event.event_type == "item.started"
            and event.source.metadata.get("channel") == "lifecycle"
        ]
        assert before.scope_id == after.scope_id
        assert before.item_id != after.item_id
    finally:
        await runner.close()
