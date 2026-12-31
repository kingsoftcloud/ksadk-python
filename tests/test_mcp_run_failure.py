"""Typed terminal failures must not publish provider diagnostics or synthesize results."""

import json
from types import SimpleNamespace

import pytest
from langgraph.graph import END, START, MessagesState, StateGraph

from ksadk.common.diagnostics import public_langgraph_failure
from ksadk.mcp_runtime.oauth.client import BrokerError, MCPToolOutcomeUnknown
from ksadk.runners.langgraph_runner import LangGraphRunner
from ksadk.server.routes.kernel_ingress import _responses_projector


@pytest.mark.parametrize("request_id", ["mcp-12345", None, "sk-syntheticvalue", "first\nsecond"])
async def test_unknown_receipt_at_runtime_and_responses_boundary(tmp_path, request_id):
    from ksadk.common.diagnostics import mcp_unknown_message

    async def fail(state):
        raise MCPToolOutcomeUnknown(
            request_id=request_id, rpc_code=-32074, rpc_message="private provider detail",
            diagnostic={"message": "private diagnostic"},
        )

    builder = StateGraph(MessagesState)
    builder.add_node("lookup", fail)
    builder.add_edge(START, "lookup")
    builder.add_edge("lookup", END)
    runner = LangGraphRunner(SimpleNamespace(), str(tmp_path))
    runner._agent = builder.compile()
    try:
        events = [
            e async for e in runner.stream_canonical_events(
                {"input": "hello", "session_id": "test-session", "run_id": "test-run"}
            )
        ]
    finally:
        await runner.close()
    terminal = events[-1]
    code = "MCP_TOOL_OUTCOME_UNKNOWN"
    assert terminal.event_type == "run.failed"
    assert terminal.error.code == code
    safe_id = request_id if request_id == "mcp-12345" else None
    assert terminal.error.message == mcp_unknown_message(safe_id)
    fact = {"code": code, "outcome_unknown": True}
    if safe_id:
        fact["request_id"] = safe_id
    assert terminal.source.metadata["mcp"] == fact
    payload = terminal.model_dump(mode="json")
    name, response = _responses_projector(SimpleNamespace(event_type="run.failed", payload=payload))
    assert name == "response.failed" and response["error"] == payload["error"]
    public = json.dumps([e.model_dump(mode="json") for e in events])
    for mark in ("private provider detail", "private diagnostic", "syntheticvalue", "-32074"):
        assert mark not in public


def test_mcp_failure_summaries_only_use_typed_evidence():
    from ksadk.common.diagnostics import langgraph_failure_details

    error = MCPToolOutcomeUnknown(request_id="mcp-12345", tool_message="private provider detail")
    assert "private provider detail" in str(error)
    assert "private provider detail" not in public_langgraph_failure(error)
    wrapped = ExceptionGroup("wrapped", [error])
    code, message, metadata = langgraph_failure_details(wrapped, "langgraph_failed")
    assert code == "MCP_TOOL_OUTCOME_UNKNOWN" and "mcp-12345" in message
    assert metadata["error_type"] == "MCPToolOutcomeUnknown"
    for other in (ValueError(code), ExceptionGroup("group", [error, ValueError()])):
        code2, _, data = langgraph_failure_details(other, "langgraph_failed")
        assert code2 == "langgraph_failed" and "mcp" not in data
    denied = BrokerError("OAUTH_DISCOVERY_FAILED", tool_message="private provider detail")
    assert public_langgraph_failure(denied) == "OAUTH_DISCOVERY_FAILED"


async def test_native_tool_error_is_safe_before_langgraph_converts_it_to_text(monkeypatch):
    from unittest.mock import AsyncMock

    from langchain_core.callbacks import BaseCallbackHandler

    from ksadk.common.diagnostics import mcp_unknown_message
    from ksadk.mcp_runtime.oauth import McpOAuthTools
    from ksadk.mcp_runtime.oauth import langgraph as oauth
    from tests.test_mcp_oauth_agent import CATALOG, ai_call

    published = []

    class Observer(BaseCallbackHandler):
        def on_tool_error(self, error, **kwargs):
            # LangGraph's native tools channel persists str(error) before RunFailed.
            published.append(str(error))

    error = MCPToolOutcomeUnknown(
        request_id="mcp-fixture", rpc_message="provider detail", rpc_code=-32074,
    )
    invoke = AsyncMock(side_effect=error)
    monkeypatch.setattr(oauth, "call_mcp_tool", invoke)
    tools = McpOAuthTools(["cloud"], discovery_tools=False)
    state = {
        "messages": [ai_call("cloud__SearchApis", "search", {"query": "test"})],
        "mcp_catalogs": {"cloud": CATALOG},
    }
    with pytest.raises(MCPToolOutcomeUnknown) as caught:
        await tools.execute(state, {"callbacks": [Observer()]})
    assert caught.value is error and error.rpc_message == "provider detail"
    assert published == [mcp_unknown_message("mcp-fixture")]
    invoke.assert_awaited_once()
