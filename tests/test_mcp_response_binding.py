"""Exercise response attribution before the MCP client rewrites request IDs."""

import asyncio
import json
from types import SimpleNamespace

import pytest

from ksadk._mcp_compat import httpx_module
from ksadk.events import run_authority
from ksadk.kernel.sqlite_store import SQLiteAgentKernelStore
from ksadk.mcp_runtime import MCPServerConfig
from ksadk.mcp_runtime.langgraph_mcp import PlatformMcpTools
from ksadk.mcp_runtime.oauth import BrokerError, MCPToolOutcomeUnknown, call_mcp_tool
from ksadk.mcp_runtime.oauth import langgraph as oauth
from ksadk.mcp_runtime.oauth.local.runtime import LocalAuthorizationExtension

_RESULT = {"content": [{"type": "text", "text": "done"}]}
_ERROR = {"code": 42001, "message": "quota", "data": {"limit": 10}}


def _reply(frame, status, kind):
    if kind == "empty":
        return status, "application/json", b""
    if kind == "text":
        return status, "text/plain", b"busy"
    if kind == "truncated":
        return status, "application/json", b'{"result":'
    if kind == "oversized":
        return status, "application/json", b'{"message":"' + b"x" * 65536 + b'"}'
    if kind == "duplicate":
        return status, "application/json", b'{"id":1,"id":2,"error":"denied"}'
    if kind == "oauth":
        return status, "application/json", b'{"error":"invalid_token"}'
    out = {"jsonrpc": "2.0", "id": frame["id"]}
    if "foreign" in kind:
        out["id"] = "other"
    if "result" in kind:
        out["result"] = _RESULT
    if "large" in kind:
        out["result"] = {"content": [{"type": "text", "text": "x" * (1024**2 + 1)}]}
    if "error" in kind:
        out["error"] = _ERROR
    raw = json.dumps(out).encode()
    if "sse" in kind:
        notify = {
            "jsonrpc": "2.0",
            "method": "notifications/progress",
            "params": {"progressToken": "token", "progress": 1},
        }
        data = b": ping\r\n\r\nid: 1\r\ndata: \r\n\r\ndata: " + json.dumps(notify).encode()
        data += b"\r\n\r\nevent: message\r\ndata: " + raw + b"\r\n\r\n"
        return status, "text/event-stream", data
    return status, "application/json", raw


@pytest.fixture
async def endpoint(monkeypatch, tmp_path):
    """Count actual HTTP POSTs and reopen the SQLite ledger on every caller restart."""
    state = SimpleNamespace(posts=0, rejected=[], scope=False)

    def respond(frame):
        method = frame["method"]
        if method == "initialize":
            result = {
                "protocolVersion": frame["params"]["protocolVersion"],
                "serverInfo": {"name": "fixture", "version": "1"},
                "capabilities": {"tools": {}},
            }
        elif method == "notifications/initialized":
            return 202, "application/json", b""
        elif method == "tools/list":
            result = {"tools": [{"name": "Write", "inputSchema": {"type": "object"}}]}
        else:
            assert method == "tools/call"
            state.posts += 1
            if state.posts == 1:
                return _reply(frame, state.status, state.kind)
            result = _RESULT
        raw = json.dumps({"jsonrpc": "2.0", "id": frame["id"], "result": result})
        return 200, "application/json", raw.encode()

    async def handler(reader, writer):
        try:
            headers = (await reader.readuntil(b"\r\n\r\n")).lower().split(b"\r\n")
            if headers[0].startswith(b"get /sse "):
                state.channel = writer
                writer.write(
                    b"HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\n"
                    b"Connection: close\r\n\r\n"
                    b"event: endpoint\ndata: /messages\n\n"
                )
                await writer.drain()
                await reader.read()
                return
            if headers[0].startswith(b"post "):
                size = next(s.split(b":")[1] for s in headers if s.startswith(b"content-length:"))
                frame = json.loads(await reader.readexactly(int(size)))
                if frame["method"] == "tools/call":
                    state.authorized = b"authorization: bearer synthetic" in headers
                status, media, data = respond(frame)
                if headers[0].startswith(b"post /messages "):
                    if data:
                        state.channel.write(b"event: message\ndata: " + data + b"\n\n")
                        await state.channel.drain()
                    status, media, data = 200, "application/json", b'{"accepted":true}'
            else:
                status, media, data = 405, "text/plain", b""
            challenge = (
                'WWW-Authenticate: Bearer error="insufficient_scope"\r\n' if state.scope else ""
            )
            writer.write(
                f"HTTP/1.1 {status} Test\r\nContent-Type: {media}\r\n{challenge}"
                f"Content-Length: {len(data)}\r\nConnection: close\r\n\r\n".encode()
                + data
            )
            await writer.drain()
        finally:
            writer.close()
            await writer.wait_closed()

    async def credential(*_args, rejected_grant_version=None):
        if rejected_grant_version is not None:
            state.rejected.append(rejected_grant_version)
        return {
            "_direct": True,
            "allow_loopback": True,
            "resource": f"http://127.0.0.1:{port}/mcp",
            "config_ref": "fixture",
            "access_token": "synthetic",
            "grant_version": 1 + len(state.rejected),
        }

    async def invoke():
        store = SQLiteAgentKernelStore(tmp_path / "dispatch.db", None)
        try:
            extension = LocalAuthorizationExtension(store, None)
            await extension.ensure_schema()
            try:
                with oauth.bind_oauth_extension(extension):
                    async with asyncio.timeout(5):
                        return await call_mcp_tool("fixture", "Write", {}, request_key="same")
            finally:
                async with extension._connection() as conn:
                    state.row = await conn.fetchrow("SELECT result FROM mcp_tool_dispatches")
        finally:
            await store.close()

    monkeypatch.setattr(oauth, "_authorized_credential", credential)
    monkeypatch.setattr(
        run_authority, "current_run_event_authority", lambda: SimpleNamespace(run_id="run")
    )
    state.invoke = invoke
    async with await asyncio.start_server(handler, "127.0.0.1", 0) as server:
        port = server.sockets[0].getsockname()[1]
        state.base_url = f"http://127.0.0.1:{port}"
        yield state


@pytest.mark.parametrize("status", [401, 403])
@pytest.mark.parametrize(
    "kind", ["result", "foreign-error", "result-error", "truncated", "oversized", "duplicate"]
)
async def test_http_rejection_with_conflicting_evidence_preserves_claim(endpoint, status, kind):
    endpoint.status, endpoint.kind = status, kind
    for _ in range(2):
        with pytest.raises(MCPToolOutcomeUnknown) as caught:
            await endpoint.invoke()
        assert caught.value.http_status == status
        assert caught.value.rpc_code is None
        assert "quota" not in str(caught.value)
        if "error" in kind:
            assert "42001" not in str(caught.value.diagnostic)
        assert endpoint.row["result"] is None
        assert endpoint.posts == 1
        assert not endpoint.rejected


@pytest.mark.parametrize("status,kind", [(401, "empty"), (401, "oauth"), (403, "text")])
async def test_clear_rejection_can_rotate_credential(endpoint, status, kind):
    endpoint.status, endpoint.kind, endpoint.scope = status, kind, status == 403
    for _ in range(2):
        assert (await endpoint.invoke())["content"][0]["text"] == "done"
        assert endpoint.posts == 2
        assert endpoint.rejected == [1]


async def test_clear_permission_denial_releases_claim_without_retry(endpoint):
    endpoint.status, endpoint.kind = 403, "empty"
    with pytest.raises(BrokerError, match="BUSINESS_PERMISSION_DENIED"):
        await endpoint.invoke()
    assert endpoint.posts == 1 and endpoint.row is None
    assert not endpoint.rejected


@pytest.mark.parametrize("status,kind", [(400, "error"), (200, "error"), (200, "sse-error")])
async def test_matched_error_preserves_server_code(endpoint, status, kind):
    endpoint.status, endpoint.kind = status, kind
    with pytest.raises(MCPToolOutcomeUnknown) as caught:
        await endpoint.invoke()
    assert caught.value.http_status == status
    assert caught.value.rpc_code == 42001
    assert caught.value.rpc_data == {"limit": 10}
    assert endpoint.posts == 1


@pytest.mark.parametrize(
    "kind", ["foreign-error", "sse-foreign-error", "sse-foreign-result", "foreign-large"]
)
async def test_other_rpc_id_is_not_this_calls_reply(endpoint, kind):
    endpoint.status, endpoint.kind = 200, kind
    with pytest.raises(MCPToolOutcomeUnknown) as caught:
        await endpoint.invoke()
    assert caught.value.rpc_code is None
    assert "quota" not in str(caught.value)
    assert endpoint.posts == 1 and endpoint.row["result"] is None


async def test_client_error_is_not_a_server_rpc_code(endpoint):
    endpoint.status, endpoint.kind = 200, "text"
    with pytest.raises(MCPToolOutcomeUnknown) as caught:
        await endpoint.invoke()
    assert caught.value.http_status == 200
    assert caught.value.rpc_code is None
    if httpx_module().__name__ == "httpx2":
        assert caught.value.diagnostic["client_rpc_code"] == -32600
    assert endpoint.posts == 1


@pytest.mark.parametrize("kind", ["large", "sse-result"])
async def test_normal_large_and_streamed_results_are_replayable(endpoint, kind):
    endpoint.status, endpoint.kind = 200, kind
    for _ in range(2):
        result = await endpoint.invoke()
        text = result["content"][0]["text"]
        assert text == ("done" if kind == "sse-result" else "x" * (1024**2 + 1))
    assert endpoint.posts == 1


@pytest.mark.parametrize("api_key", [None, "synthetic"])
@pytest.mark.parametrize("mode", ["result", "sse-result", "legacy"])
async def test_static_and_no_auth_mcp_keep_http_and_legacy_sse(
    endpoint, monkeypatch, api_key, mode
):
    monkeypatch.setenv("NO_PROXY", "127.0.0.1")
    endpoint.status = 200
    endpoint.kind = "result" if mode == "legacy" else mode
    config = MCPServerConfig(
        name="fixture",
        url=endpoint.base_url + ("/sse" if mode == "legacy" else "/mcp"),
        transport="sse" if mode == "legacy" else "streamable-http",
        api_key=api_key,
    )
    platform = PlatformMcpTools(api_key_configs=[config], timeout=3)
    async with asyncio.timeout(5):
        (tool,) = await platform.discover_api_key_tools()
        assert await tool.ainvoke({}) == "done"
    assert endpoint.posts == 1
    assert endpoint.authorized == bool(api_key)


@pytest.mark.parametrize("oversized", [True, False])
async def test_sse_chunk_boundaries_do_not_limit_the_original_consumer(oversized):
    from ksadk.mcp_runtime._response import observe_reply

    http = httpx_module()
    note = "x" * (1024 * 1024 + 1) if oversized else "请检查参数"
    chunks = [
        b"event: message\r",
        b'\ndata: {"jsonrpc":"2.0",\r\n',
        b'data: "id":7, "error":{"code":42001,"message":"',
        note.encode()[:1],
        note.encode()[1:],
        b'"}}\r',
        b"\n\r",
        b"\n",
    ]

    class Stream(http.AsyncByteStream):
        async def __aiter__(self):
            for chunk in chunks:
                yield chunk

    response = http.Response(200, headers={"Content-Type": "text/event-stream"}, stream=Stream())
    seen = {}
    await observe_reply(response, 7, seen, lambda: pytest.fail("valid response"))
    assert not response.is_stream_consumed
    assert "".join([c async for c in response.aiter_text()]) == b"".join(chunks).decode()
    if oversized:
        assert seen["diagnostic"]["capture"] == "partial"
        assert "rpc_code" not in seen
    else:
        assert seen["rpc_message"] == note
        assert seen["rpc_code"] == 42001


@pytest.mark.parametrize("foreign", [True, False])
async def test_large_sse_keeps_rpc_binding(endpoint, foreign):
    endpoint.status = 200
    endpoint.kind = "sse-foreign-large" if foreign else "sse-large"
    async with asyncio.timeout(10):
        if foreign or httpx_module().__name__ == "httpx2":
            # 2.x enforces its own 1 MiB SSE transport limit.
            with pytest.raises(MCPToolOutcomeUnknown):
                await endpoint.invoke()
            assert endpoint.row["result"] is None
        else:
            result = await endpoint.invoke()
            assert len(result["content"][0]["text"]) == 1024**2 + 1
    assert endpoint.posts == 1
