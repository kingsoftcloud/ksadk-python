"""A process stop must not replay a potentially executed native tool."""

import asyncio

import pytest
from langgraph.graph import END, START, StateGraph

from ksadk.interaction.langgraph import request_input
from ksadk.kernel.state import RunState
from tests.agui.test_kernel_native_input import body, first_wait, stack, until
from tests.interaction.test_native_confirmation_pipeline import State


async def _timeout_one_waiting_poll(runtime, record, monkeypatch):
    """Fail a scheduler read after the native stream has drained."""
    lookup = runtime.kernel_store.find_active_run
    failed = asyncio.Event()

    async def timeout_once(*args, **kwargs):
        if not failed.is_set() and (
            asyncio.current_task() is runtime._session_tasks.get(record.session_id)
        ):
            failed.set()
            raise TimeoutError("session poll")
        return await lookup(*args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(runtime.kernel_store, "find_active_run", timeout_once)
        async with asyncio.timeout(8):
            await failed.wait()
            while record.session_id not in runtime._session_retry_after:
                await asyncio.sleep(0.01)
            while record.session_id in runtime._session_retry_after:
                await asyncio.sleep(0.01)
    run = await runtime.kernel_store.load_run(record.run_id)
    assert run.state is RunState.WAITING


async def test_poll_timeout_preserves_wait_and_allows_exactly_one_answer(tmp_path, monkeypatch):
    before, tools = [], []
    async with stack(tmp_path, monkeypatch, before, tools) as s:
        record = await first_wait(s)
        await _timeout_one_waiting_poll(s.runtime, record, monkeypatch)
        assert (await s.runtime.kernel_store.get(record.interaction_id)).status == "pending"
        path = "/agentengine/api/v1/SubmitInteraction"
        assert (await s.client.post(path, json=body(record, 0))).status_code == 202

        async def completed():
            return (await s.runtime.kernel_store.load_run(record.run_id)).state is RunState.COMPLETED

        await until(completed)
        assert (await s.client.post(path, json=body(record, 0))).status_code == 200
        assert (await s.runtime.kernel_store.get(record.interaction_id)).status == "resolved"
        assert before == [1] and tools == [0]


async def test_poll_timeout_after_restart_keeps_second_wait_distinct(tmp_path, monkeypatch):
    before, tools = [], []
    path = "/agentengine/api/v1/SubmitInteraction"
    async with stack(tmp_path, monkeypatch, before, tools, sequential=True) as s:
        first = await first_wait(s)
        assert (await s.client.post(path, json=body(first, 7))).status_code == 202

        async def next_wait():
            pending = await s.runtime.kernel_store.list_pending_interactions("local", "thread-1")
            return (
                len(pending) == 1 and pending[0].interaction_id != first.interaction_id
                and s.runtime.worker.execution_for(first.run_id).stream_task.done()
            )

        await until(next_wait)
        second, = await s.runtime.kernel_store.list_pending_interactions("local", "thread-1")

    async with stack(tmp_path, monkeypatch, before, tools, sequential=True) as s:
        async def attached():
            return s.runtime.worker.execution_for(second.run_id) is not None

        await until(attached)
        await _timeout_one_waiting_poll(s.runtime, second, monkeypatch)
        assert before == [1] and not tools
        assert (await s.client.post(path, json=body(second, 9, "second"))).status_code == 202

        async def completed():
            return (await s.runtime.kernel_store.load_run(first.run_id)).state is RunState.COMPLETED

        await until(completed)
        assert tools == [9] and before == [1]


@pytest.mark.parametrize("after_resolution", [False, True])
async def test_shutdown_and_restore_preserve_unknown_consumption_without_start_replay(
    tmp_path,
    monkeypatch,
    after_resolution,
):
    before, tools = [], []
    reached = asyncio.Event()
    release = asyncio.Event()

    def initialize(_):
        before.append(1)
        return {}

    async def wait(_):
        answer = request_input("Choose a value", {"type": ["integer", "null"]})
        tools.append(answer)
        if not after_resolution:
            reached.set()
            await release.wait()
        return {"answer": "done"}

    builder = StateGraph(State)
    builder.add_node("initialize", initialize)
    builder.add_node("wait", wait)
    builder.add_edge(START, "initialize")
    builder.add_edge("initialize", "wait")
    builder.add_edge("wait", END)
    async with stack(tmp_path, monkeypatch, before, tools, graph_builder=builder) as s:
        record = await first_wait(s)
        if after_resolution:
            resolve = s.runtime.kernel_store.resolve

            async def commit_then_pause(*args, **kwargs):
                receipt = await resolve(*args, **kwargs)
                reached.set()
                await release.wait()
                return receipt

            monkeypatch.setattr(s.runtime.kernel_store, "resolve", commit_then_pause)
        response = await s.client.post(
            "/agentengine/api/v1/SubmitInteraction", json=body(record, 0)
        )
        assert response.status_code == 202
        async with asyncio.timeout(8):
            await reached.wait()
        execution = s.runtime.worker.execution_for(record.run_id)
        assert not execution.stream_task.done()
        assert (await s.runtime.kernel_store.load_run(record.run_id)).state is RunState.RUNNING
    assert execution.stream_task.done()
    async with stack(tmp_path, monkeypatch, before, tools, graph_builder=builder) as s:

        async def recovered():
            run = await s.runtime.kernel_store.load_run(record.run_id)
            return run.state is RunState.WAITING and bool(
                run.metadata.get("native_reconciliation_required")
            )

        await until(recovered)
        await _timeout_one_waiting_poll(s.runtime, record, monkeypatch)
        assert before == [1] and tools == [0]
        current = await s.runtime.kernel_store.get(record.interaction_id)
        assert current.status == ("resolved" if after_resolution else "resolving")
        assert current.native_target == record.native_target


@pytest.mark.parametrize(
    "case", ["completed", "wrong_task", "wrong_wait", "new_wait", "later_turn", "missing_resume"]
)
async def test_cancel_after_resume_only_accepts_the_finished_direct_successor(
    tmp_path, case, monkeypatch
):
    from types import SimpleNamespace

    from langgraph.checkpoint.memory import InMemorySaver
    from langgraph.types import Command, interrupt

    from ksadk.runners._langgraph_wait_cancellation import retire_cancelled_wait
    from ksadk.runners.langgraph_runner import LangGraphRunner

    effects = []

    def collect(_):
        value = interrupt("Amount")
        effects.append(value)
        return {"answer": value}

    builder = StateGraph(State)
    builder.add_node("collect", collect)
    builder.add_edge(START, "collect")
    builder.add_edge("collect", "confirm" if case == "new_wait" else END)
    if case == "new_wait":
        builder.add_node("confirm", lambda _: {"answer": interrupt("Confirm")})
        builder.add_edge("confirm", END)
    graph = builder.compile(checkpointer=InMemorySaver())
    runner = LangGraphRunner(SimpleNamespace(), str(tmp_path))
    runner._agent = graph
    config = {"configurable": {"thread_id": "test-cancel-consumed"}}
    try:
        await graph.ainvoke({"messages": []}, config)
        waiting = await graph.aget_state(config)
        task = waiting.tasks[0]
        target = {
            "task_id": "mismatch" if case == "wrong_task" else task.id,
            "call_id": "mismatch" if case == "wrong_wait" else task.interrupts[0].id,
        }
        handle = SimpleNamespace(native_ref={
            **waiting.config["configurable"], "native_waits": {"form": target}
        })
        await graph.ainvoke(Command(resume=0), config)
        if case == "later_turn":
            await graph.ainvoke({"messages": []}, config)
            await graph.ainvoke(Command(resume=1), config)
        before = await graph.aget_state(config)
        if case == "missing_resume":
            read = graph.checkpointer.aget_tuple

            async def without_resume(config):
                saved = await read(config)
                if saved is not None and config["configurable"].get("checkpoint_id"):
                    return saved._replace(pending_writes=[
                        write for write in saved.pending_writes if write[1] != "__resume__"
                    ])
                return saved

            monkeypatch.setattr(graph.checkpointer, "aget_tuple", without_resume)
        if case == "completed":
            await retire_cancelled_wait(runner, handle)
            await retire_cancelled_wait(runner, handle)
        else:
            with pytest.raises(ValueError, match="checkpoint changed"):
                await retire_cancelled_wait(runner, handle)
        assert (await graph.aget_state(config)).config == before.config
        assert effects == ([0, 1] if case == "later_turn" else [0])
    finally:
        await runner.close()


@pytest.mark.parametrize("case", ["interrupted", "later_turn", "failed", "another_wait", "wrong_task", "no_receipt", "live"])
async def test_explicit_cancel_after_tool_effect_before_next_wait(tmp_path, case):
    """Only the cancelled continuation of this precise answer can be retired."""
    from types import SimpleNamespace

    from langgraph.checkpoint.memory import InMemorySaver
    from langgraph.types import Command, interrupt

    from ksadk.runners._langgraph_wait_cancellation import retire_cancelled_wait
    from ksadk.runners.langgraph_runner import LangGraphRunner

    effects = []
    reached = asyncio.Event()

    def collect(_):
        return {"answer": interrupt("Amount")}

    def write(state):
        effects.append(state["answer"])
        return {}

    async def prepare(_):
        if case == "failed":
            raise RuntimeError("external result unknown")
        if case == "another_wait":
            return {"answer": interrupt("Confirm")}
        reached.set()
        await asyncio.Event().wait()

    builder = StateGraph(State)
    builder.add_sequence([collect, write, prepare])
    builder.add_edge(START, "collect")
    builder.add_edge("prepare", END)
    graph = builder.compile(checkpointer=InMemorySaver())
    runner = LangGraphRunner(SimpleNamespace(), str(tmp_path))
    runner._agent = graph
    config = {"configurable": {"thread_id": "test-interrupted-continuation"}}

    async def stop_mid_step():
        reached.clear()
        task = asyncio.create_task(graph.ainvoke(Command(resume="yes"), config))
        async with asyncio.timeout(5):
            await reached.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        # SQLite persists the worker shutdown as an error write. Directly
        # cancelling ainvoke on InMemorySaver can leave no such receipt.
        interrupted = await graph.aget_state(config)
        if case != "no_receipt" and not interrupted.tasks[0].error:
            await graph.checkpointer.aput_writes(
                interrupted.config, [("__error__", "CancelledError()")], interrupted.tasks[0].id
            )

    try:
        await graph.ainvoke({"messages": []}, config)
        wait = await graph.aget_state(config)
        task = wait.tasks[0]
        handle = SimpleNamespace(native_ref={
            **wait.config["configurable"],
            "native_waits": {"form": {
                "task_id": "wrong" if case == "wrong_task" else task.id,
                "call_id": task.interrupts[0].id,
            }},
        })
        if case == "failed":
            with pytest.raises(RuntimeError, match="external result"):
                await graph.ainvoke(Command(resume="yes"), config)
        elif case == "another_wait":
            await graph.ainvoke(Command(resume="yes"), config)
        else:
            await stop_mid_step()
            if case == "later_turn":
                await graph.ainvoke({"messages": []}, config)
                await stop_mid_step()
        before = await graph.aget_state(config)
        if case in ("interrupted", "no_receipt"):
            await retire_cancelled_wait(runner, handle, recovery_hold=True)
            await retire_cancelled_wait(runner, handle, recovery_hold=True)
            assert not (await graph.aget_state(config)).next
            await graph.ainvoke({"messages": []}, config)
            assert (await graph.aget_state(config)).interrupts
        else:
            with pytest.raises(ValueError, match="checkpoint changed"):
                await retire_cancelled_wait(runner, handle, recovery_hold=case != "live")
            assert (await graph.aget_state(config)).config == before.config
        assert effects == ["yes"] * (2 if case == "later_turn" else 1)
    finally:
        await runner.close()
