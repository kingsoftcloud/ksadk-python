"""Check the executed task, its writes, and its follow-up on a real checkpoint store."""

from types import SimpleNamespace

import pytest
import pytest_asyncio
from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver
from langgraph.graph import END, START, MessagesState, StateGraph
from langgraph.types import Command, interrupt

from ksadk.interaction.langgraph_observer import collect_native_waits
from ksadk.runners.langgraph_runner import LangGraphRunner
from ksadk.runtime.adapter import ResumePayload, ResumeTarget, RunHandle
from ksadk.runtime.framework_adapters import LangGraphRuntimeAdapter


@pytest_asyncio.fixture
async def runtime(tmp_path):
    runner = LangGraphRunner(SimpleNamespace(), str(tmp_path))
    async with AsyncSqliteSaver.from_conn_string(str(tmp_path / "graph.sqlite")) as saver:
        try:
            yield runner, saver, await runner._get_session_config("session")
        finally:
            await runner.close()


def build_graph(runtime, *nodes, depth=1):
    runner, saver, _ = runtime
    graph = StateGraph(MessagesState)
    previous = START
    for node in nodes:
        graph.add_node(node.__name__, node)
        graph.add_edge(previous, node.__name__)
        previous = node.__name__
    graph.add_edge(previous, END)
    for _ in range(depth):
        child = graph.compile()
        graph = StateGraph(MessagesState)
        graph.add_node("child", child)
        graph.add_edge(START, "child")
        graph.add_edge("child", END)
    runner._agent = graph.compile(checkpointer=saver)
    return runner._agent


async def resume(runner, snapshot, answer, *, mode="canonical"):
    ref = dict(snapshot.config["configurable"])
    ref.pop("checkpoint_map", None)
    request = {
        "session_id": "session",
        "run_id": "original",
        "invocation_id": "resume-A",
        "checkpoint_resume": True,
        "framework_ref": {"langgraph": ref},
        "resume_payload_provided": answer is not None,
        "input": answer,
    }
    if mode == "invoke":
        return await runner.invoke({**request, "_ksadk_force_graph_invoke": True})
    if mode == "stream":
        return [chunk async for chunk in runner.stream(request)]
    return [event async for event in runner.stream_canonical_events(request)]


@pytest.mark.asyncio
async def test_second_interrupt_keeps_first_answer(runtime):
    runner, _, config = runtime
    answers = []

    def ask(state):
        first = interrupt("first")
        answers.append(("first", first))
        second = interrupt("second")
        answers.append(("second", second))
        return {"messages": [("assistant", f"{first}-{second}")]}

    graph = build_graph(runtime, ask)
    await graph.ainvoke({"messages": [("user", "go")]}, config)
    await graph.ainvoke(Command(resume="one"), config)
    saved = (await graph.aget_state(config, subgraphs=True)).tasks[0].state
    assert saved.interrupts[0].value == "second"
    answers.clear()
    events = await resume(runner, saved, "two")
    assert answers == [("first", "one"), ("second", "two")], events[-1].event_type
    assert events[-1].event_type == "run.completed"


@pytest.mark.asyncio
@pytest.mark.parametrize(("depth", "answer"), [(1, "ok"), (1, None), (2, "ok"), (2, None)])
async def test_selected_child_skips_completed_node(runtime, depth, answer):
    runner, _, config = runtime
    calls = []
    questions = []
    replies = []

    def prepare(state):
        turn = state["messages"][-1].content
        calls.append(turn)
        return {"messages": [("assistant", f"{turn}-{len(calls)}")]}

    def ask(state):
        question = state["messages"][-1].content
        questions.append(question)
        reply = interrupt(question)
        replies.append((question, reply))
        return {"messages": [("assistant", reply)]}

    graph = build_graph(runtime, prepare, ask, depth=depth)
    await graph.ainvoke({"messages": [("user", "A")]}, config)
    saved = await graph.aget_state(config, subgraphs=True)
    for _ in range(depth):
        saved = saved.tasks[0].state
    assert saved.next == ("ask",)
    assert saved.interrupts[0].value == "A-1"
    await graph.ainvoke({"messages": [("user", "B")]}, config)
    assert questions == ["A-1", "B-2"]
    events = await resume(runner, saved, answer)
    trace = (calls, questions, replies, events[-1].event_type)
    assert calls == ["A", "B"], trace
    assert questions[-1] == "A-1", trace
    if answer is None:
        assert events[-1].event_type == "run.interrupted", trace
    else:
        assert replies == [("A-1", answer)], trace
        assert events[-1].event_type == "run.completed", trace


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["canonical", "stream", "invoke"])
async def test_followup_question_belongs_to_selected_branch(runtime, mode):
    runner, _, config = runtime
    replies = []

    def first(state):
        question = state["messages"][-1].content
        reply = interrupt(question)
        replies.append((question, reply))
        return {"messages": [("assistant", reply)]}

    def again(state):
        question = "again " + state["messages"][-1].content
        reply = interrupt(question, response_schema=str)
        replies.append((question, reply))
        return {"messages": [("assistant", reply)]}

    def last(state):
        question = "last " + state["messages"][-1].content
        reply = interrupt(question)
        replies.append((question, reply))
        return {"messages": [("assistant", reply)]}

    graph = build_graph(runtime, first, again, last)
    await graph.ainvoke({"messages": [("user", "A")]}, config)
    a = await graph.aget_state(config, subgraphs=True)
    saved = a.tasks[0].state
    await graph.ainvoke({"messages": [("user", "B")]}, config)
    b = await graph.aget_state(config)
    events = await resume(runner, saved, "yes", mode=mode)
    assert replies == [("A", "yes")]
    assert (await graph.aget_state(b.config)).interrupts[0].value == "B"
    root_id = a.config["configurable"]["checkpoint_id"]
    if mode == "canonical":
        question = next(e for e in events if e.event_type == "interaction.requested")
        (continuation,) = [e for e in events if e.event_type == "continuation.created"]
        assert question.request.prompt == "again yes"
        assert continuation.ref["checkpoint_id"] == root_id
        assert events[-1].event_type == "run.interrupted"
        assert events[-1].continuation_id == continuation.continuation_id
        assert events[-1].interaction_id == question.interaction_id
    else:
        if mode == "stream":
            question = next(e for e in events if e["type"] == "interrupt")
            assert question["interrupt_info"]["prompt"] == "again yes"
            metadata = next(e for e in events if e["type"] == "checkpoint")["metadata"]
        else:
            metadata = events["metadata"]
        assert metadata["agentengine"]["framework_ref"]["langgraph"]["checkpoint_id"] == root_id

    # A new wait now occupies the same child namespace. Reusing the previous
    # address must not submit an answer to it.
    with pytest.raises(ValueError, match="subgraph checkpoint"):
        await resume(runner, saved, "stale")
    current = (await graph.aget_state(a.config, subgraphs=True)).tasks[0].state
    assert current.interrupts[0].value == "again yes"

    if mode == "canonical":
        adapter = LangGraphRuntimeAdapter(runner)
        handle = RunHandle(
            run_id=question.run_id,
            session_id="session",
            runtime_type="langgraph",
            native_ref=continuation.ref,
        )
        await adapter.attach(handle)
        await adapter.restore_interaction_context(handle, [question], events)

        async def submit(request, answer):
            await adapter.resume(
                handle,
                ResumeTarget(kind="checkpoint_id", id=root_id),
                ResumePayload(kind="hitl_answer", call_id=request.interaction_id, data=answer),
            )
            return [event async for event in adapter.stream(handle)]

        rejected = await submit(question, {"invalid": True})
        assert rejected[-1].interaction_id == question.interaction_id
        following = await submit(question, "ok")
        assert following[-1].event_type == "run.interrupted"
        final = next(e for e in following if e.event_type == "interaction.requested")
        assert final.request.prompt == "last ok"
        completed = await submit(final, "done")
        assert completed[-1].event_type == "run.completed"
        assert replies == [("A", "yes"), ("again yes", "ok"), ("last ok", "done")]
        assert not handle.native_ref["native_waits"]
        assert (await graph.aget_state(b.config)).interrupts[0].value == "B"


@pytest.mark.asyncio
async def test_saved_root_does_not_reopen_an_answered_wait(runtime):
    _, _, config = runtime

    def ask(state):
        return {"messages": [("assistant", interrupt("question"))]}

    graph = build_graph(runtime, ask, depth=0)
    await graph.ainvoke({"messages": [("user", "go")]}, config)
    waiting = await graph.aget_state(config)
    assert collect_native_waits(waiting)
    await graph.ainvoke(Command(resume="done"), config)
    saved = await graph.aget_state(waiting.config)
    assert saved.interrupts
    assert not collect_native_waits(saved)


@pytest.mark.asyncio
@pytest.mark.parametrize("target", ["root", "child"])
async def test_resuming_wait_does_not_repeat_finished_parallel_task(runtime, target):
    runner, saver, config = runtime
    calls = []

    def tool(state):
        calls.append(state["messages"][-1].content)
        return {}

    def ask(state):
        return {"messages": [("assistant", interrupt(state["messages"][-1].content))]}

    child = StateGraph(MessagesState)
    child.add_node("ask", ask)
    child.add_edge(START, "ask")
    parent = StateGraph(MessagesState)
    parent.add_node("child", child.compile())
    parent.add_node("tool", tool)
    parent.add_edge(START, "child")
    parent.add_edge(START, "tool")
    graph = runner._agent = parent.compile(checkpointer=saver)
    await graph.ainvoke({"messages": [("user", "A")]}, config)
    root = await graph.aget_state(config, subgraphs=True)
    saved = (
        root
        if target == "root"
        else next(task.state for task in root.tasks if task.name == "child")
    )
    await graph.ainvoke({"messages": [("user", "B")]}, config)
    events = await resume(runner, saved, "yes")
    assert events[-1].event_type == "run.completed"
    assert calls == ["A", "B"]
