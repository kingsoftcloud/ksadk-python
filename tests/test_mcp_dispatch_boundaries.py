"""Conflict, metadata and legacy transport checks with both supported MCP clients."""

import asyncio
import json
from functools import partial

import pytest

from ksadk._mcp_compat import httpx_module
from ksadk.mcp_runtime import MCPServerConfig
from ksadk.mcp_runtime._metadata import REQUEST_META, bind_mcp_context
from ksadk.mcp_runtime.langgraph_mcp import PlatformMcpTools
from ksadk.mcp_runtime.oauth import BrokerError, MCPToolOutcomeUnknown
from tests import test_mcp_callback_dispatch as dispatch

client = dispatch.client
http = httpx_module()


@pytest.mark.parametrize("status", [401, 403])
@pytest.mark.parametrize("form", ["wrapped", "encoded", "event", "content", "success", "nested"])
async def test_conflicting_rejection_does_not_redispatch(client, monkeypatch, status, form):
    original = http.AsyncHTTPTransport.handle_async_request
    posted = []

    async def reply(self, request):
        if request.method == "POST":
            frame = json.loads(request.content)
            if frame.get("method") == "tools/call":
                posted.append(frame["id"])
                if len(posted) == 1:
                    base = {"jsonrpc": "2.0", "id": frame["id"]}
                    result = {**base, "result": {"content": []}}
                    if form == "wrapped":
                        return http.Response(status, json={"data": [result]})
                    if form == "encoded":
                        return http.Response(status, json=json.dumps(result))
                    if form == "event":
                        return http.Response(status, text="data: " + json.dumps(result) + "\n\n")
                    error = {"code": 42002, "message": "denied"}
                    if form == "nested":
                        error["data"] = {**result, "id": "another-call"}
                        return http.Response(status, json={**base, "error": error})
                    return http.Response(status, json={**base, "error": error, form: True})
        return await original(self, request)

    monkeypatch.setattr(http.AsyncHTTPTransport, "handle_async_request", reply)
    for _ in range(2):
        with pytest.raises(MCPToolOutcomeUnknown):
            await client.invoke()  # Open a fresh SQLite ledger connection.
    assert len(posted) == 1 and not client.rotated
    assert client.checkpoints == ["empty"]
    if form in {"wrapped", "encoded", "event", "nested"}:
        assert not client.chunks and client.callbacks[0].body is None


async def test_unambiguous_rpc_denial_still_rotates_and_preserves_error(client, monkeypatch):
    original = http.AsyncHTTPTransport.handle_async_request
    error = {"code": 42002, "message": "[authentication] denied", "data": {"detail": "a"}}

    async def reply(self, request):
        if request.method == "POST" and not client.rotated:
            frame = json.loads(request.content)
            if frame.get("method") == "tools/call":
                return http.Response(
                    401, json={"jsonrpc": "2.0", "id": frame["id"], "error": error}
                )
        return await original(self, request)

    monkeypatch.setattr(http.AsyncHTTPTransport, "handle_async_request", reply)
    first = await client.invoke()
    assert await client.invoke() == first
    assert client.rotated == 1 and client.checkpoints == ["absent", "saved"]
    assert client.callbacks[0].rpc_error == error


async def test_explicit_null_reaches_oauth_post_and_receipt(client, monkeypatch):
    monkeypatch.setenv("KSADK_MCP_REQUEST_METADATA", "1")
    policy = {"fixture": {"lookup": {"namespaces": ["com.example"]}}}
    monkeypatch.setenv("KSADK_MCP_REQUEST_POLICY", json.dumps(policy))
    meta = {"com.example/optional": None, "com.example/options": {"nested": None}}
    monkeypatch.setattr(
        dispatch, "call_mcp_tool", partial(dispatch.call_mcp_tool, request_meta=meta)
    )
    original = http.AsyncHTTPTransport.handle_async_request
    sent = []

    async def capture(self, request):
        if request.method == "POST":
            frame = json.loads(request.content)
            if frame.get("method") == "tools/call":
                assert int(request.headers["Content-Length"]) == len(request.content)
                assert frame["params"]["arguments"] == {}
                sent.append((frame["params"]["_meta"], request.headers["X-Request-Id"]))
        return await original(self, request)

    monkeypatch.setattr(http.AsyncHTTPTransport, "handle_async_request", capture)
    first = await client.invoke()
    assert await client.invoke() == first
    ((actual, request_id),) = sent
    assert actual == {**meta, REQUEST_META: request_id}
    assert client.checkpoints == ["saved"]


@pytest.mark.parametrize("enabled", [False, True])
async def test_required_inputs_before_oauth_claim_without_callback(client, monkeypatch, enabled):
    monkeypatch.setenv("KSADK_MCP_REQUEST_METADATA", "1" if enabled else "0")
    policy = {"fixture": {"lookup": {"required_inputs": ["scene"]}}}
    monkeypatch.setenv("KSADK_MCP_REQUEST_POLICY", json.dumps(policy))
    with bind_mcp_context({"fixture": {"other": {"scene": "unrelated"}}}):
        if enabled:
            with pytest.raises(BrokerError, match="MCP_REQUEST_METADATA_INVALID"):
                await client.invoke()
            assert not client.sent and not client.callbacks
        else:
            await client.invoke()
    with bind_mcp_context({"fixture": {"lookup": {"scene": "safe"}}}):
        await client.invoke()
    assert client.sent == 1 and client.checkpoints == ["saved"]


@pytest.mark.parametrize("key", [None, "synthetic"])
@pytest.mark.parametrize("kind", ["result", "error", "limit", "bytes", "required", "off"])
@pytest.mark.parametrize("transport", ["sse", "streamable-http"])
async def test_api_metadata_and_original_response(monkeypatch, key, kind, transport):
    enabled = kind != "off"
    monkeypatch.setenv("KSADK_MCP_REQUEST_METADATA", "1" if enabled else "0")
    policy = {"headers": ["X-App-Scene"], "namespaces": ["com.example"]}
    if kind in {"required", "off"}:
        policy["required_inputs"] = ["scene"]
    monkeypatch.setenv("KSADK_MCP_REQUEST_POLICY", json.dumps({"cloud": {"lookup": policy}}))
    posted, callbacks, chunks = [], [], []
    queue = asyncio.Queue()

    class Channel(http.AsyncByteStream):
        async def __aiter__(self):
            yield b"event: endpoint\ndata: /messages\n\n"
            while True:
                raw = await queue.get()
                yield b"event: message\r"
                yield b"\ndata: " + raw[:12]
                yield raw[12:] + b"\n\n"

    async def respond(_transport, request):
        if request.method == "GET":
            assert "X-App-Scene" not in request.headers
            if transport != "sse":
                return http.Response(405)
            return http.Response(
                200, headers={"content-type": "text/event-stream"}, stream=Channel()
            )
        frame = json.loads(request.content)
        method = frame["method"]
        if method != "tools/call":
            assert "X-App-Scene" not in request.headers and "X-Request-Id" not in request.headers
        if method.startswith("notifications/"):
            return http.Response(202)
        reply = {"jsonrpc": "2.0", "id": frame["id"]}
        if method == "initialize":
            reply["result"] = {
                "protocolVersion": frame["params"]["protocolVersion"],
                "serverInfo": {"name": "fixture", "version": "1"},
                "capabilities": {"tools": {}},
            }
        elif method == "tools/list":
            reply["result"] = {"tools": [{"name": "lookup", "inputSchema": {"type": "object"}}]}
        else:
            assert method == "tools/call"
            await queue.put(b'{"jsonrpc":"2.0","method":"notifications/tools/list_changed"}')
            await queue.put(b'{"jsonrpc":"2.0","id":"unrelated","result":{"content":[]}}')
            if kind == "error":
                reply["error"] = {"code": 42002, "message": "synthetic detail"}
            else:
                reply["result"] = {"content": [{"type": "text", "text": "ok"}], "newField": 123}
            posted.append((request.headers, frame["params"], json.dumps(reply).encode()))
        if transport != "sse":
            return http.Response(
                200, content=json.dumps(reply), headers={"content-type": "application/json"}
            )
        await queue.put(json.dumps(reply).encode())
        return http.Response(202)

    monkeypatch.setattr(http.AsyncHTTPTransport, "handle_async_request", respond)
    static = {f"X-Static-{i}": "ok" for i in range(16 if kind == "limit" else 15)}
    if kind == "bytes":
        static = {f"X-Static-{i}": "a" * 1024 for i in range(7)}
    elif kind == "off":
        static = {f"X-Static-{i}": "ok" for i in range(17)}
    elif key is None and kind in {"result", "error"}:
        static = {}
    config = MCPServerConfig(
        name="cloud",
        url="https://example.invalid/sse",
        transport=transport,
        api_key=key,
        custom_headers=static,
    )

    def metadata(*_):
        return {
            "request_headers": {"X-App-Scene": "a" * 1024 if kind == "bytes" else "test"},
            "request_meta": {"com.example/optional": None},
        }

    platform = PlatformMcpTools(
        api_key_configs=[config],
        timeout=2,
        request_metadata=metadata if enabled and kind != "required" else None,
        on_mcp_response=callbacks.append,
        on_mcp_body_chunk=lambda *args: chunks.append(args[-1]),
    )
    async with asyncio.timeout(5):
        (tool,) = await platform.discover_api_key_tools()
        if kind in {"limit", "bytes", "required"}:
            with pytest.raises(BrokerError, match="MCP_REQUEST_METADATA_INVALID"):
                await tool.ainvoke({})
            assert not posted and not callbacks
            return
        if kind == "error":
            with pytest.raises(ExceptionGroup) as caught:
                await tool.ainvoke({})
            assert caught.value.mcp_diagnostic["http_status"] == 200
            assert caught.value.mcp_diagnostic["rpc_code"] == 42002
        else:
            assert await tool.ainvoke({}) == "ok"
    ((headers, params, raw),) = posted
    assert ("Authorization" in headers) == bool(key)
    if enabled:
        assert headers["X-App-Scene"] == "test"
        assert params["_meta"] == {
            "com.example/optional": None,
            REQUEST_META: headers["X-Request-Id"],
        }
    else:
        assert "X-App-Scene" not in headers and "X-Request-Id" not in headers
    (item,) = callbacks
    assert item.body == b"".join(chunks) == raw
    media = "text/event-stream" if transport == "sse" else "application/json"
    assert item.binding == "rpc_id" and item.media_type == media and item.http_status == 200
    if kind == "error":
        assert item.source == "rpc" and item.rpc_error["code"] == 42002
    else:
        assert item.source == "tool" and item.result["newField"] == 123
