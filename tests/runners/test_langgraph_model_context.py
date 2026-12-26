"""Native agents consume compacted inputs without SDK-specific state or node code."""

from types import SimpleNamespace

import pytest
from langchain_core.language_models.fake_chat_models import FakeMessagesListChatModel
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver
from langgraph.graph import END, START, MessagesState, StateGraph
from langgraph.types import interrupt

from ksadk.runners.langgraph_runner import LangGraphRunner


def runner(tmp_path, graph, hook=None):
    result = LangGraphRunner(
        SimpleNamespace(type=SimpleNamespace(value="langgraph")), str(tmp_path)
    )
    result._agent = graph
    result._module = SimpleNamespace(ksadk_prepare_state=hook)
    return result


def payload(turn="turn-2"):
    return {
        "session_id": "session",
        "invocation_id": turn,
        "input": "same question",
        "instructions": "current policy",
        "history": [{"role": "user", "content": "obsolete raw history"}],
        "langgraph_model_context": {
            "version": 1,
            "invocation_id": turn,
            "history": [
                {"role": "model", "content": "compressed summary"},
                {"role": "user", "content": "same question"},
                {"role": "model", "content": "last answer"},
            ],
        },
    }


@pytest.fixture(autouse=True)
def environment(monkeypatch):
    monkeypatch.setenv("KSADK_LANGGRAPH_AUTO_CHECKPOINT", "0")


@pytest.mark.parametrize("entry", ["invoke", "stream", "canonical"])
@pytest.mark.parametrize("checkpoint", [False, True])
async def test_native_model_history_replaces_latest_messages_without_mutating_old_checkpoint(
    tmp_path, entry, checkpoint
):
    received = []

    async def chat(state):
        messages = state["messages"]
        received.append(messages)
        model = FakeMessagesListChatModel(responses=[AIMessage(content="done")])
        return {"messages": [await model.ainvoke(messages)]}

    builder = StateGraph(MessagesState)
    builder.add_node("chat", chat)
    builder.add_edge(START, "chat")
    builder.add_edge("chat", END)
    graph = builder.compile(checkpointer=InMemorySaver() if checkpoint else False)
    active = runner(tmp_path, graph)
    config = await active._get_session_config("session")
    if checkpoint:
        await graph.ainvoke({"messages": [HumanMessage(content="obsolete raw history")]}, config)
        old = await graph.aget_state(config)
    received.clear()
    data = payload()
    if entry == "invoke":
        await active.invoke({**data, "_ksadk_force_graph_invoke": True})
    elif entry == "stream":
        _ = [item async for item in active.stream(data)]
    else:
        _ = [item async for item in active.stream_canonical_events(data)]
    assert [m.content for m in received[-1]] == [
        "current policy",
        "compressed summary",
        "same question",
        "last answer",
        "same question",
    ]
    if checkpoint:
        saved = await graph.aget_state(config)
        assert saved.values["messages"][1].content == "compressed summary"
        assert (await graph.aget_state(old.config)).values == old.values
        assert len(saved.values["messages"]) == 6  # effective context + new answer


async def test_sqlite_resume_uses_frozen_projection_and_preserves_tool_pair(tmp_path):
    observed, executions = [], []

    def call(state):
        return {
            "messages": [
                AIMessage(content="", tool_calls=[{"id": "tool-1", "name": "lookup", "args": {}}])
            ]
        }

    def tool(state):
        decision = interrupt("approve")
        executions.append(decision)
        return {"messages": [ToolMessage(content="result", tool_call_id="tool-1")]}

    async def answer(state):
        messages = state["messages"]
        observed.append(messages)
        model = FakeMessagesListChatModel(responses=[AIMessage(content="finished")])
        return {"messages": [await model.ainvoke(messages)]}

    def graph(saver):
        builder = StateGraph(MessagesState)
        for name, node in [("call", call), ("tool", tool), ("answer", answer)]:
            builder.add_node(name, node)
        for a, b in [(START, "call"), ("call", "tool"), ("tool", "answer"), ("answer", END)]:
            builder.add_edge(a, b)
        return builder.compile(checkpointer=saver)

    path = str(tmp_path / "graph.sqlite")
    async with AsyncSqliteSaver.from_conn_string(path) as saver:
        active = runner(tmp_path, graph(saver))
        await active.invoke({**payload(), "_ksadk_force_graph_invoke": True})
        config = await active._get_session_config("session")
        pending = await active._agent.aget_state(config)
        assert pending.interrupts
    async with AsyncSqliteSaver.from_conn_string(path) as saver:
        active = runner(tmp_path, graph(saver))
        await active.invoke(
            {
                **payload("unrelated-new-turn"),
                "resume": True,
                "input": True,
                "_ksadk_force_graph_invoke": True,
            }
        )
        assert executions == [True]
        assert [m.content for m in observed[0]][:5] == [
            "current policy",
            "compressed summary",
            "same question",
            "last answer",
            "same question",
        ]
        assert observed[0][-2].tool_calls[0]["id"] == observed[0][-1].tool_call_id == "tool-1"
        assert (await active._agent.aget_state(pending.config)).interrupts


async def test_standard_graph_hook_still_maps_current_business_input(tmp_path):
    captured = []
    builder = StateGraph(MessagesState)
    builder.add_node("chat", lambda state: captured.append(state) or {})
    builder.add_edge(START, "chat")
    builder.add_edge("chat", END)
    hook_history = []

    def hook(data, context):
        hook_history.extend(context["history"])
        return {"messages": [HumanMessage(content="hook-owned")]}

    active = runner(tmp_path, builder.compile(), hook)
    await active.invoke({**payload(), "_ksadk_force_graph_invoke": True})
    assert captured[-1]["messages"][-1].content == "hook-owned"
    assert captured[-1]["messages"][1].content == "compressed summary"
    assert hook_history == payload()["history"]


async def test_sdk_model_nodes_consume_projection(tmp_path):

    from langchain_core.callbacks import BaseCallbackHandler

    received = []

    class Capture(BaseCallbackHandler):
        def on_chat_model_start(self, serialized, messages, **kwargs):
            received.extend(messages)

    model = FakeMessagesListChatModel(
        responses=[AIMessage(content="answer")], callbacks=[Capture()]
    )
    from ksadk.mcp_runtime.oauth import create_mcp_agent

    graph = create_mcp_agent(model, mcp_servers=[], system_prompt="node policy")
    active = runner(tmp_path, graph)
    await active.invoke({**payload(), "_ksadk_force_graph_invoke": True})
    contents = [m.content for m in received[-1]]
    assert "compressed summary" in contents
    assert "obsolete raw history" not in contents


async def test_integrated_graph_does_not_require_prepare_hook_for_managed_saver(
    tmp_path, monkeypatch
):
    from unittest.mock import AsyncMock

    builder = StateGraph(MessagesState)
    builder.add_node("node", lambda state: {})
    builder.add_edge(START, "node")
    builder.add_edge("node", END)
    active = runner(tmp_path, builder.compile())
    active._module.ksadk_graph_factory = lambda *, checkpointer: builder.compile(
        checkpointer=checkpointer
    )
    monkeypatch.setenv("KSADK_LANGGRAPH_AUTO_CHECKPOINT", "1")
    monkeypatch.setenv("KSADK_LANGGRAPH_CHECKPOINT_DSN", "postgresql://fixture.invalid/test")
    saver = InMemorySaver()
    monkeypatch.setattr(
        active, "_create_managed_postgres_saver", AsyncMock(return_value=(saver, None))
    )
    await active.prepare_runtime_capabilities()
    assert active._agent.checkpointer is saver


async def test_parallel_subgraphs_share_only_the_frozen_context(tmp_path):
    seen = []

    def chat(state):
        seen.append([m.content for m in state["messages"]])
        return {"messages": [AIMessage(content="child answer")]}

    child = StateGraph(MessagesState)
    child.add_node("chat", chat)
    child.add_edge(START, "chat")
    child.add_edge("chat", END)
    parent = StateGraph(MessagesState)
    for name in ("a", "b"):
        parent.add_node(name, child.compile())
        parent.add_edge(START, name)
        parent.add_edge(name, END)
    active = runner(tmp_path, parent.compile(checkpointer=InMemorySaver()))
    await active.invoke({**payload(), "_ksadk_force_graph_invoke": True})
    assert len(seen) == 2 and seen[0] == seen[1]
    assert "compressed summary" in seen[0]
    assert "child answer" not in seen[0]


async def test_resume_only_saver_keeps_sdk_history_on_new_turn(tmp_path):
    from ksadk.mcp_runtime.oauth.local.checkpoint import LocalInterruptSaver

    seen = []
    builder = StateGraph(MessagesState)
    builder.add_node(
        "chat",
        lambda state: seen.append(state["messages"]) or {"messages": [AIMessage(content="done")]},
    )
    builder.add_edge(START, "chat")
    builder.add_edge("chat", END)
    async with LocalInterruptSaver.from_conn_string(str(tmp_path / "interrupts.sqlite")) as saver:
        active = runner(tmp_path, builder.compile(checkpointer=saver))
        for turn in ("first", "second"):
            await active.invoke({**payload(turn), "_ksadk_force_graph_invoke": True})
        assert len(seen[0]) == len(seen[1]) == 5
        assert seen[-1][1].content == "compressed summary"


async def test_projection_preserves_effective_attachment_context(tmp_path):
    builder = StateGraph(MessagesState)
    builder.add_node("node", lambda state: {})
    builder.add_edge(START, "node")
    builder.add_edge("node", END)
    active = runner(tmp_path, builder.compile())
    data = {
        **payload(),
        "attachments": [
            {
                "mime_type": "image/png",
                "transport": "inline",
                "data": "YQ==",
                "display_name": "fixture.png",
            }
        ],
        "current_attachments": [],
    }
    state = await active._prepare_new_turn_state(data, "session", [])
    current = state["messages"][-1]
    assert current.content[1]["image_url"]["url"] == "data:image/png;base64,YQ=="


async def test_large_current_tool_result_is_not_silently_dropped(tmp_path):
    builder = StateGraph(MessagesState)
    builder.add_node("node", lambda state: {})
    builder.add_edge(START, "node")
    builder.add_edge("node", END)
    active = runner(tmp_path, builder.compile())
    state = await active._prepare_new_turn_state(payload(), "session", [])
    call = AIMessage(content="", tool_calls=[{"id": "large", "name": "lookup", "args": {}}])
    result = ToolMessage(content="x" * 200_000, tool_call_id="large")
    state["messages"].extend([call, result])
    assert state["messages"][-2:] == [call, result]


async def test_compaction_keeps_native_retained_tool_turn_and_business_state(tmp_path):
    from ksadk.runners._langgraph_context import TURN_KEY

    class State(MessagesState):
        order_id: str
        visits: int

    received = []

    def chat(state):
        received.append(state)
        return {"messages": [AIMessage(content="done")], "visits": state.get("visits", 0) + 1}

    builder = StateGraph(State)
    builder.add_node("chat", chat)
    builder.add_edge(START, "chat")
    builder.add_edge("chat", END)
    graph = builder.compile(checkpointer=InMemorySaver())
    active = runner(tmp_path, graph)
    config = await active._get_session_config("session")
    kept = [
        HumanMessage(content="retained", response_metadata={TURN_KEY: "kept-turn"}),
        AIMessage(content="", tool_calls=[{"id": "call-1", "name": "lookup", "args": {}}]),
        ToolMessage(content="native tool result", tool_call_id="call-1"),
        AIMessage(content="retained answer"),
    ]
    await graph.aupdate_state(
        config,
        {
            "messages": [HumanMessage(content="obsolete"), AIMessage(content="old answer"), *kept],
            "order_id": "order-123",
            "visits": 7,
        },
    )
    old = await graph.aget_state(config)
    tail = [
        {"role": "user", "content": "retained"},
        {"role": "model", "content": "retained answer"},
    ]
    data = payload()
    data["langgraph_model_context"].update(
        {
            "history": [{"role": "model", "content": "summary"}, *tail],
            "turns": [{"invocation_id": "kept-turn", "history": tail}],
        }
    )
    await active.invoke({**data, "_ksadk_force_graph_invoke": True})
    assert [m.content for m in received[-1]["messages"]] == [
        "current policy",
        "summary",
        "retained",
        "",
        "native tool result",
        "retained answer",
        "same question",
    ]
    saved = await graph.aget_state(config)
    assert saved.values["order_id"] == "order-123"
    assert saved.values["visits"] == 8
    assert (await graph.aget_state(old.config)).values == old.values


async def test_checkpoint_only_history_is_preserved_without_a_session_summary(tmp_path):
    seen = []
    builder = StateGraph(MessagesState)
    builder.add_node("chat", lambda state: seen.append(state["messages"]) or {})
    builder.add_edge(START, "chat")
    builder.add_edge("chat", END)
    graph = builder.compile(checkpointer=InMemorySaver())
    active = runner(tmp_path, graph)
    config = await active._get_session_config("session")
    await graph.aupdate_state(
        config, {"messages": [HumanMessage(content="checkpoint-only"), AIMessage(content="answer")]}
    )
    data = payload()
    data["langgraph_model_context"].update(history=[], uncompacted=True)
    await active.invoke({**data, "_ksadk_force_graph_invoke": True})
    assert [m.content for m in seen[-1]] == [
        "current policy",
        "checkpoint-only",
        "answer",
        "same question",
    ]


async def test_nonstandard_state_keeps_custom_hook_contract(tmp_path):
    from typing import TypedDict

    class State(TypedDict):
        query: str
        context: list

    seen = []
    builder = StateGraph(State)
    builder.add_node("chat", lambda state: seen.append(state) or {})
    builder.add_edge(START, "chat")
    builder.add_edge("chat", END)

    def hook(data, context):
        return {"query": data["input"], "context": context["history"]}

    active = runner(tmp_path, builder.compile(checkpointer=InMemorySaver()), hook)
    await active.invoke({**payload(), "_ksadk_force_graph_invoke": True})
    assert seen[-1] == {"query": "same question", "context": payload()["history"]}


async def test_deepagents_native_summary_keeps_its_checkpoint_cutoff(tmp_path):
    from deepagents import create_deep_agent
    from langchain_core.callbacks import BaseCallbackHandler

    from ksadk.runners.deepagents_runner import DeepAgentsRunner

    seen = []

    class Capture(BaseCallbackHandler):
        def on_chat_model_start(self, serialized, messages, **kwargs):
            seen.extend(messages)

    class Model(FakeMessagesListChatModel):
        def bind_tools(self, tools, **kwargs):
            return self

    graph = create_deep_agent(
        model=Model(responses=[AIMessage(content="done")], callbacks=[Capture()]),
        checkpointer=InMemorySaver(),
    )
    active = DeepAgentsRunner(
        SimpleNamespace(type=SimpleNamespace(value="deepagents")), str(tmp_path)
    )
    active._agent = graph
    config = await active._get_session_config("session")
    await graph.aupdate_state(
        config,
        {
            "messages": [HumanMessage(content="old question"), AIMessage(content="old answer")],
            "_summarization_event": {
                "summary_message": HumanMessage(content="native summary"),
                "cutoff_index": 2,
                "file_path": "/fixture/history.md",
            },
        },
        as_node="model",
    )
    assert not active.uses_ksadk_model_context()
    await active.invoke(
        {
            "session_id": "session",
            "input": "new question",
            "history": [{"role": "model", "content": "SDK history must not be appended"}],
            "_ksadk_force_graph_invoke": True,
        }
    )
    contents = [m.content for m in seen[-1]]
    assert "native summary" in contents
    assert contents.count("new question") == 1
    assert "old question" not in contents
    assert "SDK history must not be appended" not in contents
    saved = await graph.aget_state(config)
    assert saved.values["_summarization_event"]["cutoff_index"] == 2
    assert saved.values["messages"][0].content == "old question"


async def test_explicit_langchain_summarizer_remains_in_control(tmp_path):
    from langchain.agents import create_agent
    from langchain.agents.middleware import SummarizationMiddleware
    from langchain_core.callbacks import BaseCallbackHandler

    seen = []

    class Capture(BaseCallbackHandler):
        def on_chat_model_start(self, serialized, messages, **kwargs):
            seen.extend(messages)

    graph = create_agent(
        FakeMessagesListChatModel(
            responses=[AIMessage(content="answer") for _ in range(4)], callbacks=[Capture()]
        ),
        middleware=[
            SummarizationMiddleware(
                model=FakeMessagesListChatModel(responses=[AIMessage(content="native summary")]),
                trigger=("messages", 4),
                keep=("messages", 2),
            )
        ],
        checkpointer=InMemorySaver(),
    )
    active = runner(tmp_path, graph)
    assert not active.uses_ksadk_model_context()
    for index in range(4):
        await active.invoke(
            {
                "session_id": "session",
                "input": f"new-{index}",
                "history": [{"role": "model", "content": "duplicate history"}] if index else [],
                "_ksadk_force_graph_invoke": True,
            }
        )
    assert any("native summary" in str(m.content) for m in seen[-1])
    assert not any(m.content == "duplicate history" for m in seen[-1])
    assert sum(m.content == "new-3" for m in seen[-1]) == 1


async def test_request_can_supply_history_missing_from_checkpoint(tmp_path):
    seen = []
    builder = StateGraph(MessagesState)
    builder.add_node("chat", lambda state: seen.append(state["messages"]) or {})
    builder.add_edge(START, "chat")
    builder.add_edge("chat", END)
    graph = builder.compile(checkpointer=InMemorySaver())
    active = runner(tmp_path, graph)
    config = await active._get_session_config("session")
    await graph.aupdate_state(
        config,
        {
            "messages": [
                HumanMessage(content="old"),
                AIMessage(content="answer"),
            ]
        },
    )
    data = payload()
    data["langgraph_model_context"].update(
        uncompacted=True,
        history=[
            {"role": "user", "content": "old"},
            {"role": "model", "content": "answer"},
            {"role": "user", "content": "imported"},
            {"role": "model", "content": "imported answer"},
        ],
    )
    await active.invoke({**data, "_ksadk_force_graph_invoke": True})
    assert [m.content for m in seen[-1]] == [
        "current policy",
        "old",
        "answer",
        "imported",
        "imported answer",
        "same question",
    ]


@pytest.mark.parametrize("checkpoint", [False, True])
@pytest.mark.parametrize("append_current", [False, True])
async def test_existing_full_history_hook_keeps_business_context_without_duplication(
    tmp_path, checkpoint, append_current
):
    class State(MessagesState):
        business_history: list

    seen = []
    builder = StateGraph(State)
    builder.add_node("chat", lambda state: seen.append(state) or {})
    builder.add_edge(START, "chat")
    builder.add_edge("chat", END)

    def hook(data, context):
        history = context["history"]
        messages = [HumanMessage(content=row["content"]) for row in history]
        if append_current:
            messages.append(HumanMessage(content=data["input"]))
        return {"messages": messages, "business_history": history}

    active = runner(
        tmp_path, builder.compile(checkpointer=InMemorySaver() if checkpoint else False), hook
    )
    data = payload()
    data["history"] = [
        {"role": "user", "content": "obsolete raw history"},
        {"role": "user", "content": "same question"},
    ]
    await active.invoke({**data, "_ksadk_force_graph_invoke": True})
    assert seen[-1]["business_history"] == data["history"]
    assert [m.content for m in seen[-1]["messages"]] == [
        "current policy",
        "compressed summary",
        "same question",
        "last answer",
        "same question",
    ]


@pytest.mark.parametrize("checkpoint", [False, True])
@pytest.mark.parametrize("mode", ["missing", "empty", "known_history", "overwrite"])
async def test_business_hook_cannot_override_sdk_messages(tmp_path, checkpoint, mode):
    from langgraph.types import Overwrite

    class State(MessagesState):
        query: str

    seen = []
    builder = StateGraph(State)
    builder.add_node("chat", lambda state: seen.append(state) or {})
    builder.add_edge(START, "chat")
    builder.add_edge("chat", END)

    def hook(data, context):
        state = {"query": "business:" + data["input"]}
        if mode != "missing":
            messages = [] if mode == "empty" else [HumanMessage(content="obsolete raw history")]
            state["messages"] = Overwrite(messages) if mode == "overwrite" else messages
        return state

    active = runner(
        tmp_path, builder.compile(checkpointer=InMemorySaver() if checkpoint else False), hook
    )
    await active.invoke({**payload(), "_ksadk_force_graph_invoke": True})
    assert seen[-1]["query"] == "business:same question"
    assert [m.content for m in seen[-1]["messages"]] == [
        "current policy",
        "compressed summary",
        "same question",
        "last answer",
        "same question",
    ]


@pytest.mark.parametrize("checkpoint", [False, True])
@pytest.mark.parametrize("extra_text", [False, True])
async def test_hook_prompt_multimodal_input_and_business_fields_survive(
    tmp_path, checkpoint, extra_text
):
    from langchain_core.messages import SystemMessage

    class State(MessagesState):
        order_id: str
        attachments: list

    seen = []
    builder = StateGraph(State)
    builder.add_node("chat", lambda state: seen.append(state) or {})
    builder.add_edge(START, "chat")
    builder.add_edge("chat", END)
    image = {"type": "image_url", "image_url": {"url": "data:image/png;base64,YQ=="}}

    def hook(data, context):
        return {
            "order_id": "order-1",
            "attachments": [{"name": "business-file"}],
            "messages": [
                SystemMessage(content="legacy system policy"),
                HumanMessage(content="obsolete raw history"),
                HumanMessage(
                    content=[
                        {"type": "text", "text": data["input"]},
                        image,
                        *([{"type": "text", "text": "OCR context"}] if extra_text else []),
                    ]
                ),
            ],
        }

    active = runner(
        tmp_path, builder.compile(checkpointer=InMemorySaver() if checkpoint else False), hook
    )
    if checkpoint:
        config = await active._get_session_config("session")
        await active._agent.aupdate_state(
            config,
            {
                "messages": [
                    SystemMessage(content="legacy system policy"),
                    HumanMessage(content="obsolete raw history"),
                ]
            },
        )
    for turn in ("one", "two"):
        await active.invoke({**payload(turn), "_ksadk_force_graph_invoke": True})
        messages = seen[-1]["messages"]
        assert sum(m.content == "legacy system policy" for m in messages) == 1
        assert any(m.content == "current policy" for m in messages)
        assert messages[-1].content == [
            {"type": "text", "text": "same question"},
            image,
            *([{"type": "text", "text": "OCR context"}] if extra_text else []),
        ]
        assert not any(m.content == "obsolete raw history" for m in messages)
        assert seen[-1]["order_id"] == "order-1"
        assert seen[-1]["attachments"] == [{"name": "business-file"}]


@pytest.mark.parametrize("format", ["text", "blocks", "overwrite"])
@pytest.mark.parametrize("preassigned", [False, True])
async def test_text_hook_cannot_drop_sdk_attachment_or_mutate_shared_messages(
    tmp_path, format, preassigned
):
    from langchain_core.messages import SystemMessage
    from langgraph.types import Overwrite

    builder = StateGraph(MessagesState)
    builder.add_node("chat", lambda state: {})
    builder.add_edge(START, "chat")
    builder.add_edge("chat", END)
    content = "same question" if format == "text" else [{"type": "text", "text": "same question"}]
    original = HumanMessage(content=content, **({"id": "caller-user"} if preassigned else {}))
    policy = SystemMessage(
        content="current policy", **({"id": "caller-policy"} if preassigned else {})
    )
    # Newer LangChain versions assign IDs during construction. The SDK must
    # preserve caller objects whether their IDs were supplied or generated.
    original_ids = (original.id, policy.id)
    messages = [policy, original]
    active = runner(
        tmp_path,
        builder.compile(),
        lambda *_: {
            "messages": Overwrite(messages) if format == "overwrite" else messages,
        },
    )
    data = {
        **payload(),
        "attachments": [
            {
                "mime_type": "image/png",
                "transport": "inline",
                "data": "YQ==",
                "display_name": "fixture.png",
            }
        ],
    }
    result = await active._prepare_new_turn_state(data, "session", [])
    current = result["messages"][-1]
    assert current.content == [
        {"type": "text", "text": "same question"},
        {"type": "image_url", "image_url": {"url": "data:image/png;base64,YQ=="}},
    ]
    assert sum(m.content == "current policy" for m in result["messages"]) == 1
    assert original.content == content
    assert (original.id, policy.id) == original_ids


async def test_hook_in_place_message_edit_cannot_change_sdk_input_snapshot(tmp_path):
    builder = StateGraph(MessagesState)
    builder.add_node("chat", lambda state: {})
    builder.add_edge(START, "chat")
    builder.add_edge("chat", END)

    def hook(data, context):
        data["messages"][0].content = "hook reloaded old history"
        return {"messages": []}

    active = runner(tmp_path, builder.compile(), hook)
    data = {**payload(), "messages": [HumanMessage(content="same question")]}
    result = await active._prepare_new_turn_state(data, "session", [])
    assert [m.content for m in result["messages"]] == [
        "current policy",
        "compressed summary",
        "same question",
        "last answer",
        "same question",
    ]


async def test_hook_replaying_completed_turn_cannot_reuse_its_image_as_current(tmp_path):
    builder = StateGraph(MessagesState)
    builder.add_node("chat", lambda state: {})
    builder.add_edge(START, "chat")
    builder.add_edge("chat", END)
    active = runner(
        tmp_path,
        builder.compile(),
        lambda *_: {
            "messages": [
                HumanMessage(
                    content=[
                        {"type": "text", "text": "same question"},
                        {"type": "image_url", "image_url": {"url": "data:image/png;base64,YQ=="}},
                    ]
                ),
                AIMessage(content="old answer"),
            ]
        },
    )
    result = await active._prepare_new_turn_state(payload(), "session", [])
    assert result["messages"][-1].content == "same question"


@pytest.mark.parametrize("checkpoint", [False, True])
@pytest.mark.parametrize("kind", ["stategraph", "create_agent"])
@pytest.mark.parametrize("mode", ["rewrite", "image_only"])
async def test_legacy_hook_current_input_needs_no_original_text_anchor(
    tmp_path, checkpoint, mode, kind
):
    from langchain_core.messages import SystemMessage

    seen = []
    builder = StateGraph(MessagesState)
    builder.add_node("chat", lambda state: seen.append(state) or {})
    builder.add_edge(START, "chat")
    builder.add_edge("chat", END)
    content = (
        "Translated and enriched question"
        if mode == "rewrite"
        else [{"type": "image_url", "image_url": {"url": "data:image/png;base64,YQ=="}}]
    )

    def hook(data, context):
        return {
            "messages": [
                SystemMessage(content="hook policy"),
                HumanMessage(content="obsolete raw history"),
                HumanMessage(content=content),
            ]
        }

    saver = InMemorySaver() if checkpoint else False
    if kind == "create_agent":
        from langchain.agents import create_agent
        from langchain_core.callbacks import BaseCallbackHandler

        class Capture(BaseCallbackHandler):
            def on_chat_model_start(self, serialized, messages, **kwargs):
                seen.extend({"messages": row} for row in messages)

        graph = create_agent(
            FakeMessagesListChatModel(
                responses=[AIMessage(content="done") for _ in range(2)], callbacks=[Capture()]
            ),
            checkpointer=saver,
        )
    else:
        graph = builder.compile(checkpointer=saver)
    active = runner(tmp_path, graph, hook)
    for turn in ("first", "second"):
        await active.invoke({**payload(turn), "_ksadk_force_graph_invoke": True})
        assert seen[-1]["messages"][-1].content == content
        assert not any(m.content == "obsolete raw history" for m in seen[-1]["messages"])
        assert sum(m.content == "compressed summary" for m in seen[-1]["messages"]) == 1


@pytest.mark.parametrize(
    "content",
    [
        "rewritten current",
        [{"type": "image_url", "image_url": {"url": "data:image/png;base64,YQ=="}}],
    ],
)
async def test_hook_transformed_input_is_frozen_across_native_resume(tmp_path, content):
    calls, seen = [], []
    builder = StateGraph(MessagesState)

    def wait(state):
        assert interrupt("approve") is True
        seen.append(state["messages"])
        return {"messages": [AIMessage(content="done")]}

    builder.add_node("wait", wait)
    builder.add_edge(START, "wait")
    builder.add_edge("wait", END)

    def hook(data, context):
        calls.append(data["input"])
        return {"messages": [HumanMessage(content=content)]}

    active = runner(tmp_path, builder.compile(checkpointer=InMemorySaver()), hook)
    await active.invoke({**payload(), "_ksadk_force_graph_invoke": True})
    await active.invoke(
        {**payload("resume-turn"), "resume": True, "input": True, "_ksadk_force_graph_invoke": True}
    )
    assert calls == ["same question"]
    assert seen[-1][-1].content == content


def test_matching_last_turn_does_not_hide_an_earlier_scheduled_question():
    from ksadk.runners._langgraph_context import TURN_KEY, effective_history

    prior = [{"role": "user", "content": "schedule"}, {"role": "model", "content": "done"}]
    latest = [{"role": "user", "content": "follow up"}, {"role": "model", "content": "ok"}]
    context = {
        "uncompacted": True,
        "history": prior + latest,
        "turns": [
            {"invocation_id": "timer", "history": prior},
            {"invocation_id": "ui", "history": latest},
        ],
    }
    # A previous AG-UI turn saved the reply but missed the scheduled input.
    saved = [
        AIMessage(content="done"),
        HumanMessage(content="follow up", response_metadata={TURN_KEY: "ui"}),
        AIMessage(content="ok"),
    ]
    restored = effective_history(context, saved)
    assert [message.content for message in restored] == ["schedule", "done", "follow up", "ok"]
    assert restored[-2] is saved[-2]


@pytest.mark.parametrize("middle", ["unmarked", "marked", "absent", "complete", "consecutive"])
async def test_missing_middle_scheduled_input_reaches_graph_once(tmp_path, middle):
    from ksadk.runners._langgraph_context import TURN_KEY

    seen = []
    builder = StateGraph(MessagesState)
    builder.add_node("chat", lambda state: seen.append(state["messages"]) or {})
    builder.add_edge(START, "chat")
    graph = builder.compile(checkpointer=InMemorySaver())
    active = runner(tmp_path, graph)
    config = await active._get_session_config("session")
    turns, saved = [], []
    ids = ["first", "timer", "ui"]
    if middle == "consecutive":
        ids.insert(2, "timer2")
    for key in ids:
        turns.append(
            {
                "invocation_id": key,
                "history": [
                    {"role": "user", "content": key},
                    {"role": "model", "content": f"answer-{key}"},
                ],
            }
        )
        missing = key.startswith("timer") and middle != "complete"
        if not missing:
            saved.append(HumanMessage(content=key, response_metadata={TURN_KEY: key}))
        if not missing or middle != "absent":
            tagged = missing and middle == "marked"
            saved.append(
                AIMessage(
                    content=f"answer-{key}", response_metadata={TURN_KEY: key} if tagged else {}
                )
            )

    await graph.aupdate_state(config, {"messages": saved})
    original = await graph.aget_state(config)
    rows = [row for turn in turns for row in turn["history"]]
    data = {
        "session_id": "session",
        "invocation_id": "next",
        "input": "next",
        "langgraph_model_context": {
            "version": 1,
            "invocation_id": "next",
            "uncompacted": True,
            "history": rows,
            "turns": turns,
        },
    }
    await active.invoke({**data, "_ksadk_force_graph_invoke": True})
    assert [(m.type, m.content) for m in seen[-1]] == [
        pair for key in ids for pair in (("human", key), ("ai", f"answer-{key}"))
    ] + [("human", "next")]
    if middle == "complete":
        assert seen[-1][:-1] == original.values["messages"]
    assert (await graph.aget_state(original.config)).values == original.values


@pytest.mark.parametrize("compacted", [False, True])
def test_retained_native_tools_and_repeated_turns_survive_compacted_retry(compacted):
    from langchain_core.messages import SystemMessage

    from ksadk.runners._langgraph_context import TURN_KEY, effective_history

    def native(key):
        return [
            HumanMessage(
                content=[{"type": "text", "text": "same"}], response_metadata={TURN_KEY: key}
            ),
            AIMessage(content="", tool_calls=[{"id": key, "name": "lookup", "args": {}}]),
            ToolMessage(content=key, tool_call_id=key),
            AIMessage(content="same answer"),
        ]

    rows = [{"role": "user", "content": "same"}, {"role": "model", "content": "same answer"}]
    turns = [{"invocation_id": key, "history": rows} for key in ("first", "timer", "ui")]
    policy = SystemMessage(content="app policy")
    first, ui = native("first"), native("ui")
    first.insert(1, AIMessage(content="checking"))
    prefix = native("old") if compacted else []
    if compacted:
        turns.insert(0, {"invocation_id": "old", "history": rows})
    summary = [{"role": "model", "content": "summary"}] if compacted else []
    context = {
        "invocation_id": "next",
        "uncompacted": not compacted,
        "history": summary + rows * 3,
        "turns": turns,
    }
    saved = [policy, *prefix, *first, AIMessage(content="same answer"), *ui, *native("next")]
    restored = effective_history(context, saved)
    assert restored[0] is policy
    offset = 1
    if compacted:
        assert restored[1].content == "summary"
        offset += 1
    assert restored[offset : offset + len(first)] == first
    assert [(m.type, m.content) for m in restored[offset + len(first) : -len(ui)]] == [
        ("human", "same"),
        ("ai", "same answer"),
    ]
    assert restored[-len(ui) :] == ui


@pytest.mark.parametrize(
    "timer",
    [
        "absent",
        "answer-only",
        "marked-tools",
        "unmarked-tools",
        "progress-tools",
        "late-tools",
        "early-progress-tools",
        "late-progress-tools",
        "equal-progress-tools",
    ],
)
@pytest.mark.parametrize("progress", ["checking", "done"])
async def test_recover_missing_input_preserves_native_tool_exchanges(tmp_path, timer, progress):
    from ksadk.conversations.runtime_preparation import _langgraph_model_context
    from ksadk.runners._langgraph_context import TURN_KEY
    from ksadk.sessions.base import SessionEvent

    events = []

    def event(turn, kind, text):
        seq = len(events) + 1
        events.append(
            SessionEvent(
                id=str(seq),
                seq_id=seq,
                session_id="session",
                invocation_id=turn,
                event_type=kind,
                content={"text": text},
            )
        )

    def human(key):
        return HumanMessage(content=key, response_metadata={TURN_KEY: key})

    def tools(key, marked=False):
        event(key, "tool_call", "lookup")
        event(key, "tool_result", "receipt-" + key)
        return [
            AIMessage(
                content="",
                tool_calls=[{"id": key, "name": "lookup", "args": {}}],
                response_metadata={TURN_KEY: key} if marked else {},
            ),
            ToolMessage(content="receipt-" + key, tool_call_id=key),
        ]

    event("first", "user_message", "first")
    event("first", "progress", progress)
    first = [
        human("first"),
        AIMessage(content=progress),
        *tools("first"),
        AIMessage(content="done"),
    ]
    event("first", "assistant_message", "done")
    event("timer", "user_message", "timer")
    middle = []
    if "progress" in timer:
        update = "done" if timer == "equal-progress-tools" else "preparing"
        event("timer", "progress", update)
        middle.append(AIMessage(content=update))
    if timer.endswith("-tools"):
        middle.extend(tools("timer", timer in ("marked-tools", "early-progress-tools")))
    # Even if a whole turn is absent, its answer may equal the preceding one.
    event("timer", "assistant_message", "done")
    event("ui", "user_message", "ui")
    event("ui", "assistant_message", "ok")
    last = [human("ui"), AIMessage(content="ok")]
    saved = [*first, *middle]
    if timer != "absent":
        marker = {TURN_KEY: "timer"} if timer.startswith("late-") else {}
        saved.append(AIMessage(content="done", response_metadata=marker))
    saved.extend(last)

    seen = []
    builder = StateGraph(MessagesState)
    builder.add_node("chat", lambda state: seen.append(state["messages"]) or {})
    builder.add_edge(START, "chat")
    graph = builder.compile(checkpointer=InMemorySaver())
    active = runner(tmp_path, graph)
    config = await active._get_session_config("session")
    await graph.aupdate_state(config, {"messages": saved})
    original = await graph.aget_state(config)
    await active.invoke(
        {
            "session_id": "session",
            "invocation_id": "next",
            "input": "next",
            "langgraph_model_context": _langgraph_model_context(events, [], "next"),
            "_ksadk_force_graph_invoke": True,
        }
    )
    expected = [*first, human("timer"), *middle, AIMessage(content="done"), *last, human("next")]
    assert [(m.type, m.content) for m in seen[-1]] == [(m.type, m.content) for m in expected]
    assert [m for m in seen[-1] if m.type == "tool" or getattr(m, "tool_calls", None)] == [
        m for m in original.values["messages"] if m.type == "tool" or getattr(m, "tool_calls", None)
    ]
    assert (await graph.aget_state(original.config)).values == original.values


@pytest.mark.parametrize("has_prior", [True, False])
@pytest.mark.parametrize(
    ("tool_turns", "marked"),
    [
        ({"timer"}, set()),
        ({"timer2"}, set()),
        ({"timer"}, {"timer"}),
        ({"timer2"}, {"timer2"}),
        ({"timer", "timer2"}, {"timer"}),
        ({"timer", "timer2"}, {"timer2"}),
        ({"timer", "timer2"}, {"timer", "timer2"}),
    ],
)
def test_consecutive_missing_inputs_use_receipts_to_locate_equal_replies(
    has_prior, tool_turns, marked
):
    from ksadk.runners._langgraph_context import TURN_KEY, effective_history

    turns, saved, expected = [], [], []
    keys = ["first"] if has_prior else []
    if not has_prior:
        # With no preceding question or authorized progress event, an
        # unmarked prefix cannot be attributed to the first retained turn.
        saved.append(AIMessage(content="unrelated checkpoint prefix"))
    for key in [*keys, "timer", "timer2", "ui"]:
        rows = [{"role": "user", "content": key}]
        question = HumanMessage(content=key, response_metadata={TURN_KEY: key})
        expected.append(question)
        if not key.startswith("timer"):
            saved.append(question)
        if key in tool_turns:
            ids = [key + "-1", key + "-2"]
            calls = [{"name": "lookup", "args": {}, "id": call_id} for call_id in ids]
            tools = [AIMessage(content="", tool_calls=calls)]
            rows.append({"role": "model", "content": "[tool_call] lookup"})
            for call_id in reversed(ids):
                rows.append({"role": "user", "content": "[tool_result] " + call_id})
                tools.append(ToolMessage(content=call_id, tool_call_id=call_id))
            saved.extend(tools)
            expected.extend(tools)
        rows.append({"role": "model", "content": "done"})
        turns.append({"invocation_id": key, "history": rows})
        marker = {TURN_KEY: key} if key in marked else {}
        answer = AIMessage(content="done", response_metadata=marker)
        if not key.startswith("timer") or key in tool_turns:
            saved.append(answer)
        expected.append(answer)
    context = {
        "uncompacted": True,
        "history": [row for turn in turns for row in turn["history"]],
        "turns": turns,
    }
    restored = effective_history(context, saved)
    assert restored == expected
    assert effective_history(context, restored) == expected


@pytest.mark.parametrize("old_key", ["", "compacted"])
def test_late_reply_never_imports_tools_from_a_compacted_prefix(old_key):
    from ksadk.runners._langgraph_context import TURN_KEY, effective_history

    retained = [
        {"role": "user", "content": "timer"},
        {"role": "model", "content": "[tool_call] lookup"},
        {"role": "user", "content": "[tool_result] receipt"},
        {"role": "model", "content": "done"},
    ]
    context = {
        "uncompacted": False,
        "history": [{"role": "model", "content": "summary"}, *retained],
        "turns": [{"invocation_id": "timer", "history": retained}],
    }
    saved = [
        AIMessage(
            content="",
            tool_calls=[{"id": "old", "name": "lookup", "args": {}}],
            response_metadata={TURN_KEY: old_key} if old_key else {},
        ),
        ToolMessage(content="old receipt", tool_call_id="old"),
        AIMessage(content="done", response_metadata={TURN_KEY: "timer"}),
    ]
    restored = effective_history(context, saved)
    assert [(m.type, m.content) for m in restored] == [
        ("ai", "summary"),
        ("human", "timer"),
        ("ai", "done"),
    ]


@pytest.mark.parametrize("compacted", [False, True])
@pytest.mark.parametrize("second_marker", [False, True])
@pytest.mark.parametrize("progress", [None, "done"])
async def test_late_tool_marker_does_not_steal_next_turn_receipts(
    tmp_path, compacted, second_marker, progress
):
    """Two missing inputs, same final replies, a late marker and parallel receipts."""
    from ksadk.runners._langgraph_context import TURN_KEY

    saved, turns, expected = [], [], []
    if compacted:
        saved.extend(
            [
                HumanMessage(content="private old", response_metadata={TURN_KEY: "old"}),
                AIMessage(content="done"),
            ]
        )
        expected.append(("ai", "summary"))
    for key, batches in (("first", 0), ("timer", 2), ("timer2", 1), ("ui", 0)):
        marker = {TURN_KEY: key}
        rows = [{"role": "user", "content": key}]
        expected.append(("human", key))
        if not batches:
            saved.append(HumanMessage(content=key, response_metadata=marker))
        elif progress:
            saved.append(AIMessage(content=progress))
            expected.append(("ai", progress))
        for batch in range(batches):
            ids = [f"{key}-{batch}-{i}" for i in range(2)]
            calls = [{"name": "lookup", "id": cid, "args": {}} for cid in ids]
            saved.append(
                AIMessage(
                    content="", tool_calls=calls, response_metadata=marker if batch == 1 else {}
                )
            )
            rows.append({"role": "model", "content": "[tool_call] lookup"})
            expected.append(("ai", ""))
            for cid in reversed(ids):
                saved.append(ToolMessage(content=cid, tool_call_id=cid))
                rows.append({"role": "user", "content": "[tool_result] " + cid})
                expected.append(("tool", cid))
        tagged = second_marker and key == "timer2"
        saved.append(AIMessage(content="done", response_metadata=marker if tagged else {}))
        rows.append({"role": "model", "content": "done"})
        expected.append(("ai", "done"))
        turns.append({"invocation_id": key, "history": rows})

    seen = []
    builder = StateGraph(MessagesState)
    builder.add_node("chat", lambda state: seen.append(state["messages"]) or {})
    builder.add_edge(START, "chat")
    graph = builder.compile(checkpointer=InMemorySaver())
    active = runner(tmp_path, graph)
    config = await active._get_session_config("session")
    await graph.aupdate_state(config, {"messages": saved})
    original = await graph.aget_state(config)
    history = [{"role": "model", "content": "summary"}] if compacted else []
    history.extend(row for t in turns for row in t["history"])
    await active.invoke(
        {
            "session_id": "session",
            "input": "next",
            "_ksadk_force_graph_invoke": True,
            "langgraph_model_context": {
                "version": 1,
                "invocation_id": "next",
                "uncompacted": not compacted,
                "history": history,
                "turns": turns,
            },
        }
    )
    assert [(m.type, m.content) for m in seen[-1]] == [*expected, ("human", "next")]
    assert [m for m in seen[-1] if m.type == "tool" or getattr(m, "tool_calls", None)] == [
        m for m in original.values["messages"] if m.type == "tool" or getattr(m, "tool_calls", None)
    ]
    assert (await graph.aget_state(original.config)).values == original.values


@pytest.mark.parametrize("provided", [0, 1, 2, 3])
def test_hook_preserves_repeated_images_without_readding_supplied_copies(provided):
    from copy import deepcopy

    from ksadk.runners._langgraph_context import merge_hook_current

    image = {"type": "image_url", "image_url": {"url": "data:image/png;base64,YQ=="}}
    text = {"type": "text", "text": "compare"}
    source = HumanMessage(content=[text, image, image])
    hook = HumanMessage(content=[text, *[deepcopy(image) for _ in range(provided)]])
    before = deepcopy(hook.content)
    merged = merge_hook_current([source], [hook], "compare", [])
    assert merged[-1].content == [text, *([image] * max(2, provided))]
    assert hook.content == before


@pytest.mark.parametrize("copies", [0, 1, 5])
async def test_interrupted_input_keeps_next_turn_and_repairs_legacy_projection(copies):
    from ksadk.conversations.runtime_preparation import _langgraph_model_context
    from ksadk.runners._langgraph_context import TURN_KEY, effective_history
    from ksadk.sessions.base import SessionEvent

    def history(turn, kind, text):
        events.append(
            SessionEvent(
                id=str(len(events)),
                seq_id=len(events) + 1,
                session_id="session",
                invocation_id=turn,
                event_type=kind,
                content={"text": text},
            )
        )

    def human(key, text):
        return HumanMessage(content=text, response_metadata={TURN_KEY: key})

    events = []
    history("first", "user_message", "first")
    history("first", "assistant_message", "done")
    history("lost", "user_message", "same")
    history("second", "user_message", "same")
    history("second", "assistant_message", "plan")
    history("second", "tool_call", "lookup")
    history("second", "tool_result", "receipt")
    history("second", "assistant_message", "done")
    history("third", "user_message", "last")
    ctx = _langgraph_model_context(events, [], "next")
    first = [human("first", "first"), AIMessage(content="done")]
    second = [
        human("second", "same"),
        AIMessage(content="plan", tool_calls=[{"id": "t", "name": "lookup", "args": {}}]),
        ToolMessage(content="receipt", tool_call_id="t"),
        AIMessage(content="done"),
    ]
    old = []
    for _ in range(copies):
        old.extend(
            [
                HumanMessage(content="same\nsame"),
                AIMessage(content="plan"),
                AIMessage(content="done"),
            ]
        )
    saved = first + (old or second) + [human("third", "last")]
    builder = StateGraph(MessagesState)
    builder.add_node("noop", lambda state: {})
    builder.add_edge(START, "noop")
    graph = builder.compile(checkpointer=InMemorySaver())
    config = {"configurable": {"thread_id": "old"}}
    await graph.ainvoke({"messages": saved}, config)
    snapshot = await graph.aget_state(config)
    restored = effective_history(ctx, snapshot.values["messages"])
    assert [m.response_metadata.get(TURN_KEY) for m in restored if m.type == "human"] == [
        "first",
        "lost",
        "second",
        "third",
    ]
    assert [m.content for m in restored] == [
        "first",
        "done",
        "same",
        "same",
        "plan",
        *([] if copies else ["receipt"]),
        "done",
        "last",
    ]
    if not copies:
        assert restored[4].tool_calls[0]["id"] == restored[5].tool_call_id
    assert effective_history(ctx, restored) == restored
    assert (await graph.aget_state(snapshot.config)).values == snapshot.values


def test_native_history_after_interruption_is_not_a_text_replay():
    from ksadk.runners._langgraph_context import TURN_KEY, effective_history

    items = [
        [{"role": "user", "content": "one"}, {"role": "model", "content": "ok"}],
        [{"role": "user", "content": "two"}],
        [{"role": "user", "content": "three"}, {"role": "model", "content": "done"}],
    ]
    ctx = {
        "uncompacted": True,
        "invocation_id": "next",
        "history": sum(items, []),
        "turns": [{"invocation_id": str(i), "history": rows} for i, rows in enumerate(items)],
    }
    native = [
        HumanMessage(content="one", response_metadata={TURN_KEY: "0"}),
        AIMessage(content="ok"),
        HumanMessage(content="two\nthree", additional_kwargs={"agent": True}),
        AIMessage(content="done"),
    ]
    restored = effective_history(ctx, native)
    assert restored[: len(native)] == native
    assert [m.content for m in restored[len(native) :]] == ["two", "three", "done"]


def test_interrupted_projection_preserves_same_turn_chunks_and_legacy_history():
    from ksadk.conversations.context import build_history_from_events
    from ksadk.conversations.runtime_preparation import _langgraph_model_context
    from ksadk.sessions.base import SessionEvent

    events = [
        SessionEvent(
            id=str(i),
            seq_id=i,
            session_id="session",
            invocation_id=key,
            event_type="user_message",
            content={"text": str(i)},
        )
        for i, key in enumerate(["a", "a", "b"], 1)
    ]
    assert build_history_from_events(events) == [{"role": "user", "content": "1\n2\n3"}]
    assert _langgraph_model_context(events, [], "next")["history"] == [
        {"role": "user", "content": "1\n2"},
        {"role": "user", "content": "3"},
    ]
