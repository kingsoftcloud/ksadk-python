"""Resolve real child checkpoints, including the non-streaming invocation path."""

from types import SimpleNamespace

import pytest
from langchain_core.messages import AIMessage
from langgraph.checkpoint.memory import MemorySaver
from langgraph.graph import END, START, MessagesState, StateGraph
from langgraph.types import interrupt

from ksadk.runners.langgraph_runner import LangGraphRunner


def build_graph(saver, completed):
    def review(state):
        answer = interrupt("answer?")
        completed.append(answer)
        return {"messages": [AIMessage(content=f"answer:{answer}")]}

    child = StateGraph(MessagesState)
    child.add_node("review", review)
    child.add_edge(START, "review")
    child.add_edge("review", END)
    parent = StateGraph(MessagesState)
    parent.add_node("child", child.compile())
    parent.add_edge(START, "child")
    parent.add_edge("child", END)
    return parent.compile(checkpointer=saver)


@pytest.mark.parametrize("force_graph_invoke", [False, True])
async def test_child_resume_returns_committed_terminal_checkpoint(force_graph_invoke):
    saver = MemorySaver()
    completed = []
    graph = build_graph(saver, completed)
    config = {"configurable": {"thread_id": "child-resume"}}
    await graph.ainvoke({"messages": [("human", "question")]}, config)
    root = await graph.aget_state(config, subgraphs=True)
    child = root.tasks[0].state
    original = dict(child.config["configurable"])
    assert original["checkpoint_ns"]
    assert child.next == ("review",)
    assert completed == []

    # A new graph/Runner must use the saved address, not process-local graph state.
    runner = LangGraphRunner(
        SimpleNamespace(entry_point="agent.py", agent_variable="graph"), "."
    )
    runner._agent = build_graph(saver, completed)
    result = await runner.invoke({
        "session_id": "child-resume", "checkpoint_resume": True,
        "resume_payload_provided": True, "input": "yes",
        "framework_ref": {"langgraph": original},
        "_ksadk_force_graph_invoke": force_graph_invoke,
    })
    assert result["output"] == "answer:yes"
    assert completed == ["yes"]
    metadata = result["metadata"]["agentengine"]
    restored_ref = metadata["framework_ref"]["langgraph"]
    assert restored_ref["thread_id"] == original["thread_id"]
    # The parent has consumed the child interrupt. Its durable root is now terminal.
    assert restored_ref["checkpoint_ns"] == ""
    assert restored_ref["checkpoint_id"] != original["checkpoint_map"][""]
    assert restored_ref["checkpoint_id"] != original["checkpoint_id"]
    committed = await runner._agent.aget_state({"configurable": restored_ref})
    assert committed.config["configurable"]["checkpoint_id"] == restored_ref["checkpoint_id"]
    assert committed.next == () and not committed.interrupts
    assert metadata["is_terminal"] is True
