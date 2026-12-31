"""Request correlation must not change the dispatch key or leak provider secrets."""

import asyncio
import json
import logging
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest

from ksadk.events import run_authority
from ksadk.kernel.sqlite_store import SQLiteAgentKernelStore
from ksadk.mcp_runtime.oauth import (
    BrokerClient,
    BrokerError,
    MCPToolOutcomeUnknown,
    call_mcp_tool,
    current_mcp_request_id,
    mcp_request_context,
)
from ksadk.mcp_runtime.oauth import langgraph as oauth
from ksadk.mcp_runtime.oauth.local.runtime import LocalAuthorizationExtension


def _provider_error():
    # ErrorData is exposed as .error by both versions of the Python MCP client.
    exc = RuntimeError("private transport details")
    exc.error = SimpleNamespace(
        code=-32603,
        message=r"provider: \u670d\u52a1\u4e0d\u5b58\u5728 Bearer test-token",
        data={"errno": -2, "nested": {"password": "private-value"}},
    )
    return ExceptionGroup("transport", [exc])


@pytest.fixture
def connection(monkeypatch):
    session = SimpleNamespace(call_tool=AsyncMock(side_effect=_provider_error()))
    catalog = {"Read": SimpleNamespace(inputSchema={"type": "object"})}
    monkeypatch.setattr(oauth, "_catalog", AsyncMock(return_value=catalog))
    monkeypatch.setattr(
        run_authority, "current_run_event_authority", lambda: SimpleNamespace(run_id="r")
    )

    @asynccontextmanager
    async def connect(credential):
        yield session

    monkeypatch.setattr(oauth, "connect", connect)
    monkeypatch.setattr(
        oauth, "_authorized_credential", AsyncMock(return_value={"config_ref": "server"})
    )
    return session


async def test_old_table_and_replay_keep_first_rpc_failure(tmp_path, connection, caplog):
    store = SQLiteAgentKernelStore(tmp_path / "old.db", None)
    ext = LocalAuthorizationExtension(store, None)
    try:
        async with ext._connection(write=True) as db:
            await db.execute(
                "CREATE TABLE mcp_tool_dispatches (run_id TEXT,request_key TEXT,"
                "call_digest TEXT,result JSONB,PRIMARY KEY(run_id,request_key))"
            )
            await db.execute("INSERT INTO mcp_tool_dispatches VALUES ('r','old','d',NULL)")
        await ext.ensure_schema()
        await ext.ensure_schema()
        with pytest.raises(MCPToolOutcomeUnknown, match="cannot be automatically repeated"):
            await ext.claim_dispatch("r", "old", "d")
        with oauth.bind_oauth_extension(ext):
            for rid in ("initial", "replay"):
                with pytest.raises(MCPToolOutcomeUnknown) as caught:
                    await call_mcp_tool(
                        "demo",
                        "Read",
                        {"query": "private-input"},
                        request_key="key",
                        request_id=rid,
                        raise_on_error=False,
                    )
                error = caught.value
                assert error.request_id == "initial"
                assert error.phase == "call_tool"
                assert error.rpc_code == -32603
                assert "服务不存在" in str(error)
                if rid == "initial":
                    assert error.rpc_data["errno"] == -2
                    assert "private-value" not in repr(error.rpc_data)
        connection.call_tool.assert_awaited_once()
        assert "original_request_id=initial" in caplog.text
        async with ext._connection() as db:
            row = await db.fetchrow("SELECT * FROM mcp_tool_dispatches WHERE request_key='key'")
        assert row["request_id"] == "initial" and row["result"] is None
        assert json.loads(row["error_detail"])["rpc_code"] == -32603
        for secret in ("test-token", "private-value", "private-input", "private transport details"):
            assert secret not in row["error_detail"] + caplog.text + str(error)
    finally:
        await store.close()


async def test_structured_tool_error_preserves_opt_out(connection, caplog):
    result = {
        "isError": True,
        "content": [],
        "structuredContent": {"error": {"message": "服务不存在"}, "arguments": "private"},
    }
    connection.call_tool.side_effect = None
    connection.call_tool.return_value = SimpleNamespace(model_dump=lambda **kwargs: result)
    ext = SimpleNamespace(claim_dispatch=AsyncMock(return_value=None), finish_dispatch=AsyncMock())
    with oauth.bind_oauth_extension(ext):
        with pytest.raises(BrokerError, match="服务不存在") as caught:
            await call_mcp_tool("demo", "Read", {}, request_key="first")
        assert caught.value.code == "MCP_TOOL_FAILED"
        raw = await call_mcp_tool("demo", "Read", {}, request_key="second", raise_on_error=False)
    assert raw == result
    assert "private" not in caplog.text


async def test_summary_write_failure_does_not_hide_rpc_error(connection):
    extension = SimpleNamespace(
        claim_dispatch=AsyncMock(return_value=None),
        record_dispatch_error=AsyncMock(side_effect=TimeoutError()),
        release_declined_dispatch=AsyncMock(),
    )
    with oauth.bind_oauth_extension(extension), pytest.raises(MCPToolOutcomeUnknown) as caught:
        await call_mcp_tool("demo", "Read", {}, request_key="key")
    assert len(caught.value.request_id) == 32
    assert caught.value.rpc_code == -32603
    extension.release_declined_dispatch.assert_not_awaited()


async def test_parallel_calls_isolate_request_ids_and_log_results(connection, caplog):
    seen = {}

    async def call(name, arguments):
        await asyncio.sleep(0)
        seen[arguments["index"]] = current_mcp_request_id()
        return SimpleNamespace(model_dump=lambda **kwargs: {"isError": False, "content": []})

    connection.call_tool.side_effect = call
    ext = SimpleNamespace(claim_dispatch=AsyncMock(return_value=None), finish_dispatch=AsyncMock())
    caplog.set_level(logging.INFO, "ksadk.mcp_runtime")
    with oauth.bind_oauth_extension(ext):
        await asyncio.gather(
            call_mcp_tool("demo", "Read", {"index": 1}, request_key="a"),
            call_mcp_tool("demo", "Read", {"index": 2}, request_key="b", request_id="external"),
        )
    assert seen[2] == "external" and len(seen[1]) == 32
    assert current_mcp_request_id() is None
    for rid in seen.values():
        assert f"MCP started request_id={rid}" in caplog.text
        assert f"MCP completed request_id={rid}" in caplog.text


async def test_broker_and_mcp_use_bound_header_without_mutating_arguments(monkeypatch, caplog):
    from ksadk.mcp_runtime.oauth import transport

    received = []

    async def broker(request):
        received.append(request.headers["X-Ksc-Request-Id"])
        assert "request_id" not in json.loads(request.content)
        return httpx.Response(
            200, json={"status": "authorized"}, headers={"X-Ksc-Request-Id": "gateway-id"}
        )

    def factory(credential):
        @asynccontextmanager
        async def client(*, headers, timeout):
            received.append(headers["X-Ksc-Request-Id"])
            raise BrokerError("STOP_BEFORE_NETWORK")
            yield

        return client

    monkeypatch.setattr(transport, "http_client_factory", factory)
    caplog.set_level(logging.INFO, "ksadk.mcp_runtime")
    async with httpx.AsyncClient(transport=httpx.MockTransport(broker)) as http:
        client = BrokerClient("https://broker.example", lambda: "fixture", http=http)
        with mcp_request_context("caller"):
            await client.call("LookupMcpCredential")
            with pytest.raises(BrokerError, match="STOP_BEFORE_NETWORK"):
                async with oauth.connect({"access_token": "fixture"}):
                    pytest.fail("unexpected network access")
    assert received == ["caller", "caller"]
    assert "provider_request_id=gateway-id" in caplog.text
    assert current_mcp_request_id() is None
    with pytest.raises(ValueError), mcp_request_context("unsafe\r\ninjected: value"):
        pytest.fail("header injection")
