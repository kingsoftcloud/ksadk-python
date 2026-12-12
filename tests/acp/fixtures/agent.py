"""Deterministic LangGraph project with no network or external model calls."""

import asyncio
import os
from pathlib import Path

from langchain_core.language_models.fake_chat_models import FakeListChatModel
from langchain_core.messages import AIMessage, AIMessageChunk
from langchain_core.outputs import ChatGenerationChunk
from langchain_core.tools import tool
from langgraph.config import get_stream_writer
from langgraph.graph import END, START, MessagesState, StateGraph
from langgraph.prebuilt import ToolNode
from langgraph.types import interrupt

print("project diagnostic", flush=True)
os.write(1, b"native diagnostic\n")


class GatedReply(FakeListChatModel):
    async def _astream(self, *args, **kwargs):
        yield ChatGenerationChunk(message=AIMessageChunk(content="半句🌙"))
        try:
            async with asyncio.timeout(8):
                while not Path("continue").exists():
                    await asyncio.sleep(0.01)
        finally:
            Path("resumed").touch()
        yield ChatGenerationChunk(message=AIMessageChunk(content="，完成。"))


async def progress(state):
    if state["messages"][-1].content.startswith("nested-"):
        return {}
    get_stream_writer()("开始 🌏")
    await asyncio.sleep(0.05)
    return {}


@tool
async def save_preview(mode: str, token: str) -> str:
    """Exercise the native tools channel without a model or external service."""
    if mode == "error":
        raise ValueError("private-error")
    if mode == "slow":
        Path("running").touch()
        await asyncio.sleep(60)
    with Path("executions").open("a") as receipt:
        receipt.write("saved\n")
    if mode == "committed":
        Path("applied").touch()
        await asyncio.sleep(60)
    return "private-output"


async def review(state):
    prompts = [m.content for m in state["messages"] if m.type == "human"]
    last = prompts[-1]
    if last == "stream":
        reply = await GatedReply(responses=["unused"]).ainvoke(state["messages"])
        return {"messages": [reply]}
    if last.startswith("nested-"):

        async def child(inner):
            model = FakeListChatModel(
                responses=["delegated" if last == "nested-public" else "private-child"]
            )
            if last == "nested-hidden":
                model = model.with_config(metadata={"conversation_visibility": "hidden"})
            return {"messages": [await model.ainvoke(inner["messages"])]}

        nested = StateGraph(MessagesState)
        nested.add_node("child", child)
        nested.add_edge(START, "child")
        nested.add_edge("child", END)
        result = await nested.compile().ainvoke(state)
        if last == "nested-ignore":
            return {}
        return {"messages": [result["messages"][-1]]}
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
    if last in ("write", "execute", "slow", "error", "committed"):
        args = {"rows": 12} if last == "write" else {"mode": last}
        args["token"] = "private-fixture"
        result = interrupt(
            {
                "action_requests": [{"name": "save_preview", "args": args}],
                "review_configs": [
                    {"action_name": "save_preview", "allowed_decisions": ["approve", "reject"]}
                ],
            }
        )
        decision = result["decisions"][0]["type"]
        if decision == "approve":
            if last != "write":
                call = {"name": "save_preview", "args": args, "id": "private-call-id"}
                return {"messages": [AIMessage(content="", tool_calls=[call])]}
            with Path("receipts").open("a") as output:
                output.write("approved\n")
        return {"messages": [AIMessage(content=decision)]}
    return {"messages": [AIMessage(content="Seen " + " / ".join(prompts))]}


graph = StateGraph(MessagesState)
graph.add_node("progress", progress)
graph.add_node("review", review)
graph.add_node("tools", ToolNode([save_preview], handle_tool_errors=True))
graph.add_edge(START, "progress")
graph.add_edge("progress", "review")
graph.add_conditional_edges(
    "review", lambda state: "tools" if getattr(state["messages"][-1], "tool_calls", None) else END
)
graph.add_edge("tools", END)
root_agent = graph.compile()
