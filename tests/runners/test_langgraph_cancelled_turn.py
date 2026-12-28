"""New inputs must not give a stopped task back to a model that acts on it."""

import asyncio
import time
from types import SimpleNamespace

import pytest
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.graph import START, MessagesState, StateGraph
from langgraph.prebuilt import tools_condition

from ksadk.conversations.runtime_preparation import build_run_input
from ksadk.events.canonical import RunCanceled, SourceRef
from ksadk.events.canonical_store import runtime_event_to_session_event
from ksadk.runners.langgraph_runner import LangGraphRunner
from ksadk.sessions.in_memory import InMemorySessionService


@pytest.mark.parametrize(
    "stage,saver,hook,replay",
    [
        ("before", False, False, False),
        ("before", True, False, False),
        ("before", True, True, False),
        ("before", False, True, True),
        ("before", True, True, True),
        ("during", True, True, False),
        ("during", True, True, True),
        ("after", True, True, False),
        ("after", True, True, True),
    ],
)
async def test_stopped_turn_is_history_not_a_pending_request(
    tmp_path, monkeypatch, stage, saver, hook, replay
):
    await _check_stopped_turn(tmp_path, monkeypatch, stage, saver, hook, replay)


@pytest.mark.parametrize("stage", ["during", "after"])
@pytest.mark.parametrize(
    "metadata",
    [
        pytest.param({"annotations": []}, id="empty-annotations"),
        pytest.param({"annotations": [], "id": "msg_A"}, id="responses"),
        pytest.param({"index": 0, "id": "msg_A", "phase": "commentary"}, id="stream"),
    ],
)
async def test_stopped_responses_plan_is_not_replayed(tmp_path, monkeypatch, stage, metadata):
    await _check_stopped_turn(
        tmp_path, monkeypatch, stage, saver=True, hook=True, replay=True, metadata=metadata
    )


async def _check_stopped_turn(tmp_path, monkeypatch, stage, saver, hook, replay, metadata=None):
    monkeypatch.setenv("KSADK_LANGGRAPH_AUTO_CHECKPOINT", "0")
    reached = asyncio.Event()
    calls, follow_up = [], []

    async def stop_here():
        reached.set()
        await asyncio.Future()

    async def model(state):
        messages = state["messages"]
        last = messages[-1]
        if isinstance(last, ToolMessage):
            if stage == "after" and not reached.is_set():
                await stop_here()
            return {"messages": [AIMessage(content="done")]}
        if last.content == "C":
            follow_up.extend(messages)
        elif stage == "before":
            await stop_here()
        # A deterministic stand-in for a model treating any visible A as actionable.
        if any(
            (isinstance(m, HumanMessage) and m.content == "A")
            or (isinstance(m, AIMessage) and "unfinished plan for A" in str(m.content))
            for m in messages
        ):
            call = {"id": f"call-{last.content}", "name": "lookup", "args": {}}
            plan = "unfinished plan for A"
            content = [{"type": "text", "text": plan, **(metadata or {})}] if replay else plan
            reply = AIMessage(content=content, tool_calls=[call])
            return {"messages": [reply]}
        return {"messages": [AIMessage(content="ok")]}

    async def tools(state):
        call_id = state["messages"][-1].tool_calls[0]["id"]
        calls.append(call_id)
        if stage == "during" and not reached.is_set():
            await stop_here()
        return {"messages": [ToolMessage(content="receipt", tool_call_id=call_id)]}

    graph = StateGraph(MessagesState)
    graph.add_node("model", model)
    graph.add_node("tools", tools)
    graph.add_edge(START, "model")
    graph.add_conditional_edges("model", tools_condition)
    graph.add_edge("tools", "model")
    detected = SimpleNamespace(type=SimpleNamespace(value="langgraph"))
    runner = LangGraphRunner(detected, str(tmp_path))
    runner._agent = graph.compile(checkpointer=InMemorySaver() if saver else False)
    runner._module = SimpleNamespace()
    if hook:
        runner._module.ksadk_prepare_state = lambda payload, ctx: {
            "messages": [HumanMessage(content=payload["input"])]
        }
    service = InMemorySessionService()
    await service.create_session("agent", "user", session_id="s")

    async def persist(event):
        await service.append_event("s", runtime_event_to_session_event("s", event))

    async def turn(key):
        inputs = ["A", "C"] if key == "C" and replay else [key]
        prepared = await build_run_input(
            agent_id="agent", user_id="user", session_id="s", invocation_id=key,
            messages=[{"role": "user", "content": text} for text in inputs],
            runner=runner, runtime_type="langgraph", session_service_provider=lambda: service,
        )
        async for event in runner.stream_canonical_events({
            "session_id": "s", "invocation_id": key, "input": prepared.user_input,
            "history": prepared.history,
            "langgraph_model_context": prepared.langgraph_model_context,
        }):
            await persist(event)

    active = asyncio.create_task(turn("A"))
    try:
        await asyncio.wait_for(reached.wait(), 5)
    finally:
        active.cancel()
        with pytest.raises(asyncio.CancelledError):
            await active
    # Kernel records the root cancellation after the stream has stopped.
    events = await service.get_events("s")
    root = next(e.content["runtime_event"] for e in events if e.event_type == "run.started")
    await persist(RunCanceled(
        schema_version=2, event_id="stop-A", seq=0, timestamp=time.time(), run_id="A",
        scope_id=root["scope_id"], source=SourceRef(framework="langgraph"),
        status="canceled", reason="user_cancel",
    ))
    before = await service.get_events("s")
    if saver:
        config = await runner._get_session_config("s")
        checkpoint = await runner._agent.checkpointer.aget_tuple(config)
    try:
        await asyncio.wait_for(turn("C"), 5)
    finally:
        await runner.close()
    events = await service.get_events("s")
    assert events[: len(before)] == before
    assert events[-1].event_type == "run.completed"
    if saver:
        original = await runner._agent.checkpointer.aget_tuple(checkpoint.config)
        assert original.checkpoint == checkpoint.checkpoint
    assert calls == ([] if stage == "before" else ["call-A"])
    assert follow_up[-1].content == "C"
    if stage == "before":
        assert [m.content for m in follow_up] == ["C"]
    else:
        index, = [i for i, m in enumerate(follow_up) if isinstance(m, ToolMessage)]
        pair, receipt = follow_up[index - 1 : index + 1]
        assert "unfinished plan for A" not in str(pair.content)
        assert pair.tool_calls[0]["id"] == receipt.tool_call_id == "call-A"
        if stage == "after":
            assert receipt.content == "receipt"
        else:
            assert receipt.additional_kwargs["ksadk_history_recovery"] == {
                "outcome": "unknown", "replayed": False,
            }


def test_root_stop_is_by_invocation_not_text_or_subrun():
    from ksadk.conversations.runtime_preparation import _langgraph_model_context
    from ksadk.runners._langgraph_context import TURN_KEY, effective_history
    from ksadk.sessions.base import SessionEvent

    events, saved = [], []

    def record(turn, kind, **content):
        events.append(SessionEvent(
            seq_id=len(events) + 1, invocation_id=turn, event_type=kind, content=content,
        ))

    for key in ("child", "paused", "lost", "stopped", "repeated"):
        record(key, "user_message", text="same")
        saved.append(HumanMessage(content="same", response_metadata={TURN_KEY: key}))
    record("child", "run.canceled", runtime_event={"parent_scope_id": "parent"})
    record("paused", "run.interrupted")
    record("stopped", "run_status", status="cancelled")
    record("repeated", "run.completed")
    ctx = _langgraph_model_context(events, [], "next")
    keep = ["child", "paused", "lost", "repeated"]
    assert [t["invocation_id"] for t in ctx["turns"]] == keep
    assert [m.response_metadata[TURN_KEY] for m in effective_history(ctx, saved)] == keep
    assert len(saved) == 5


async def test_canceled_instructions_do_not_enter_a_new_summary(monkeypatch):
    from ksadk.conversations.runtime_compaction import compact_conversation_history
    from ksadk.conversations.runtime_preparation import _langgraph_model_context
    from ksadk.sessions.base import SessionEvent

    monkeypatch.setenv("COMPACTION_DISABLE_SEMANTIC", "1")
    service = InMemorySessionService()
    await service.create_session("agent", "user", session_id="s")

    async def record(turn, kind, text):
        await service.append_event("s", SessionEvent(
            session_id="s", invocation_id=turn, event_type=kind, content={"text": text},
        ))

    await record("stop", "user_message", "abandoned-input")
    await record("stop", "assistant_message", "abandoned-plan")
    await record("stop", "tool_call", "lookup")
    await record("stop", "tool_result", "receipt")
    await record("stop", "run.canceled", "")
    before = await service.get_events("s")
    view = _langgraph_model_context(before, [], "next")
    assert "abandoned-" not in str(view["history"])
    assert "receipt" in str(view["history"])
    for i in range(6):
        await record(str(i), "user_message", f"keep-{i}")
        await record(str(i), "assistant_message", "ok")
    summary = await compact_conversation_history(
        session_id="s", author="agent", invocation_id="next", force=True,
        keep_tail_groups=1, session_service_provider=lambda: service,
    )
    assert summary is not None
    assert "abandoned-" not in str(summary)
    assert (await service.get_events("s"))[:len(before)] == before


def test_cancel_keeps_structured_tools_and_provider_blocks_intact():
    from ksadk.runners._langgraph_context import TURN_KEY, effective_history

    call = {"id": "x", "name": "lookup", "args": {"id": 4}, "type": "tool_call"}
    signed = {"type": "text", "text": "provider block", "signature": "fixture"}
    signed_extra = {
        "type": "text", "text": "provider text", "id": "msg_A", "annotations": [],
        "extras": {"signature": "fixture"},
    }
    annotated = {
        "type": "output_text", "text": "more plans", "id": "msg_A", "phase": "commentary",
        "annotations": [{"type": "file_citation", "file_id": "file_fixture", "file_index": 0}],
    }
    blocks = [
        "old plan", {"type": "text", "text": "more plans"}, annotated, signed, signed_extra, call,
    ]
    original = AIMessage(content=blocks, tool_calls=[call])
    saved = [
        HumanMessage(content="A", response_metadata={TURN_KEY: "stop"}),
        original,
        ToolMessage(content="receipt", tool_call_id="x"),
    ]
    ctx = {"uncompacted": True, "canceled_invocations": ["stop"], "invocation_id": "next"}
    _, native, result = effective_history(ctx, saved)
    assert native.content == [signed, signed_extra, call]
    assert native.tool_calls == [call] and result == saved[-1]
    assert original.content == blocks
    assert effective_history({"uncompacted": True}, saved) == saved
