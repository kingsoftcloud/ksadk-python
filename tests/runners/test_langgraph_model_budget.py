"""Model-only compaction must not change durable tool receipts or user content."""

import os
from contextlib import AsyncExitStack
from types import SimpleNamespace
from uuid import uuid4

import pytest
from langchain.agents import create_agent
from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import AIMessage, HumanMessage, SystemMessage, ToolMessage
from langchain_core.outputs import ChatGeneration, ChatResult
from langchain_core.tools import tool
from langgraph.graph import START, MessagesState, StateGraph
from langgraph.prebuilt import ToolNode, tools_condition
from pydantic import Field

from ksadk.runners._langgraph_model_budget import _SCOPE, _project, _tokens, install_model_budget
from ksadk.runners.langgraph_runner import LangGraphRunner


class LoopModel(BaseChatModel):
    seen: list = Field(default_factory=list)

    @property
    def _llm_type(self):
        return "budget-test"

    def bind_tools(self, tools, **kwargs):
        return self

    def _generate(self, messages, stop=None, run_manager=None, **kwargs):
        self.seen.append(messages)
        assert any(m.content == "latest user" for m in messages)
        assert _tokens(messages) < 16000
        n = len(self.seen)
        message = (
            AIMessage(content="done")
            if n > 6
            else AIMessage(
                content="", tool_calls=[{"name": "lookup", "id": f"call-{n}", "args": {"index": n}}]
            )
        )
        return ChatResult(generations=[ChatGeneration(message=message)])


@pytest.mark.parametrize("kind", ["create_agent", "state_graph"])
@pytest.mark.parametrize("backend", ["off", "sqlite", "postgres"])
@pytest.mark.parametrize("entry", ["invoke", "stream", "canonical"])
async def test_loop_projection_keeps_raw_checkpoints(tmp_path, monkeypatch, kind, backend, entry):
    monkeypatch.setenv("COMPACTION_DISABLE_SEMANTIC", "1")
    monkeypatch.setenv("KSADK_LANGGRAPH_AUTO_CHECKPOINT", "0")
    executions = []

    @tool
    def lookup(index: int) -> str:
        """Read a long document."""
        executions.append(index)
        return f"receipt-{index}:" + "资料" * 6000

    model = LoopModel()
    async with AsyncExitStack() as stack:
        saver = False
        if backend == "sqlite":
            from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver

            saver = await stack.enter_async_context(
                AsyncSqliteSaver.from_conn_string(str(tmp_path / "graph.sqlite"))
            )
        elif backend == "postgres":
            if not os.getenv("KSADK_TEST_FRAMEWORK_DSN"):
                pytest.skip("real PostgreSQL DSN required")
            from ksadk.harness.engine.postgres_checkpointer import create_bounded_postgres_saver

            saver, pool = await create_bounded_postgres_saver(
                os.environ["KSADK_TEST_FRAMEWORK_DSN"]
            )
            stack.push_async_callback(pool.close)
        if kind == "create_agent":
            graph = create_agent(model, [lookup], checkpointer=saver)
        else:
            builder = StateGraph(MessagesState)

            def chat(state):
                return {"messages": [model.invoke(state["messages"])]}

            builder.add_node("agent", chat)
            builder.add_node("tools", ToolNode([lookup]))
            builder.add_edge(START, "agent")
            builder.add_conditional_edges("agent", tools_condition)
            builder.add_edge("tools", "agent")
            graph = builder.compile(checkpointer=saver)
        runner = LangGraphRunner(SimpleNamespace(), str(tmp_path))
        runner._agent = graph
        session = uuid4().hex
        payload = {
            "session_id": session,
            "invocation_id": uuid4().hex,
            "input": "latest user",
            "model_metadata": {"context_window_tokens": 20000, "max_output_tokens": 2000},
        }
        if entry == "invoke":
            result = await runner.invoke({**payload, "_ksadk_force_graph_invoke": True})
            assert result["output"] == "done"
        elif entry == "stream":
            async for _ in runner.stream(payload):
                pass
        else:
            async for _ in runner.stream_canonical_events(payload):
                pass
        assert executions == list(range(1, 7))
        assert len(model.seen) == 7
        assert any("Earlier conversation summary:" in str(m.content) for m in model.seen[-1])
        if saver:
            config = await runner._get_session_config(session)
            state = await graph.aget_state(config)
            receipts = [m for m in state.values["messages"] if isinstance(m, ToolMessage)]
            assert len(receipts) == 6
            assert all(len(m.content) > 12000 for m in receipts)
            if backend == "postgres":
                await saver.adelete_thread(config["configurable"]["thread_id"])
    assert _SCOPE.get() is None


async def test_pending_calls_and_multimodal_user_are_never_cut(monkeypatch):
    monkeypatch.setenv("COMPACTION_DISABLE_SEMANTIC", "1")
    messages = [
        SystemMessage(content="policy"),
        HumanMessage(
            content=[{"type": "image_url", "image_url": {"url": "data:image/png;base64,AAAA"}}]
        ),
        AIMessage(
            content="", tool_calls=[{"id": "pending", "name": "lookup", "args": {"x": "a" * 10000}}]
        ),
    ]
    token = _SCOPE.set(({"context_window_tokens": 2000, "max_output_tokens": 200}, None))
    try:
        assert await _project(messages, {}) is messages
    finally:
        _SCOPE.reset(token)


async def test_tool_summaries_remain_on_each_side_of_a_retained_user_turn(monkeypatch):
    monkeypatch.setenv("COMPACTION_DISABLE_SEMANTIC", "1")
    between = HumanMessage(content="Review the first lookup, then fetch the second")
    messages = [SystemMessage(content="Policy")]
    for key in ("lookup-before", "lookup-after"):
        if key == "lookup-after":
            messages.append(between)
        messages.extend([
            AIMessage(content="", tool_calls=[{"id": key, "name": "lookup", "args": {}}]),
            ToolMessage(content="资料" * 12000, tool_call_id=key),
        ])
    originals = [m.model_dump() for m in messages]
    token = _SCOPE.set(({"context_window_tokens": 12000, "max_output_tokens": 1000}, None))
    try:
        projected = await _project(messages, {})
    finally:
        _SCOPE.reset(token)
    assert len(projected) == 4
    assert projected[0] is messages[0]
    assert projected[2] is between
    assert "lookup-before" in projected[1].content and "lookup-after" not in projected[1].content
    assert "lookup-after" in projected[3].content and "lookup-before" not in projected[3].content
    assert [m.model_dump() for m in messages] == originals


@pytest.mark.parametrize("method", ["invoke", "ainvoke", "stream", "astream"])
async def test_all_model_boundaries_and_scope_cleanup(monkeypatch, method):
    monkeypatch.setenv("COMPACTION_DISABLE_SEMANTIC", "1")
    install_model_budget()
    model = LoopModel()
    messages = [
        HumanMessage(content="latest user"),
        AIMessage(content="", tool_calls=[{"id": "old", "name": "lookup", "args": {}}]),
        ToolMessage(content="资料" * 12000, tool_call_id="old"),
    ]
    originals = [m.model_dump() for m in messages]
    token = _SCOPE.set(({"context_window_tokens": 20000, "max_output_tokens": 2000}, None))
    try:
        if method == "invoke":
            model.invoke(messages)
        elif method == "ainvoke":
            await model.ainvoke(messages)
        elif method == "stream":
            list(model.stream(messages))
        else:
            _ = [chunk async for chunk in model.astream(messages)]
    finally:
        _SCOPE.reset(token)
    assert [m.model_dump() for m in messages] == originals
    assert len(model.seen) == 1
    assert any("Earlier conversation summary:" in str(m.content) for m in model.seen[0])
    assert await _project(messages, {}) is messages


async def test_semantic_summary_and_oversized_summary_are_bounded(monkeypatch):
    import ksadk.runners._langgraph_model_budget as boundary
    from ksadk.conversations.semantic_summary import CompactionSummaryResult

    summaries = []

    async def summarize(**kwargs):
        summaries.append(kwargs)
        return CompactionSummaryResult(
            summary_text="important evidence " * 10000, summary_strategy="semantic"
        )

    monkeypatch.setattr(boundary, "summarize_compaction", summarize)
    messages = [
        HumanMessage(content="latest user"),
        AIMessage(content="", tool_calls=[{"id": "one", "name": "lookup", "args": {}}]),
        ToolMessage(content="资料" * 20000, tool_call_id="one"),
    ]
    token = _SCOPE.set(({"context_window_tokens": 20000, "max_output_tokens": 2000}, None))
    try:
        projected = await _project(messages, {})
    finally:
        _SCOPE.reset(token)
    assert len(summaries) == 1
    assert projected[0] is messages[0]
    assert _tokens(projected) < 16000
    assert "important evidence" in projected[1].content
    assert len(messages[-1].content) == 40000


class StrictLimitModel(LoopModel):
    attempts: int = 0

    def _generate(self, messages, stop=None, run_manager=None, **kwargs):
        self.attempts += 1
        if _tokens(messages) > 16000:
            raise RuntimeError("maximum context length exceeded")
        return super()._generate(messages, stop, run_manager, **kwargs)


@pytest.mark.parametrize("method", ["invoke", "ainvoke", "stream", "astream"])
async def test_inaccurate_metadata_retries_only_model(monkeypatch, method):
    monkeypatch.setenv("COMPACTION_DISABLE_SEMANTIC", "1")
    install_model_budget()
    model = StrictLimitModel()
    messages = [
        HumanMessage(content="latest user"),
        AIMessage(content="", tool_calls=[{"id": "one", "name": "lookup", "args": {}}]),
        ToolMessage(content="资料" * 12000, tool_call_id="one"),
    ]
    token = _SCOPE.set(({"context_window_tokens": 200000, "max_output_tokens": 2000}, None))
    try:
        if method == "invoke":
            model.invoke(messages)
        elif method == "ainvoke":
            await model.ainvoke(messages)
        elif method == "stream":
            list(model.stream(messages))
        else:
            _ = [chunk async for chunk in model.astream(messages)]
    finally:
        _SCOPE.reset(token)
    assert model.attempts == 2
    assert len(messages[-1].content) == 24000


async def test_uncompressible_user_input_preserves_existing_history_recovery():
    install_model_budget()
    model = StrictLimitModel()
    token = _SCOPE.set(({"context_window_tokens": 200000, "max_output_tokens": 2000}, None))
    try:
        with pytest.raises(RuntimeError) as error:
            await model.ainvoke([HumanMessage(content="资料" * 12000)])
        assert not getattr(error.value, "ksadk_model_boundary_failure", False)
        assert model.attempts == 2
    finally:
        _SCOPE.reset(token)


async def test_partial_stream_is_never_retried():
    from langchain_core.messages import AIMessageChunk
    from langchain_core.outputs import ChatGenerationChunk

    class PartialModel(LoopModel):
        attempts: int = 0

        def _stream(self, messages, stop=None, run_manager=None, **kwargs):
            self.attempts += 1
            yield ChatGenerationChunk(message=AIMessageChunk(content="partial"))
            raise RuntimeError("maximum context length exceeded")

    install_model_budget()
    model = PartialModel()
    token = _SCOPE.set(({"context_window_tokens": 20000, "max_output_tokens": 2000}, None))
    received = []
    try:
        with pytest.raises(RuntimeError) as error:
            async for chunk in model.astream([HumanMessage(content="latest user")]):
                received.append(chunk.content)
        assert error.value.ksadk_model_boundary_failure
    finally:
        _SCOPE.reset(token)
    assert received == ["partial"]
    assert model.attempts == 1


async def test_exhausted_model_recovery_blocks_tool_reexecution(monkeypatch):
    monkeypatch.setenv("COMPACTION_DISABLE_SEMANTIC", "1")

    class RejectModel(LoopModel):
        def _generate(self, messages, stop=None, run_manager=None, **kwargs):
            raise RuntimeError("maximum context length exceeded")

    install_model_budget()
    token = _SCOPE.set(({"context_window_tokens": 20000, "max_output_tokens": 2000}, None))
    try:
        with pytest.raises(RuntimeError) as error:
            await RejectModel().ainvoke(
                [
                    HumanMessage(content="latest user"),
                    AIMessage(content="", tool_calls=[{"id": "one", "name": "lookup", "args": {}}]),
                    ToolMessage(content="original result", tool_call_id="one"),
                ]
            )
        assert error.value.ksadk_model_boundary_failure is True
    finally:
        _SCOPE.reset(token)


@pytest.mark.parametrize("method", ["invoke", "ainvoke"])
async def test_implicit_streaming_never_replays_partial_output(method):
    from langchain_core.messages import AIMessageChunk
    from langchain_core.outputs import ChatGenerationChunk

    class ImplicitStream(LoopModel):
        attempts: int = 0
        streaming: bool = True

        def _stream(self, messages, stop=None, run_manager=None, **kwargs):
            self.attempts += 1
            yield ChatGenerationChunk(message=AIMessageChunk(content="already delivered"))
            raise RuntimeError("maximum context length exceeded")

    install_model_budget()
    model = ImplicitStream(streaming=True)
    token = _SCOPE.set(({"context_window_tokens": 20000, "max_output_tokens": 2000}, None))
    try:
        with pytest.raises(RuntimeError) as error:
            if method == "invoke":
                model.invoke([HumanMessage(content="latest user")])
            else:
                await model.ainvoke([HumanMessage(content="latest user")])
        assert error.value.ksadk_model_boundary_failure
        assert model.attempts == 1
    finally:
        _SCOPE.reset(token)


async def test_stream_scope_does_not_escape_to_consumer():
    from ksadk.runners._langgraph_model_budget import model_budget_scope

    closed = []

    @model_budget_scope
    async def events(self, payload):
        try:
            assert _SCOPE.get() is not None
            yield 1
            assert _SCOPE.get() is not None
            yield 2
        finally:
            assert _SCOPE.get() is not None
            closed.append(True)

    stream = events(None, {})
    assert await anext(stream) == 1
    assert _SCOPE.get() is None
    assert await anext(stream) == 2
    assert _SCOPE.get() is None
    await stream.aclose()
    assert closed == [True]
    assert _SCOPE.get() is None


async def test_projection_preserves_recent_result_and_completed_receipts(monkeypatch):
    import ksadk.runners._langgraph_model_budget as boundary
    from ksadk.conversations.semantic_summary import CompactionSummaryResult

    async def summarize(**kwargs):
        return CompactionSummaryResult(summary_text="Older findings.", summary_strategy="semantic")

    monkeypatch.setattr(boundary, "summarize_compaction", summarize)
    latest = ToolMessage(
        content="LATEST_RESULT:" + "x" * 18000, tool_call_id="latest", name="lookup"
    )
    messages = [
        HumanMessage(content="latest user"),
        AIMessage(content="", tool_calls=[{"id": "older", "name": "charge", "args": {}}]),
        ToolMessage(content="old data " * 20000, tool_call_id="older", name="charge"),
        AIMessage(content="", tool_calls=[{"id": "latest", "name": "lookup", "args": {}}]),
        latest,
    ]
    token = _SCOPE.set(({"context_window_tokens": 20000, "max_output_tokens": 2000}, None))
    try:
        projected = await _project(messages, {})
    finally:
        _SCOPE.reset(token)
    assert projected[-1] is latest
    assert "older" in projected[1].content and "charge" in projected[1].content
    assert "already executed" in projected[1].content
    assert len(messages[2].content) == 180000
