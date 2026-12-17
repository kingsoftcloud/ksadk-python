"""Exercise ResumeRun with a compiled LangGraph and durable SQLite checkpoints."""

from types import SimpleNamespace

import httpx
import pytest
import pytest_asyncio
from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver
from langgraph.graph import END, START, MessagesState, StateGraph
from langgraph.types import interrupt

from ksadk.conversations.runtime import append_run_checkpoint_event
from ksadk.runners.langgraph_runner import LangGraphRunner
from ksadk.runtime.adapter import RunHandle
from ksadk.runtime.conversation_execution import iter_runtime_conversation_events
from tests.test_server_session_app import _ExplicitRuntimeAppFixture

AGENT = "demo-agent"
SESSION = "resume-test"
USER = "user-1"


@pytest_asyncio.fixture
async def runtime(tmp_path):
    app = _ExplicitRuntimeAppFixture()
    service = app.resolve_session_service()
    await service.create_session(agent_id=AGENT, user_id=USER, session_id=SESSION)
    detection = SimpleNamespace(name=AGENT, type=SimpleNamespace(value="langgraph"))
    runner = LangGraphRunner(detection, str(tmp_path))
    runner._ksadk_runtime_loaded = True
    transport = httpx.ASGITransport(app=app.app)
    async with (
        AsyncSqliteSaver.from_conn_string(str(tmp_path / "graph.sqlite")) as saver,
        httpx.AsyncClient(transport=transport, base_url="http://ksadk.local") as client,
    ):
        try:
            yield app, runner, saver, client
        finally:
            await runner.close()


async def save_checkpoint(app, run_id, ref):
    await append_run_checkpoint_event(
        session_id=SESSION,
        author=AGENT,
        run_id=run_id,
        checkpoint_id="public-A",
        framework="langgraph",
        framework_ref={"langgraph": ref},
        invocation_id=run_id,
        session_service_provider=app.resolve_session_service,
        metadata={"backend": "sqlite", "scope": "pod_local", "durable": True, "is_resumable": True},
    )


async def resume(client, run_id, checkpoint_id="public-A", **options):
    response = await client.post(
        "/agentengine/api/v1/ResumeRun",
        json={
            "AgentId": AGENT,
            "SessionId": SESSION,
            "RunId": run_id,
            "CheckpointId": checkpoint_id,
            "ResumeAttemptId": "resume-A",
            "Stream": False,
            **options,
        },
    )
    assert response.status_code == 200, response.text
    assert response.json()["Data"]["status"] == "completed"


@pytest.mark.asyncio
@pytest.mark.parametrize("target", ["root", "child"])
async def test_instruction_reaches_selected_snapshot(runtime, target):
    app, runner, saver, client = runtime
    answers = []

    def ask(state):
        question = state["messages"][-1].content
        answer = interrupt(question)
        answers.append((question, answer))
        return {"messages": [("assistant", answer)]}

    child = StateGraph(MessagesState)
    child.add_node("ask", ask)
    child.add_edge(START, "ask")
    child.add_edge("ask", END)
    parent = StateGraph(MessagesState)
    parent.add_node("child", child.compile())
    parent.add_edge(START, "child")
    parent.add_edge("child", END)
    graph = runner._agent = parent.compile(checkpointer=saver)
    app.set_runner(runner, loaded=True)
    config = await runner._get_session_config(SESSION)

    await graph.ainvoke({"messages": [("user", "A")]}, config)
    first = await graph.aget_state(config, subgraphs=True)
    selected = first if target == "root" else first.tasks[0].state
    ref = dict(selected.config["configurable"])
    # The public projection only persists the native address, not the parent map.
    ref.pop("checkpoint_map", None)
    if target == "root":
        ref.pop("checkpoint_ns", None)

    await graph.ainvoke({"messages": [("user", "B")]}, config)
    latest = await graph.aget_state(config, subgraphs=True)
    current = latest.tasks[0].state.config["configurable"]
    saved = await graph.aget_state({"configurable": ref})
    assert saved.interrupts[0].value == "A"
    assert latest.interrupts[0].value == "B"

    state = app.app.state.runtime
    handle = RunHandle(
        run_id="original",
        session_id=SESSION,
        runtime_type="langgraph",
        native_ref={
            **current,
            "agent_id": AGENT,
            "user_id": USER,
            "known_checkpoint_ids": [ref["checkpoint_id"], current["checkpoint_id"]],
        },
    )
    await state.executor.attach(state.launch_context, handle)
    await save_checkpoint(app, "original", ref)
    await resume(
        client, "original", ResumeInstructionEnabled=True, ResumeInstruction="answer-for-A"
    )
    assert answers == [("A", "answer-for-A")]
    assert (await graph.aget_state(latest.config)).interrupts[0].value == "B"
    final = await graph.aget_state(config)
    assert [message.content for message in final.values["messages"]] == ["A", "answer-for-A"]


@pytest.mark.asyncio
async def test_resume_without_instruction_can_persist_events(runtime):
    app, runner, saver, client = runtime
    builder = StateGraph(MessagesState)
    builder.add_node("one", lambda state: {"messages": [("assistant", "ready")]})
    builder.add_node("two", lambda state: {"messages": [("assistant", "done")]})
    builder.add_edge(START, "one")
    builder.add_edge("one", "two")
    builder.add_edge("two", END)
    graph = runner._agent = builder.compile(checkpointer=saver)
    app.set_runner(runner, loaded=True)
    response = await client.post(
        "/agentengine/api/v1/RunAgent",
        json={
            "AgentId": AGENT,
            "UserId": USER,
            "SessionId": SESSION,
            "Messages": [{"role": "user", "content": "go"}],
            "Stream": False,
        },
    )
    assert response.status_code == 200, response.text
    assert response.json()["Data"]["status"] == "completed"
    service = app.resolve_session_service()
    events = await service.get_events(SESSION)
    original = next(e.invocation_id for e in events if e.event_type == "run.started")
    config = await runner._get_session_config(SESSION)
    steps = [s async for s in graph.aget_state_history(config) if s.next == ("two",)]
    await save_checkpoint(app, original, steps[0].config["configurable"])
    await resume(client, original)
    history = await service.get_events(SESSION)
    assert [e.invocation_id for e in history if e.event_type == "run.completed"] == [
        original,
        "resume-A",
    ]
    assert len({e.id for e in history}) == len(history)


@pytest.mark.asyncio
async def test_live_wait_uses_resume_invocation(runtime):
    app, runner, saver, client = runtime
    builder = StateGraph(MessagesState)
    builder.add_node("ask", lambda state: {"messages": [("assistant", interrupt("question"))]})
    builder.add_edge(START, "ask")
    builder.add_edge("ask", END)
    runner._agent = builder.compile(checkpointer=saver)
    app.set_runner(runner, loaded=True)
    state = app.app.state.runtime
    events = [
        event
        async for event in iter_runtime_conversation_events(
            executor=state.executor,
            launch_context=state.launch_context,
            agent_id=AGENT,
            user_id=USER,
            session_id=SESSION,
            model=None,
            messages=[{"role": "user", "content": "go"}],
            invocation_id="original",
            session_service_provider=app.resolve_session_service,
        )
    ]
    assert events[-1].event_type == "run.interrupted"
    saved = next(e for e in events if e.event_type == "continuation.created")
    assert saved.continuation_id != saved.ref["checkpoint_id"]
    await resume(
        client,
        "original",
        saved.continuation_id,
        ResumeInstructionEnabled=True,
        ResumeInstruction="answer",
    )
    history = await app.resolve_session_service().get_events(SESSION)
    assert [e.invocation_id for e in history if e.event_type == "run_resume"] == ["resume-A"]
    assert [e.invocation_id for e in history if e.event_type == "run.completed"] == ["resume-A"]


async def start_wait(app, runner, client):
    app.set_runner(runner, loaded=True)
    response = await client.post(
        "/agentengine/api/v1/RunAgent",
        json={
            "AgentId": AGENT,
            "UserId": USER,
            "SessionId": SESSION,
            "Messages": [{"role": "user", "content": "go"}],
            "Stream": True,
        },
    )
    assert "event: response.incomplete" in response.text
    return await latest_wait(app)


async def latest_wait(app):
    events = await app.resolve_session_service().get_events(SESSION)
    continuation = next(
        e.content["runtime_event"]
        for e in reversed(events)
        if e.event_type == "continuation.created"
    )
    return {"RunId": continuation["run_id"], "CheckpointId": continuation["continuation_id"]}


async def reply(client, wait, attempt, answer, stream):
    return await client.post(
        "/agentengine/api/v1/ResumeRun",
        json={
            "AgentId": AGENT,
            "SessionId": SESSION,
            **wait,
            "Stream": stream,
            "ResumeAttemptId": attempt,
            "ResumeInstructionEnabled": True,
            "ResumeInstruction": answer,
        },
    )


@pytest.mark.parametrize("stream", [True, False])
async def test_consumed_wait_never_repeats_a_write(runtime, stream):
    app, runner, saver, client = runtime
    writes = []

    def approve(state):
        return {"messages": [("assistant", interrupt("approve?"))]}

    def commit(state):
        if state["messages"][-1].content == "yes":
            writes.append("created")
        return {"messages": [("assistant", "done")]}

    graph = StateGraph(MessagesState)
    graph.add_sequence([approve, commit])
    graph.add_edge(START, "approve")
    runner._agent = graph.compile(checkpointer=saver)
    wait = await start_wait(app, runner, client)
    first = await reply(client, wait, "one", "yes", stream)
    assert first.status_code == 200 and writes == ["created"]
    retry = await reply(client, wait, "one", "yes", stream)
    assert retry.json()["Data"]["AlreadyProcessed"]
    # Discard in-process deduplication, keep the session log and native saver.
    app.set_runner(runner, loaded=True)
    stale = await reply(client, wait, "two", "no", stream)
    assert writes == ["created"]
    assert stale.status_code == 409


@pytest.mark.parametrize("stream", [True, False])
@pytest.mark.parametrize("same_node", [False, True])
async def test_resume_run_can_answer_the_followup_after_reattach(runtime, stream, same_node):
    app, runner, saver, client = runtime
    answers = []

    def first(state):
        one = interrupt("first")
        if same_node:
            answers.append((one, interrupt("second")))
        return {"messages": [("assistant", one)]}

    def second(state):
        answers.append((state["messages"][-1].content, interrupt("second")))
        return {"messages": [("assistant", "finished")]}

    graph = StateGraph(MessagesState)
    graph.add_node("first", first)
    graph.add_edge(START, "first")
    if not same_node:
        graph.add_node("second", second)
        graph.add_edge("first", "second")
    runner._agent = graph.compile(checkpointer=saver)
    initial = await start_wait(app, runner, client)
    pending = await reply(client, initial, "one", "answer-1", stream)
    assert pending.status_code == 200
    followup = await latest_wait(app)
    assert followup["RunId"] == "one" and followup != initial
    if stream:
        assert "event: response.incomplete" in pending.text
    else:
        data = pending.json()["Data"]
        assert data["status"] == "incomplete"
        info = data["incomplete_details"]["ksadk_interrupt"]
        assert info["continuation_id"] == followup["CheckpointId"]
        assert info["run_id"] == followup["RunId"]
        assert info["interaction_id"] and "thread_id" not in info
    app.set_runner(runner, loaded=True)
    completed = await reply(client, followup, "two", "answer-2", stream)
    assert completed.status_code == 200
    if stream:
        assert "event: response.completed" in completed.text
    else:
        assert completed.json()["Data"]["status"] == "completed"
    assert answers == [("answer-1", "answer-2")]


@pytest.mark.parametrize("stream", [True, False])
async def test_invalid_instruction_reissues_a_correctable_wait(runtime, stream):
    from typing import Literal

    app, runner, saver, client = runtime
    accepted = []

    def ask(state):
        answer = interrupt("pick", response_schema=Literal["yes", "no"])
        accepted.append(answer)
        return {"messages": [("assistant", answer)]}

    graph = StateGraph(MessagesState)
    graph.add_node("ask", ask)
    graph.add_edge(START, "ask")
    runner._agent = graph.compile(checkpointer=saver)
    first = await start_wait(app, runner, client)
    rejected = await reply(client, first, "invalid", "maybe", stream)
    assert not accepted
    if stream:
        assert "event: response.incomplete" in rejected.text
    else:
        assert rejected.json()["Data"]["status"] == "incomplete"
    current = await latest_wait(app)
    assert current["RunId"] == "invalid"
    corrected = await reply(client, current, "correction", "yes", stream)
    assert corrected.status_code == 200
    assert accepted == ["yes"]


async def test_nonstream_claim_excludes_racing_stream_before_audit(runtime, monkeypatch):
    import asyncio

    from ksadk.server.routes import control

    app, runner, saver, client = runtime
    writes = []

    def approve(state):
        writes.append(interrupt("confirm"))
        return {"messages": [("assistant", "done")]}

    graph = StateGraph(MessagesState)
    graph.add_node("approve", approve)
    graph.add_edge(START, "approve")
    runner._agent = graph.compile(checkpointer=saver)
    wait = await start_wait(app, runner, client)
    entered, release = asyncio.Event(), asyncio.Event()
    invoke = control.invoke_runtime_conversation_once

    async def paused(**kwargs):
        entered.set()
        await release.wait()
        return await invoke(**kwargs)

    monkeypatch.setattr(control, "invoke_runtime_conversation_once", paused)
    first = asyncio.create_task(reply(client, wait, "one", "yes", False))
    try:
        await asyncio.wait_for(entered.wait(), 5)
        second = await reply(client, wait, "two", "no", True)
    finally:
        release.set()
        result = await first
    assert result.status_code == 200
    assert second.status_code == 409
    assert writes == ["yes"]
    assert not app.app.state.runtime.stream_registry.active_resume_invocation_by_key
