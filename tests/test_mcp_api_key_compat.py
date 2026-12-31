"""Exercise the SDK's API key tools through the installed MCP client's HTTP stack."""

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from langchain_core.messages import AIMessage

from ksadk._mcp_compat import httpx_module
from ksadk.mcp_runtime import MCPServerConfig, mcp_request_context
from ksadk.mcp_runtime import langgraph_mcp as api
from ksadk.mcp_runtime.oauth._agent import _Agent


@pytest.fixture
def provider(monkeypatch):
    backend = httpx_module()
    state = SimpleNamespace(failure=None, calls=0, marker="synthetic-value-for-redaction")

    async def respond(request):
        if request.method != "POST":
            return backend.Response(405)
        frame = json.loads(request.content)
        method = frame["method"]
        envelope = {"jsonrpc": "2.0", "id": frame.get("id")}
        if method == "initialize":
            result = {
                "protocolVersion": frame["params"]["protocolVersion"],
                "serverInfo": {"name": "example", "version": "1"},
                "capabilities": {"tools": {}},
            }
        elif method == "notifications/initialized":
            return backend.Response(202)
        elif method == "tools/list":
            if state.failure == "discovery":
                echo = request.headers["Authorization"].split(" ", 1)[1]
                envelope["error"] = {"code": -32603, "message": "access denied " + echo}
                return backend.Response(200, json=envelope)
            result = {"tools": [{"name": "Read", "inputSchema": {"type": "object"}}]}
        else:
            assert method == "tools/call"
            state.calls += 1
            assert request.headers["X-Ksc-Request-Id"] == "attempt-one"
            if state.failure == "http":
                return backend.Response(503, json={"message": "busy " + state.marker})
            if state.failure == "rpc":
                envelope["error"] = {"code": -32603, "message": "busy " + state.marker}
                return backend.Response(200, json=envelope)
            result = {
                "_meta": {"error": {"code": "LimitExceeded"}, "other": state.marker},
                "isError": True,
                "content": [{"type": "text", "text": "quota exhausted"}],
            }
        return backend.Response(200, json={**envelope, "result": result})

    def client(**kwargs):
        return backend.AsyncClient(transport=backend.MockTransport(respond), **kwargs)

    monkeypatch.setattr(api, "httpx_module", lambda: SimpleNamespace(AsyncClient=client))
    config = MCPServerConfig(name="demo", url="https://example.invalid/mcp", api_key=state.marker)
    state.platform = api.PlatformMcpTools(api_key_configs=[config])
    return state


async def test_discovery_warning_is_safe_in_actual_model_prompt(provider, caplog):
    provider.failure = "discovery"
    model = SimpleNamespace(ainvoke=AsyncMock(return_value=AIMessage(content="ok")))
    agent = _Agent(model, {}, "", None, [], 3, None)
    agent.platform_mcp = provider.platform
    await agent.chat({"messages": []}, {})
    prompt = model.ainvoke.await_args.args[0][0].content
    assert "access denied" in prompt and "RequestId:" in prompt
    assert provider.marker not in prompt + str(provider.platform.warnings) + caplog.text


@pytest.mark.parametrize("failure", ["http", "rpc"])
async def test_protocol_failures_still_raise_with_safe_details(provider, failure, caplog):
    provider.failure = failure
    tool, = await provider.platform.discover_api_key_tools()
    with mcp_request_context("attempt-one"), pytest.raises(ExceptionGroup) as raised:
        await tool.ainvoke({})
    assert raised.value.exceptions
    info = raised.value.mcp_diagnostic
    assert info["request_id"] == raised.value.request_id == "attempt-one"
    assert "busy" in info["message"]
    assert info["http_status"] == (503 if failure == "http" else 200)
    assert info.get("rpc_code") == (-32603 if failure == "rpc" else None)
    assert provider.marker not in str(info) + str(raised.value.__notes__) + caplog.text
    assert provider.calls == 1


async def test_tool_error_preserves_handled_result_and_safe_meta_code(provider, caplog):
    tool, = await provider.platform.discover_api_key_tools()
    with mcp_request_context("attempt-one"):
        message = await tool.ainvoke({})
    assert "quota exhausted" in message and "attempt-one" in message
    assert "LimitExceeded" in message and "LimitExceeded" in caplog.text
    assert provider.marker not in message + caplog.text
    assert provider.calls == 1
