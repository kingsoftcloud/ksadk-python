"""Bound provider results drive diagnostics, never ToolMessage or receipt semantics."""

import json

import pytest
from langchain_core.messages import AIMessage

from ksadk.kernel.sqlite_store import SQLiteAgentKernelStore
from ksadk.mcp_runtime import MCPServerConfig
from ksadk.mcp_runtime.langgraph_mcp import PlatformMcpTools
from ksadk.mcp_runtime.oauth import McpOAuthTools
from ksadk.mcp_runtime.oauth.langgraph import bind_oauth_extension
from ksadk.mcp_runtime.oauth.local.runtime import LocalAuthorizationExtension
from tests import test_mcp_callback_dispatch as transport
from tests.test_mcp_callback_dispatch import client as client


@pytest.mark.parametrize("oauth", [True, False])
@pytest.mark.parametrize("signal", ["success", "ok", "structured", "callback", "protocol", "none"])
async def test_only_bound_flags_trigger_diagnostics_without_changing_receipts(
    signal, oauth, client, tmp_path, caplog, monkeypatch
):
    marker = "provider@example.invalid"
    raw = {
        "content": [{"type": "text", "text": "first"}, {"type": "text", "text": "second"}],
        "structuredContent": {"accepted": False, "nested": {"ok": False}},
        "code": "NewProviderCode",
        "message": "服务不可用 " + marker,
        "_meta": {"private": "not-for-logs"},
        "other": "application-only",
    }
    if signal in ("success", "ok"):
        raw[signal] = False
    elif signal == "structured":
        raw["structuredContent"]["ok"] = False
    elif signal == "protocol":
        client.first = "tool_error"
    elif signal == "none":
        raw.update(ok="false", success=0)
    monkeypatch.setattr(transport, "_TOOL", raw)

    def observe(snapshot):
        client.callbacks.append(snapshot)
        return snapshot.result["structuredContent"]["accepted"] is False

    options = {"on_mcp_response": observe} if signal == "callback" else {}
    call = {"name": "fixture__lookup", "args": {}, "id": "id", "type": "tool_call"}
    if oauth:
        tools = McpOAuthTools(["fixture"], **options)
        state = {
            "messages": [AIMessage(content="", tool_calls=[call])],
            "mcp_catalogs": {"fixture": [{"name": "lookup", "inputSchema": {"type": "object"}}]},
        }
        store = SQLiteAgentKernelStore(tmp_path / "business.db", None)
        try:
            ledger = LocalAuthorizationExtension(store, None)
            await ledger.ensure_schema()
            with bind_oauth_extension(ledger):
                reply = (await tools.execute(state, {}))["messages"][0]
                replay = (await tools.execute(state, {}))["messages"][0]
                assert replay.content == reply.content
        finally:
            await store.close()
        assert json.loads(reply.content)["structuredContent"] == raw["structuredContent"]
    else:
        cfg = MCPServerConfig(name="fixture", url="https://example.invalid/mcp", api_key="fixture")
        platform = PlatformMcpTools(api_key_configs=[cfg], **options)
        (tool,) = await platform.discover_api_key_tools()
        reply = await tool.ainvoke({**call, "name": tool.name})
        if signal != "protocol":
            assert json.loads(reply.content) == raw["structuredContent"]
    assert client.sent == 1
    assert reply.status == ("error" if signal == "protocol" else "success")
    if signal == "callback":
        (snapshot,) = client.callbacks
        assert snapshot.result["other"] == "application-only"
        assert snapshot.result["message"].endswith(marker)
    diagnostics = [
        json.loads(r.getMessage())
        for r in caplog.records
        if "mcp.downstream_error" in r.getMessage()
    ]
    if signal == "none":
        assert diagnostics == []
        return
    (event,) = diagnostics
    assert event["is_error"] is (signal == "protocol")
    assert event["reason"] == ("TOOL_ERROR" if signal == "protocol" else "BUSINESS_ERROR")
    assert event["tool_error_code"] == "NewProviderCode"
    assert event["message"] == "服务不可用 [REDACTED]"
    assert event["detail"]["content"] == ["first", "second"]
    for private in ("not-for-logs", "application-only", marker):
        assert private not in caplog.text
