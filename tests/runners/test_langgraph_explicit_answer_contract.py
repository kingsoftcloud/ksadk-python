"""Graph answer fields preserve streaming and explicit visibility controls."""

import asyncio
from types import SimpleNamespace
from typing import TypedDict

import pytest
from langchain_core.language_models.fake_chat_models import FakeListChatModel
from langchain_core.messages import AIMessage, AIMessageChunk
from langchain_core.outputs import ChatGenerationChunk
from langchain_core.tools import tool
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.graph import END, START, MessagesState, StateGraph

from ksadk.agui._agent_types import _ThreadRun, _WireState
from ksadk.agui.agent import KsadkAGUIAgent
from ksadk.conversations.projector import project_conversation_item
from ksadk.conversations.runtime_projection import RuntimeConversationProjection
from ksadk.events.canonical import (
    ItemCompleted,
    ItemFailed,
    ItemUpdated,
    UsageReported,
)
from ksadk.events.content import TextContent
from ksadk.events.reducer import StreamReducer
from ksadk.runners._langgraph_answer_contract import has_explicit_answer_field
from ksadk.runners._langgraph_output import extract_output
from ksadk.runners.langgraph_runner import LangGraphRunner
from ksadk.runtime.adapter import RunHandle


async def collect(graph, tmp_path):
    runner = LangGraphRunner(SimpleNamespace(), str(tmp_path))
    runner._agent = graph
    try:
        return [
            event
            async for event in runner.stream_canonical_events(
                {
                    "input": "question",
                    "session_id": "answer-contract",
                    "run_id": "run-answer",
                }
            )
        ]
    finally:
        await runner.close()


async def agui_text(events):
    agent = KsadkAGUIAgent(name="test", _shared=SimpleNamespace())
    wire = _WireState("answer-contract", "run-answer", "message", "reasoning")
    run = _ThreadRun(
        RunHandle(run_id="run-answer", session_id="answer-contract", runtime_type="langgraph")
    )
    text = []
    for event in events:
        if getattr(event, "item_kind", None) != "message":
            continue
        async for projected in agent._project(event, wire, run):
            if projected.type == "TEXT_MESSAGE_CONTENT":
                text.append(projected.delta)
    return "".join(text)


@pytest.mark.asyncio
@pytest.mark.parametrize("catch_timeout", [True, False])
async def test_streamed_model_timeout_preserves_graph_recovery(tmp_path, catch_timeout):
    class StalledModel(FakeListChatModel):
        async def _astream(self, *args, **kwargs):
            yield ChatGenerationChunk(message=AIMessageChunk(content="partial"))
            # Expire the budget only after the partial chunk reached LangGraph.
            deadline.reschedule(asyncio.get_running_loop().time())
            await asyncio.Future()

    model = StalledModel(responses=["unused"])

    async def chat(state):
        try:
            async with deadline:
                await model.ainvoke(state["messages"])
        except TimeoutError:
            if not catch_timeout:
                raise
            return {"messages": [AIMessage(id="fallback", content="recovered")]}

    deadline = asyncio.timeout(None)
    graph = StateGraph(MessagesState)
    graph.add_node("chat", chat)
    graph.add_edge(START, "chat")
    graph.add_edge("chat", END)
    events = await collect(graph.compile(), tmp_path)
    assert any(
        isinstance(event, ItemUpdated)
        and event.item_kind == "message"
        and event.update.text == "partial"
        for event in events
    )
    assert not any(isinstance(event, UsageReported) for event in events)
    if not catch_timeout:
        assert events[-1].event_type == "run.failed"
        return

    failed = [event for event in events if isinstance(event, ItemFailed)]
    assert len(failed) == 1
    assert failed[0].item_kind == "message"
    assert failed[0].error.code == "langgraph_model_stream_canceled"
    assert events[-1].event_type == "run.completed"
    reducer = StreamReducer()
    for seq, event in enumerate(events, 1):
        reducer.apply(event.model_copy(update={"seq": seq}))
    failed_item = next(
        item for item in reducer.snapshot().items
        if item.item_id == failed[0].item_id and item.scope_id == failed[0].scope_id
    )
    assert failed_item.status == "failed"
    assert failed_item.error.code == "langgraph_model_stream_canceled"
    assert [part.text for part in failed_item.parts if isinstance(part, TextContent)] == ["partial"]
    completed = next(
        event
        for event in events
        if isinstance(event, ItemCompleted) and event.source.native_item_id == "fallback"
    )
    assert [ref.item_id for ref in events[-1].output_refs] == [completed.item_id]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "field,value",
    [
        ("output", '{"resources":[{"id":"public-resource"}],"ok":true}'),
        ("answer", {"resources": [], "ok": False}),
        ("answer", 0),
    ],
)
async def test_explicitly_hidden_model_preserves_final_output_and_tools(
    tmp_path,
    field,
    value,
):
    State = TypedDict("ExplicitAnswer", {field: object, "private_context": str}, total=False)
    private = '{"classification":"internal-selector","context":"not-an-answer"}'
    model = FakeListChatModel(responses=[private]).with_config(
        metadata={"conversation_visibility": "internal"}
    )

    @tool
    def lookup() -> str:
        """Return a visible ordinary business JSON tool result."""
        return '{"tool_result":"kept-public"}'

    async def select(_state):
        response = await model.ainvoke("classify this request")
        await lookup.ainvoke({})
        return {"private_context": response.content}

    child = StateGraph(State)
    child.add_node("select", select)
    child.add_edge(START, "select")
    child.add_edge("select", END)
    graph = StateGraph(State)
    graph.add_node("child", child.compile())
    graph.add_node("publish", lambda _: {field: value})
    graph.add_edge(START, "child")
    graph.add_edge("child", "publish")
    graph.add_edge("publish", END)
    compiled = graph.compile()
    events = await collect(compiled, tmp_path)
    assert events[-1].event_type == "run.completed"
    intermediate = [
        event
        for event in events
        if getattr(event, "item_kind", None) == "message"
        and event.source.metadata.get("channel") == "messages"
    ]
    assert intermediate and any(isinstance(event, ItemUpdated) for event in intermediate)
    assert all(
        event.source.metadata["conversation_visibility"] == "internal" for event in intermediate
    )
    assert all(project_conversation_item(event).visibility == "internal" for event in intermediate)
    assert all(
        event.phase == "commentary"
        for event in intermediate if event.event_type == "item.started"
    )
    public = [
        event
        for event in events
        if isinstance(event, ItemCompleted)
        and event.item_kind == "message"
        and project_conversation_item(event).visibility == "public"
    ]
    expected = extract_output({field: value})
    assert len(public) == 1
    assert public[0].parent_scope_id is None
    assert public[0].snapshot.parts == (TextContent(part_id="answer", text=expected),)
    assert await agui_text(events) == expected
    assert private not in await agui_text(events)
    tools = [
        event
        for event in events
        if isinstance(event, ItemCompleted) and event.item_kind == "tool_result"
    ]
    assert len(tools) == 1 and tools[0].snapshot.parts[0].result == '{"tool_result":"kept-public"}'
    assert project_conversation_item(tools[0]).visibility == "public"
    assert events[-1].output_refs[0].item_id == public[0].item_id


@pytest.mark.asyncio
async def test_messages_state_retains_public_streamed_business_json(tmp_path):
    expected = '{"resources":[{"id":"ordinary-json"}],"ok":true}'
    model = FakeListChatModel(responses=[expected])

    async def chat(state):
        return {"messages": [await model.ainvoke(state["messages"])]}

    builder = StateGraph(MessagesState)
    builder.add_node("chat", chat)
    builder.add_edge(START, "chat")
    builder.add_edge("chat", END)
    graph = builder.compile()
    rows = await collect(graph, tmp_path)
    deltas = [
        event for event in rows if isinstance(event, ItemUpdated) and event.item_kind == "message"
    ]
    assert deltas and all(
        project_conversation_item(event).visibility == "public" for event in deltas
    )
    assert rows.index(deltas[0]) < len(rows) - 1
    assert rows[-1].event_type == "run.completed"
    # Native v3 can emit a complete replace after token appends. Preserve that
    # existing stream contract rather than treating every delta as an append.
    assert all(event.update.text in expected or event.update.text == expected for event in deltas)
    visible_text = await agui_text(rows)
    assert visible_text == expected
    assert not any(
        event.source.metadata.get("conversation_visibility") == "internal" for event in deltas
    )


def public_texts(events):
    return [
        "".join(part.text for part in event.snapshot.parts if isinstance(part, TextContent))
        for event in events
        if isinstance(event, ItemCompleted)
        and event.item_kind == "message"
        and project_conversation_item(event).visibility == "public"
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("metadata", [
    {"conversation_visibility": "internal"},
    {"conversation_visibility": "hidden"},
    {"ksadk_output_visibility": "internal"},
])
async def test_internal_model_message_in_graph_state_cannot_be_republished(tmp_path, metadata):
    private = FakeListChatModel(responses=["private classification"]).with_config(metadata=metadata)

    async def classify(state):
        message = await private.ainvoke(state["messages"])
        return {"messages": [message]}

    graph = StateGraph(MessagesState)
    graph.add_node("classify", classify)
    graph.add_edge(START, "classify")
    graph.add_edge("classify", END)
    events = await collect(graph.compile(), tmp_path)
    assert events[-1].event_type == "run.completed"
    assert any(
        isinstance(event, ItemCompleted) and event.item_kind == "message"
        and project_conversation_item(event).visibility != "public"
        for event in events
    )
    assert public_texts(events) == []
    assert await agui_text(events) == ""
    assert not events[-1].output_refs


@pytest.mark.asyncio
async def test_checkpoint_answer_is_published_only_on_a_current_root_write(tmp_path):
    class State(MessagesState, total=False):
        output: str
        answer: str

    async def respond(state):
        question = state["messages"][-1].content
        if question == "store":
            return {"output": "original"}
        assert state["output"] == "original"
        if question == "repeat":
            return {"output": state["output"]}
        if question == "alternate":
            return {"answer": "new answer"}
        if question == "message":
            return {"messages": [AIMessage(content="new message")]}
        return {}

    graph = StateGraph(State)
    graph.add_node("respond", respond)
    graph.add_edge(START, "respond")
    graph.add_edge("respond", END)
    runner = LangGraphRunner(SimpleNamespace(), str(tmp_path))
    runner._agent = graph.compile(checkpointer=InMemorySaver())
    try:
        turns = [
            ("store", ["original"]),
            ("repeat", ["original"]),
            ("empty", []),
            ("alternate", ["new answer"]),
            ("message", ["new message"]),
            ("empty", []),
        ]
        for index, (question, expected) in enumerate(turns):
            events = [
                event
                async for event in runner.stream_canonical_events({
                    "input": question, "session_id": "same", "run_id": f"turn-{index}",
                })
            ]
            assert events[-1].event_type == "run.completed"
            assert public_texts(events) == expected, question
            assert len(events[-1].output_refs) == len(expected)
    finally:
        await runner.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "kind,expected",
    [
        ("message", ["root reply"]),
        ("output", ["root output"]),
        ("stream", ["root stream"]),
        ("delegate", ["child reply"]),
        ("copy", ["child reply"]),
        ("ignore", []),
        ("hidden", []),
    ],
)
async def test_nested_trace_owns_the_reply_only_when_selected_by_the_root(tmp_path, kind, expected):
    class State(MessagesState, total=False):
        output: str

    async def nested(state):
        model = FakeListChatModel(responses=["child reply"])
        if kind == "hidden":
            model = model.with_config(metadata={"conversation_visibility": "internal"})
        return {"messages": [await model.ainvoke(state["messages"])]}

    inner = StateGraph(MessagesState)
    inner.add_node("nested", nested)
    inner.add_edge(START, "nested")
    inner.add_edge("nested", END)
    child = inner.compile()

    async def parent(state):
        result = await child.ainvoke(state)
        if kind == "ignore":
            return {}
        if kind == "output":
            return {"output": "root output"}
        if kind == "copy":
            return {"output": "child reply"}
        if kind == "message":
            return {"messages": [AIMessage(content="root reply")]}
        if kind == "stream":
            model = FakeListChatModel(responses=["root stream"])
            return {"messages": [await model.ainvoke(state["messages"])]}
        return {"messages": [result["messages"][-1]]}

    outer = StateGraph(State)
    outer.add_node("parent", parent)
    outer.add_edge(START, "parent")
    outer.add_edge("parent", END)
    events = await collect(outer.compile(), tmp_path)
    assert events[-1].event_type == "run.completed"
    projection = RuntimeConversationProjection("answer-contract", profile="flat-v1")
    visible = [
        item.payload["text"] for event in events
        if (item := projection.apply(event)) is not None
        and item.kind == "assistant_text" and item.operation == "completed"
        and item.visibility == "public"
    ]
    assert visible == expected
    refs = {(ref.scope_id, ref.item_id) for ref in events[-1].output_refs}
    assert len(refs) == len(expected)
    assert [
        "".join(p.text for p in event.snapshot.parts if isinstance(p, TextContent))
        for event in events
        if isinstance(event, ItemCompleted) and (event.scope_id, event.item_id) in refs
    ] == expected
    if kind in {"delegate", "copy"}:
        assert public_texts(events) == expected


def test_snapshot_answer_schema_detection():
    def schema(properties):
        return SimpleNamespace(
            get_output_schema=lambda: SimpleNamespace(
                model_json_schema=lambda: {"properties": properties}
            )
        )

    def unavailable():
        raise ValueError("custom schema cannot be exported")

    assert not has_explicit_answer_field(SimpleNamespace())
    assert not has_explicit_answer_field(SimpleNamespace(get_output_schema=unavailable))
    assert not has_explicit_answer_field(schema(None))
    assert not has_explicit_answer_field(schema({"private_context": {}}))
    assert has_explicit_answer_field(schema({"output": {}, "messages": {}}))
    assert has_explicit_answer_field(schema({"answer": {}}))


@pytest.mark.asyncio
@pytest.mark.parametrize("field", ["output", "answer"])
async def test_answer_only_graph_does_not_infer_privacy_from_fields_or_json(tmp_path, field):
    State = TypedDict("AnswerOnly", {field: str}, total=False)
    expected = '{"classification":"business result"}'
    model = FakeListChatModel(responses=[expected])

    async def answer(_state):
        response = await model.ainvoke("question")
        return {field: response.content}

    graph = StateGraph(State)
    graph.add_node("answer", answer)
    graph.add_edge(START, "answer")
    graph.add_edge("answer", END)
    events = await collect(graph.compile(), tmp_path)
    assert await agui_text(events) == expected
    deltas = [e for e in events if isinstance(e, ItemUpdated) and e.op == "append"]
    assert len(deltas) > 1
    assert all(project_conversation_item(e).visibility == "public" for e in deltas)


@pytest.mark.asyncio
@pytest.mark.parametrize("field", ["output", "answer"])
@pytest.mark.parametrize("hidden_metadata", [
    {"conversation_visibility": "internal"},
    {"conversation_visibility": "hidden"},
    {"ksadk_output_visibility": "internal"},
])
async def test_answer_only_subgraph_streams_once_and_keeps_explicit_visibility(
    tmp_path, field, hidden_metadata,
):
    State = TypedDict("AnswerOnly", {field: str}, total=False)
    expected = "public streamed answer"
    private = FakeListChatModel(responses=["private classifier"]).with_config(
        metadata=hidden_metadata,
    )
    public = FakeListChatModel(responses=[expected], sleep=0.001)

    async def classify(_state):
        await private.ainvoke("classify")
        return {}

    async def answer(_state):
        response = await public.ainvoke("answer")
        return {field: response.content}

    child = StateGraph(State)
    child.add_node("answer", answer)
    child.add_edge(START, "answer")
    child.add_edge("answer", END)
    parent = StateGraph(State)
    parent.add_node("classify", classify)
    parent.add_node("child", child.compile())
    parent.add_edge(START, "classify")
    parent.add_edge("classify", "child")
    parent.add_edge("child", END)
    events = await collect(parent.compile(), tmp_path)
    deltas = [e for e in events if isinstance(e, ItemUpdated)
              and e.item_kind == "message" and e.op == "append"
              and project_conversation_item(e).visibility == "public"]
    assert len(deltas) > 1
    assert "".join(e.update.text for e in deltas) == expected
    assert await agui_text(events) == expected
    public_answers = [e for e in events if isinstance(e, ItemCompleted)
                      and e.item_kind == "message"
                      and project_conversation_item(e).visibility == "public"]
    assert len(public_answers) == 1
    assert events[-1].event_type == "run.completed"
    assert events[-1].output_refs[0].item_id == public_answers[0].item_id


@pytest.mark.parametrize(
    "metadata,expected",
    [
        ({"visibility": "internal"}, "internal"),
        ({"visibility": "hidden"}, "hidden"),
        ({"visibility": "hidden", "conversation_visibility": "internal"}, "internal"),
        ({}, "public"),
    ],
)
def test_known_message_kind_respects_authoritative_visibility(metadata, expected):
    from ksadk.events.canonical import SourceRef
    from ksadk.events.content import ContentSnapshot

    event = ItemCompleted(
        schema_version=2,
        event_id="visibility",
        seq=1,
        timestamp=1,
        run_id="run",
        scope_id="scope",
        source=SourceRef(framework="langgraph", metadata=metadata),
        item_id="message",
        item_kind="message",
        snapshot=ContentSnapshot(parts=(TextContent(part_id="text", text='{"business":true}'),)),
    )
    item = project_conversation_item(event)
    assert item.visibility == expected
    assert item.payload["text"] == '{"business":true}'


@pytest.mark.asyncio
async def test_explicit_output_recovers_after_canceled_model_message(tmp_path):
    class State(MessagesState):
        output: str

    deadline = asyncio.timeout(None)

    class StalledModel(FakeListChatModel):
        async def _astream(self, *args, **kwargs):
            yield ChatGenerationChunk(message=AIMessageChunk(content="partial"))
            deadline.reschedule(asyncio.get_running_loop().time())
            await asyncio.Future()

    model = StalledModel(responses=["unused"])

    async def chat(state):
        try:
            async with deadline:
                await model.ainvoke(state["messages"])
        except TimeoutError:
            return {"output": "recovered"}

    graph = StateGraph(State)
    graph.add_node("chat", chat)
    graph.add_edge(START, "chat")
    graph.add_edge("chat", END)
    events = await collect(graph.compile(), tmp_path)
    failed = next(event for event in events if isinstance(event, ItemFailed))
    assert failed.error.code == "langgraph_model_stream_canceled"
    reducer = StreamReducer()
    for seq, event in enumerate(events, 1):
        reducer.apply(event.model_copy(update={"seq": seq}))
    failed_item = next(
        item for item in reducer.snapshot().items
        if item.item_id == failed.item_id and item.scope_id == failed.scope_id
    )
    assert failed_item.status == "failed"
    assert failed_item.error.code == "langgraph_model_stream_canceled"
    assert [part.text for part in failed_item.parts if isinstance(part, TextContent)] == ["partial"]
    assert any(isinstance(event, ItemUpdated) and event.item_id == failed.item_id
               and isinstance(event.update, TextContent) and event.update.text == "partial"
               for event in events)
    assert events[-1].event_type == "run.completed"
    refs = {(ref.scope_id, ref.item_id) for ref in events[-1].output_refs}
    answers = [event for event in events if isinstance(event, ItemCompleted)
               and (event.scope_id, event.item_id) in refs]
    assert [part.text for answer in answers for part in answer.snapshot.parts
            if isinstance(part, TextContent)] == ["recovered"]


def multi_step_recovery_graph(prior, outcome="recover"):
    from langgraph.config import get_stream_writer

    class State(MessagesState):
        output: str

    deadline = asyncio.timeout(None)
    good = FakeListChatModel(responses=["answer"])

    class StalledModel(FakeListChatModel):
        async def _astream(self, *args, **kwargs):
            yield ChatGenerationChunk(message=AIMessageChunk(content="partial"))
            deadline.reschedule(asyncio.get_running_loop().time())
            await asyncio.Future()

    stalled = StalledModel(responses=["unused"])

    async def first(state):
        if prior == "writer":
            get_stream_writer()("checking...")
            return {}
        return {"messages": [await good.ainvoke(state["messages"])]}

    async def second(state):
        if outcome == "success":
            return {"output": "different explicit answer"}
        try:
            async with deadline:
                await stalled.ainvoke(state["messages"])
        except TimeoutError:
            if outcome == "unhandled":
                raise
            return {"output": "recovered"} if outcome == "recover" else {}

    builder = StateGraph(State)
    builder.add_node("first", first)
    builder.add_node("second", second)
    builder.add_edge(START, "first")
    builder.add_edge("first", "second")
    builder.add_edge("second", END)
    return builder.compile()


@pytest.mark.asyncio
@pytest.mark.parametrize("prior", ["model", "writer"])
async def test_multistep_recovery_refs_select_explicit_answer_and_keep_trace(tmp_path, prior):
    events = await collect(multi_step_recovery_graph(prior), tmp_path)
    reducer = StreamReducer()
    for seq, event in enumerate(events, 1):
        reducer.apply(event.model_copy(update={"seq": seq}))
    projection = reducer.snapshot()
    failed = next(item for item in projection.items if item.status == "failed")
    assert failed.error.code == "langgraph_model_stream_canceled"
    assert [part.text for part in failed.parts if isinstance(part, TextContent)] == ["partial"]
    assert any(item.status == "completed" and any(
        isinstance(part, TextContent)
        and part.text == ("answer" if prior == "model" else "checking...")
        for part in item.parts
    ) for item in projection.items)
    refs = {(ref.scope_id, ref.item_id) for ref in events[-1].output_refs}
    assert events[-1].event_type == "run.completed"
    assert len(refs) == 1
    assert [part.text for item in projection.items if (item.scope_id, item.item_id) in refs
            for part in item.parts if isinstance(part, TextContent)] == ["recovered"]


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome", ["success", "no_output", "unhandled"])
async def test_multistep_controls_preserve_answer_priority_and_failures(tmp_path, outcome):
    events = await collect(multi_step_recovery_graph("model", outcome), tmp_path)
    if outcome == "unhandled":
        assert events[-1].event_type == "run.failed"
        return
    refs = {(ref.scope_id, ref.item_id) for ref in events[-1].output_refs}
    assert [part.text for event in events if isinstance(event, ItemCompleted)
            and (event.scope_id, event.item_id) in refs
            for part in event.snapshot.parts if isinstance(part, TextContent)] == ["answer"]


@pytest.mark.asyncio
async def test_parallel_canceled_message_keeps_good_branch_output(tmp_path):
    class State(MessagesState):
        output: str

    deadline = asyncio.timeout(None)
    good = FakeListChatModel(responses=["good"])

    class StalledModel(FakeListChatModel):
        async def _astream(self, *args, **kwargs):
            yield ChatGenerationChunk(message=AIMessageChunk(content="partial"))
            deadline.reschedule(asyncio.get_running_loop().time())
            await asyncio.Future()

    stalled = StalledModel(responses=["unused"])

    async def canceled(state):
        try:
            async with deadline:
                await stalled.ainvoke(state["messages"])
        except TimeoutError:
            return {}

    async def completed(state):
        return {"messages": [await good.ainvoke(state["messages"])]}

    graph = StateGraph(State)
    graph.add_node("canceled", canceled)
    graph.add_node("completed", completed)
    graph.add_edge(START, "canceled")
    graph.add_edge(START, "completed")
    graph.add_edge("canceled", END)
    graph.add_edge("completed", END)
    events = await collect(graph.compile(), tmp_path)
    assert events[-1].event_type == "run.completed"
    assert any(isinstance(event, ItemFailed) for event in events)
    refs = {(ref.scope_id, ref.item_id) for ref in events[-1].output_refs}
    assert [part.text for event in events if isinstance(event, ItemCompleted)
            and (event.scope_id, event.item_id) in refs
            for part in event.snapshot.parts if isinstance(part, TextContent)] == ["good"]
