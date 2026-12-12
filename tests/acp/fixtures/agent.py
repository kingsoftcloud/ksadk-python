"""Deterministic local LangGraph project for subprocess tests. Never calls a model."""

import asyncio
import os
from pathlib import Path

from langchain_core.messages import AIMessage
from langgraph.config import get_stream_writer
from langgraph.graph import END, START, MessagesState, StateGraph
from langgraph.types import interrupt

print("project diagnostic", flush=True)
os.write(1, b"native diagnostic\n")


async def progress(state):
    get_stream_writer()("开始 🌏")
    await asyncio.sleep(0.05)
    return {}


async def review(state):
    prompts = [m.content for m in state["messages"] if m.type == "human"]
    last = prompts[-1]
    if last == "wait":
        Path("waiting").touch()
        try:
            await asyncio.sleep(60)
        finally:
            Path("stopped").touch()
    if last == "fail":
        raise RuntimeError("private-failure-detail")
    if last == "form":
        interrupt("A form is not an approval")
    if last == "write":
        result = interrupt(
            {
                "action_requests": [
                    {"name": "save_preview", "args": {"rows": 12, "token": "private-fixture"}}
                ],
                "review_configs": [
                    {"action_name": "save_preview", "allowed_decisions": ["approve", "reject"]}
                ],
            }
        )
        decision = result["decisions"][0]["type"]
        if decision == "approve":
            with Path("receipts").open("a") as output:
                output.write("approved\n")
        return {"messages": [AIMessage(content=decision)]}
    return {"messages": [AIMessage(content="Seen " + " / ".join(prompts))]}


graph = StateGraph(MessagesState)
graph.add_node("progress", progress)
graph.add_node("review", review)
graph.add_edge(START, "progress")
graph.add_edge("progress", "review")
graph.add_edge("review", END)
root_agent = graph.compile()
