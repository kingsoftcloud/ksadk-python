"""Chat Completions reasoning must reach the v3 stream without changing graph results."""

import json
from types import SimpleNamespace

import httpx
import pytest
from langchain_core.messages import AIMessageChunk
from langchain_core.messages.block_translators import get_translator
from langgraph.graph import END, START, MessagesState, StateGraph

from ksadk.events.adapters import _langgraph_openai as bridge
from ksadk.events.canonical import ItemCompleted, ItemStarted, RunCompleted
from ksadk.runners.langgraph_runner import LangGraphRunner
from ksadk.runners.patch_langchain import apply_patch


@pytest.mark.asyncio
@pytest.mark.parametrize("reasoning,tool", [(True, False), (True, True), (False, False)])
async def test_openai_graph_streams_reasoning_once_without_changing_node_output(reasoning, tool):
    chat = pytest.importorskip("langchain_openai").ChatOpenAI
    apply_patch()
    calls = []
    replies = []
    tool_call = {
        "id": "call-1",
        "index": 0,
        "type": "function",
        "function": {"name": "lookup", "arguments": '{"value": 2}'},
    }

    def mock(request):
        calls.append(request)
        chunks = [{"role": "assistant"}]
        if reasoning:
            chunks.extend([{"reasoning_content": "Test "}, {"reasoning_content": "trace"}])
        chunks.extend([{"tool_calls": [tool_call]} if tool else {"content": "Answer"}, {}])
        frames = []
        for delta in chunks:
            finish = None if delta else ("tool_calls" if tool else "stop")
            frames.append(
                "data: "
                + json.dumps(
                    {
                        "id": "chatcmpl-qa",
                        "object": "chat.completion.chunk",
                        "model": "test",
                        "created": 123,
                        "choices": [{"delta": delta, "index": 0, "finish_reason": finish}],
                    }
                )
            )
        return httpx.Response(
            200,
            text="\n\n".join([*frames, "data: [DONE]", ""]),
            headers={"content-type": "text/event-stream"},
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(mock)) as client:
        model = chat(
            model="test", streaming=True, api_key="test", http_async_client=client, max_retries=0
        )

        async def respond(state, config):
            reply = await model.ainvoke(state["messages"], config=config)
            replies.append(reply)
            return {"messages": [reply]}

        graph = StateGraph(MessagesState)
        graph.add_node("respond", respond)
        graph.add_edge(START, "respond")
        graph.add_edge("respond", END)
        runner = LangGraphRunner(
            SimpleNamespace(entry_point="app.py", agent_variable="root_agent"), "."
        )
        runner._agent = graph.compile()
        events = [
            event
            async for event in runner.stream_canonical_events(
                {"run_id": "openai-run", "session_id": "s", "input": "hello"}
            )
        ]

    assert isinstance(events[-1], RunCompleted)
    assert len(calls) == len(replies) == 1
    starts = [e.item_kind for e in events if isinstance(e, ItemStarted) and e.item_kind != "data"]
    assert starts == (["reasoning"] if reasoning else []) + ["tool_call" if tool else "message"]
    traces = [
        e.snapshot for e in events if isinstance(e, ItemCompleted) and e.item_kind == "reasoning"
    ]
    assert ["".join(p.text for p in s.parts) for s in traces] == (
        ["Test trace"] if reasoning else []
    )
    reply = replies[0]
    assert reply.additional_kwargs.get("reasoning_content") == ("Test trace" if reasoning else None)
    if tool:
        assert reply.tool_calls[0]["args"] == {"value": 2}
        assert reply.content == [
            {"type": "tool_call", "id": "call-1", "name": "lookup", "args": {"value": 2}}
        ]
    else:
        assert reply.content == [{"type": "text", "text": "Answer", "index": 0}]


def test_translator_preserves_outside_calls_and_provider_overrides(monkeypatch):
    probe = AIMessageChunk(content="text", additional_kwargs={"reasoning_content": "trace"})
    original = get_translator("openai")["translate_content_chunk"]
    expected = original(probe)
    bridge.install_openai_reasoning()
    current = get_translator("openai")["translate_content_chunk"]
    assert current(probe) == expected
    bridge.install_openai_reasoning()
    assert get_translator("openai")["translate_content_chunk"] is current
    monkeypatch.setattr(
        bridge, "get_translator", lambda _: {"translate_content_chunk": lambda _: []}
    )
    monkeypatch.setattr(
        bridge, "register_translator", lambda *_: pytest.fail("custom provider overwritten")
    )
    bridge.install_openai_reasoning()


def test_native_reasoning_and_non_text_chunks_are_not_duplicated(monkeypatch):
    bridge.install_openai_reasoning()
    translate = get_translator("openai")["translate_content_chunk"]
    monkeypatch.setattr(bridge, "_native_run", lambda: True)
    original = {"type": "reasoning", "reasoning": "native"}
    chunk = AIMessageChunk(content=[original], additional_kwargs={"reasoning_content": "raw"})
    assert all(block.get("reasoning") != "raw" for block in translate(chunk))
    plain = AIMessageChunk(content="answer", additional_kwargs={"reasoning_content": ""})
    assert translate(plain) == [{"type": "text", "text": "answer"}]
    message = AIMessageChunk(content=[original], additional_kwargs={"reasoning_content": "raw"})
    bridge.restore_openai_message(SimpleNamespace(generations=[[SimpleNamespace(message=message)]]))
    assert message.content == [original]
