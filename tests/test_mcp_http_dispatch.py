"""Exercise the actual MCP transport over a mock HTTP server and SQLite ledger."""

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from ksadk._mcp_compat import httpx_module
from ksadk.events import run_authority
from ksadk.kernel.sqlite_store import SQLiteAgentKernelStore
from ksadk.mcp_runtime.oauth import BrokerError, MCPToolOutcomeUnknown, call_mcp_tool, transport
from ksadk.mcp_runtime.oauth import langgraph as oauth
from ksadk.mcp_runtime.oauth.local.runtime import LocalAuthorizationExtension


@pytest.fixture
async def ledger(tmp_path):
    store = SQLiteAgentKernelStore(tmp_path / "dispatch.db", None)
    try:
        extension = LocalAuthorizationExtension(store, None)
        await extension.ensure_schema()
        yield extension
    finally:
        await store.close()


async def test_unconfirmed_changes_are_not_reported_as_success(ledger):
    with pytest.raises(MCPToolOutcomeUnknown):
        await ledger.finish_dispatch("run", "missing", "digest", {})
    with pytest.raises(MCPToolOutcomeUnknown):
        await ledger.release_declined_dispatch("run", "missing", "digest")


@pytest.mark.parametrize("notification", [202, 401, 403])
@pytest.mark.parametrize("business", [503, -32603, 200, 401, 403])
async def test_only_business_refusal_releases_dispatch(monkeypatch, ledger, notification, business):
    backend = httpx_module()
    requests = []
    ids = set()
    monkeypatch.setenv("KSADK_MCP_REQUEST_METADATA", "1")

    async def respond(request):
        if request.method != "POST":
            return backend.Response(405)
        body = json.loads(request.content)
        method = body["method"]
        requests.append(method)
        assert "X-Ksc-Request-Id" not in request.headers
        rid = request.headers.get("X-Request-Id")
        meta = body.get("params", {}).get("_meta", {})
        if method == "tools/call":
            assert rid and meta["com.ksyun.ksadk/requestId"] == rid
            ids.add(rid)
            assert body["params"]["arguments"] == {}
        else:
            assert rid is None
            assert "com.ksyun.ksadk/requestId" not in meta
        if method == "initialize":
            result = {
                "protocolVersion": body["params"]["protocolVersion"],
                "serverInfo": {"name": "example", "version": "1"},
                "capabilities": {"tools": {}},
            }
        elif method == "notifications/initialized":
            return backend.Response(notification if requests.count(method) == 1 else 202)
        elif method == "tools/list":
            result = {"tools": [{"name": "Read", "inputSchema": {"type": "object"}}]}
        else:
            assert method == "tools/call"
            if requests.count(method) == 1 and business != 200:
                if business == -32603:
                    return backend.Response(
                        200,
                        json={
                            "jsonrpc": "2.0",
                            "id": body["id"],
                            "error": {"code": -32603, "message": "服务不存在"},
                        },
                    )
                return backend.Response(business)
            result = {"content": [{"type": "text", "text": "ok"}]}
        return backend.Response(200, json={"jsonrpc": "2.0", "id": body["id"], "result": result})

    def factory(_):
        return lambda **kw: backend.AsyncClient(transport=backend.MockTransport(respond), **kw)

    credential = {
        "_direct": True,
        "config_ref": "example",
        "grant_version": 1,
        "access_token": "fixture",
        "resource": "https://example.invalid/mcp",
    }
    monkeypatch.setattr(transport, "http_client_factory", factory)
    monkeypatch.setattr(oauth, "_authorized_credential", AsyncMock(return_value=credential))
    monkeypatch.setattr(
        run_authority, "current_run_event_authority", lambda: SimpleNamespace(run_id="run")
    )
    # The legacy httpx client aborts on a 403 notification before dispatch.
    preflight_denial = notification == 403 and backend.__name__ == "httpx"
    with oauth.bind_oauth_extension(ledger):
        call = call_mcp_tool("demo", "Read", {}, request_key="key")
        if preflight_denial or business == 403:
            with pytest.raises(BrokerError, match="BUSINESS_PERMISSION_DENIED"):
                await call
        elif business in (503, -32603):
            with pytest.raises(MCPToolOutcomeUnknown) as failure:
                await call
            exc = failure.value
            assert exc.http_status == (503 if business == 503 else 200)
            assert exc.rpc_code == (None if business == 503 else -32603)
            assert exc.reason == ("HTTP_STATUS" if business == 503 else "RPC_ERROR")
            assert exc.outcome_unknown and not exc.retryable
        else:
            assert (await call)["content"][0]["text"] == "ok"

    assert len(ids) == (0 if preflight_denial else 1)
    assert requests.count("tools/call") == (0 if preflight_denial else 2 if business == 401 else 1)
    async with ledger._connection() as conn:
        row = await conn.fetchrow("SELECT result FROM mcp_tool_dispatches")
    if preflight_denial or business == 403:
        assert row is None
    else:
        assert (row["result"] is None) == (business in (503, -32603))


async def test_rotated_credential_and_legacy_tool_error_receipts(monkeypatch, ledger, caplog):
    backend = httpx_module()
    calls = []
    monkeypatch.setenv("KSADK_MCP_REQUEST_METADATA", "1")
    first = "synthetic-previous-grant"
    raw = {"isError": True, "content": [{"type": "text", "text": "denied " + first}]}

    async def respond(request):
        if request.method != "POST":
            return backend.Response(405)
        frame = json.loads(request.content)
        method = frame["method"]
        if method == "initialize":
            result = {
                "protocolVersion": frame["params"]["protocolVersion"],
                "serverInfo": {"name": "example", "version": "1"},
                "capabilities": {"tools": {}},
            }
        elif method == "notifications/initialized":
            return backend.Response(202)
        elif method == "tools/list":
            result = {"tools": [{"name": "Read", "inputSchema": {"type": "object"}}]}
        else:
            assert method == "tools/call"
            calls.append(request.headers["X-Request-Id"])
            result = raw
        return backend.Response(200, json={"jsonrpc": "2.0", "id": frame["id"], "result": result})

    def factory(_):
        return lambda **kw: backend.AsyncClient(transport=backend.MockTransport(respond), **kw)

    async def credential(*args, **kwargs):
        return {
            "config_ref": "demo",
            "access_token": "synthetic-new-grant" if calls else first,
            "resource": "https://example.invalid/mcp",
        }

    monkeypatch.setattr(transport, "http_client_factory", factory)
    monkeypatch.setattr(oauth, "_authorized_credential", credential)
    monkeypatch.setattr(
        run_authority, "current_run_event_authority", lambda: SimpleNamespace(run_id="run")
    )
    with oauth.bind_oauth_extension(ledger):
        for rid in ("original", "rotated", "legacy"):
            if rid == "legacy":
                async with ledger._connection(write=True) as conn:
                    await conn.execute("UPDATE mcp_tool_dispatches SET error_detail=NULL")
            with pytest.raises(BrokerError) as caught:
                await call_mcp_tool("demo", "Read", {}, request_key="call", request_id=rid)
            error = caught.value
            assert error.code == "MCP_TOOL_FAILED"
            assert error.request_id == "original"
            assert first not in str(error) + str(error.public_error()) + caplog.text
            if rid == "legacy":
                assert error.tool_message == "MCP_TOOL_FAILED"
            else:
                assert "denied" in error.tool_message
                async with ledger._connection() as conn:
                    row = await conn.fetchrow("SELECT error_detail FROM mcp_tool_dispatches")
                assert first not in row["error_detail"]
        # The caller explicitly opting into the raw result keeps the original contract.
        result = await call_mcp_tool("demo", "Read", {}, request_key="call", raise_on_error=False)
        assert result["content"][0]["text"] == raw["content"][0]["text"]
    assert calls == ["original"]
