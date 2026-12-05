"""Conversation summaries must reach the model without checkpoint duplication."""

from types import SimpleNamespace

import pytest
from langchain_core.language_models.fake_chat_models import FakeMessagesListChatModel
from langchain_core.messages import AIMessage
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.graph import END, START, MessagesState, StateGraph

from ksadk.conversations.runtime_input import _build_runner_request_payload
from ksadk.conversations.runtime_persistence import append_conversation_event
from ksadk.conversations.runtime_preparation import _refresh_history, build_run_input
from ksadk.runners.langgraph_runner import LangGraphRunner
from ksadk.runtime_context import PlatformInvocationContext
from ksadk.sessions import InMemorySessionService


@pytest.mark.parametrize("with_hook", [False, True])
@pytest.mark.parametrize("kind", ["create_agent", "stategraph", "operator_add", "last_value"])
@pytest.mark.parametrize("checkpoint", [False, True])
@pytest.mark.parametrize("full_history", [False, True])
async def test_auto_compaction_reaches_model_with_or_without_checkpoint(
    tmp_path,
    monkeypatch,
    checkpoint,
    full_history,
    kind,
    with_hook,
):
    import operator
    from typing import Annotated, TypedDict

    from langchain.agents import create_agent
    from langchain_core.callbacks import BaseCallbackHandler

    from ksadk.runners.langchain_runner import LangChainRunner

    monkeypatch.setenv("KSADK_LANGGRAPH_AUTO_CHECKPOINT", "0")
    monkeypatch.setenv("COMPACTION_DISABLE_SEMANTIC", "1")
    captured = []

    async def model_node(state):
        messages = state["messages"]
        captured.append(messages)
        model = FakeMessagesListChatModel(responses=[AIMessage(content="answer")])
        return {"messages": [await model.ainvoke(messages)]}

    builder = StateGraph(MessagesState)
    builder.add_node("model", model_node)
    builder.add_edge(START, "model")
    builder.add_edge("model", END)
    active = (LangChainRunner if kind == "create_agent" else LangGraphRunner)(
        SimpleNamespace(
            type=SimpleNamespace(value="langchain" if kind == "create_agent" else "langgraph")
        ),
        str(tmp_path),
    )

    saver = InMemorySaver() if checkpoint else False
    if kind == "operator_add":

        class State(TypedDict):
            messages: Annotated[list, operator.add]

        builder = StateGraph(State)
        builder.add_node("model", model_node)
        builder.add_edge(START, "model")
        builder.add_edge("model", END)
    if kind == "last_value":

        class PlainState(TypedDict):
            messages: list

        builder = StateGraph(PlainState)
        builder.add_node("model", model_node)
        builder.add_edge(START, "model")
        builder.add_edge("model", END)
    if kind == "create_agent":

        class Capture(BaseCallbackHandler):
            def on_chat_model_start(self, serialized, messages, **kwargs):
                captured.extend(messages)

        model = FakeMessagesListChatModel(
            responses=[AIMessage(content="answer") for _ in range(8)], callbacks=[Capture()]
        )
        active._agent = create_agent(model, checkpointer=saver)
    else:
        active._agent = builder.compile(checkpointer=saver)
    if with_hook:
        active._module = SimpleNamespace(
            ksadk_prepare_state=lambda data, context: {
                "query": data["input"],
                "messages": [
                    {"role": "user", "content": row["content"]}
                    for row in context["history"]
                    if row["role"] == "user"
                ],
            }
        )
    service = InMemorySessionService()

    def provider():
        return service

    all_messages, counts, checkpoints = [], [], []
    for i in range(8):
        text = f"question-{i}:" + "x" * 1800
        all_messages.append({"role": "user", "content": text})
        prepared = await build_run_input(
            agent_id="agent",
            user_id="user",
            session_id="session",
            messages=all_messages if full_history else all_messages[-1:],
            invocation_id=f"turn-{i}",
            model="fixture",
            model_metadata={"context_window": 2000, "max_output_tokens": 200},
            runtime_type="langgraph",
            runner=active,
            session_service_provider=provider,
        )
        data = _build_runner_request_payload(
            prepared=prepared,
            model="fixture",
            runtime_context=PlatformInvocationContext(
                agent_id="agent",
                user_id="user",
                session_id="session",
                history=[],
                input_content=[],
                input_messages=[],
                input_parts=[],
                attachments=[],
                attachment_results=[],
                current_attachments=[],
                current_attachment_results=[],
                has_current_files=False,
                runner_type="langgraph",
            ),
            runner=active,
        )
        await active.invoke({**data, "_ksadk_force_graph_invoke": True})
        assert captured[-1][-1].content == text
        assert sum(m.content == text for m in captured[-1]) == 1
        if prepared.compaction_triggered:
            checkpoints.append(i)
            # The summary itself may quote old text; old user messages must be gone.
            assert all(
                m.content != all_messages[0]["content"] for m in captured[-1] if m.type == "human"
            )
        if not checkpoints:
            assert [m.content for m in captured[-1]] == [m["content"] for m in all_messages]
        counts.append(len(captured[-1]))
        await append_conversation_event(
            session_id="session",
            author="agent",
            role="model",
            event_type="assistant_message",
            text="answer",
            invocation_id=f"turn-{i}",
            session_service_provider=provider,
        )
        all_messages.append({"role": "assistant", "content": "answer"})
    assert checkpoints
    assert counts[-1] < counts[3] + 3
    # Refresh after emergency compaction uses the same source/boundary rules.
    refreshed = await _refresh_history(prepared, session_service_provider=provider)
    assert (
        refreshed.langgraph_model_context["history"] == prepared.langgraph_model_context["history"]
    )


def test_checkpoint_hook_keeps_ksadk_compaction_for_integrated_graph(tmp_path):
    from ksadk.context_engine.capabilities import capabilities_for_runner

    builder = StateGraph(MessagesState)
    builder.add_node("node", lambda state: {})
    builder.add_edge(START, "node")
    builder.add_edge("node", END)
    active = LangGraphRunner(
        SimpleNamespace(type=SimpleNamespace(value="langgraph")), str(tmp_path)
    )
    active._agent = builder.compile(checkpointer=InMemorySaver())
    active._module = SimpleNamespace(ksadk_prepare_state=lambda payload, context: payload)
    active._managed_checkpoint_state = "ready"
    assert capabilities_for_runner(active).compaction_owner == "ksadk"


async def test_initial_request_history_survives_next_current_only_turn(monkeypatch):
    service = InMemorySessionService()
    active = SimpleNamespace(uses_ksadk_model_context=lambda: True)
    await build_run_input(
        agent_id="agent",
        user_id="user",
        session_id="seeded",
        messages=[
            {"role": "user", "content": "original task"},
            {"role": "assistant", "content": "original answer"},
            {"role": "user", "content": "follow up"},
        ],
        runner=active,
        runtime_type="langgraph",
        session_service_provider=lambda: service,
    )
    prepared = await build_run_input(
        agent_id="agent",
        user_id="user",
        session_id="seeded",
        messages=[{"role": "user", "content": "next turn"}],
        runner=active,
        runtime_type="langgraph",
        session_service_provider=lambda: service,
    )
    assert [m["content"] for m in prepared.langgraph_model_context["history"]] == [
        "original task",
        "original answer",
        "follow up",
    ]


async def test_hosted_planner_selection_is_used_by_model_projection(monkeypatch):
    from ksadk.context_engine.hosted_pipeline import assembled_to_payload
    from ksadk.conversations.runtime_input import _assembled_input

    monkeypatch.setenv("KSADK_CONTEXT_ENGINE_V2_ENABLED", "1")
    service = InMemorySessionService()
    active = SimpleNamespace(uses_ksadk_model_context=lambda: True)
    prepared = await build_run_input(
        agent_id="agent",
        user_id="user",
        session_id="hosted",
        messages=[
            {"role": "user", "content": "old" * 1200},
            {"role": "assistant", "content": "old answer"},
            {"role": "user", "content": "current"},
        ],
        runner=active,
        runtime_type="langgraph",
        session_service_provider=lambda: service,
        prompt_integration_mode="ksadk_hosted",
        agent_system="Be helpful",
        agent_max_input_tokens=1000,
        memory_recall_enabled=False,
    )
    assert prepared.assembled_input is not None
    assert (
        prepared.langgraph_model_context["history"]
        == assembled_to_payload(_assembled_input(prepared))["history"]
    )
    refreshed = await _refresh_history(prepared, session_service_provider=lambda: service)
    assert (
        refreshed.langgraph_model_context["history"]
        == assembled_to_payload(_assembled_input(refreshed))["history"]
    )


@pytest.mark.parametrize("checkpoint", [False, True])
async def test_native_graph_emergency_compaction_refreshes_retry_input(
    tmp_path, monkeypatch, checkpoint
):
    from ksadk.conversations.runtime_invocation import invoke_conversation_once

    monkeypatch.setenv("KSADK_LANGGRAPH_AUTO_CHECKPOINT", "0")
    monkeypatch.setenv("COMPACTION_DISABLE_SEMANTIC", "1")
    received = []

    async def chat(state):
        received.append(list(state["messages"]))
        if len(received) == 1:
            raise RuntimeError("prompt too long: maximum context length exceeded")
        model = FakeMessagesListChatModel(responses=[AIMessage(content="retry succeeded")])
        return {"messages": [await model.ainvoke(state["messages"])]}

    builder = StateGraph(MessagesState)
    builder.add_node("chat", chat)
    builder.add_edge(START, "chat")
    builder.add_edge("chat", END)
    active = LangGraphRunner(
        SimpleNamespace(type=SimpleNamespace(value="langgraph")), str(tmp_path)
    )
    active._agent = builder.compile(checkpointer=InMemorySaver() if checkpoint else False)
    service = InMemorySessionService()
    messages = []
    for index in range(8):
        messages.extend(
            [
                {"role": "user", "content": f"old-{index}:" + "x" * 1000},
                {"role": "assistant", "content": "old answer"},
            ]
        )
    messages.append({"role": "user", "content": "current"})
    _, result = await invoke_conversation_once(
        runner=active,
        agent_id="agent",
        user_id="user",
        session_id="retry",
        messages=messages,
        model="fixture",
        model_metadata={"context_window": 1000000, "max_output_tokens": 200},
        prepare_runner=lambda r, m: None,
        session_service_provider=lambda: service,
    )
    assert result["output_text"] == "retry succeeded"
    assert len(received) == 2
    assert len(received[1]) < len(received[0])
    assert sum(m.content == "current" for m in received[1]) == 1
    assert not any(m.type == "human" and m.content == messages[0]["content"] for m in received[1])
    events = await service.get_events("retry")
    assert any(event.event_type == "context_checkpoint" for event in events)
