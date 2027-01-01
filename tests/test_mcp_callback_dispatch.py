"""Check callback timing with the installed MCP client and reopened durable receipts."""

import asyncio
import json
from types import SimpleNamespace

import pytest

from ksadk._mcp_compat import httpx_module
from ksadk.events import run_authority
from ksadk.kernel.sqlite_store import SQLiteAgentKernelStore
from ksadk.mcp_runtime.oauth import BrokerError, MCPToolOutcomeUnknown, call_mcp_tool
from ksadk.mcp_runtime.oauth import langgraph as oauth
from ksadk.mcp_runtime.oauth.local.runtime import LocalAuthorizationExtension

http = httpx_module()
_PRIVATE = "person@example.invalid"
_TOOL = {
    "content": [{"type": "text", "text": "quota"}],
    "_meta": {"custom": _PRIVATE},
    "newField": {"code": "UnregisteredCode"},
}


@pytest.fixture
def client(tmp_path, monkeypatch):
    state = SimpleNamespace(
        first="ok",
        sent=0,
        rotated=0,
        callbacks=[],
        chunks=[],
        checkpoints=[],
        order=[],
        followups=0,
        bad_receipt=False,
        broken=False,
        mark=False,
        slow=False,
        waiting=asyncio.Event(),
    )

    async def respond(_transport, request):
        if request.method == "GET" and request.headers.get("last-event-id") == "cursor":
            state.followups += 1
            if state.first == "resume-foreign":
                state.rpc = "not-this-call"
            payload = json.dumps({"jsonrpc": "2.0", "id": state.rpc, "result": _TOOL})
            return http.Response(
                200, text=f"data: {payload}\n\n", headers={"content-type": "text/event-stream"}
            )
        if request.method != "POST":
            return http.Response(405)
        frame = json.loads(request.content)
        method = frame["method"]
        if method == "initialize":
            result = {
                "protocolVersion": frame["params"]["protocolVersion"],
                "serverInfo": {"name": "fixture", "version": "1"},
                "capabilities": {"tools": {}},
            }
        elif method in ("notifications/initialized", "notifications/cancelled"):
            return http.Response(202)
        elif method == "tools/list":
            result = {"tools": [{"name": "lookup", "inputSchema": {"type": "object"}}]}
        else:
            assert method == "tools/call"
            state.sent += 1
            state.order.append("send")
            state.rpc = frame["id"]
            if state.sent == 1:
                if state.first == "rotate":
                    return http.Response(401, json={"error": "invalid_token"})
                if state.first in {"large-denial", "large-text", "partial-response", "partial-sse"}:

                    class Body(http.AsyncByteStream):
                        async def __aiter__(self):
                            if state.first == "partial-response":
                                yield b"unconfirmed"
                                raise OSError("response interrupted")
                            if state.first == "partial-sse":
                                yield b'data: {"jsonrpc":"2.0","id":'
                                return
                            for i in range(0, len(state.data), 8192):
                                yield state.data[i : i + 8192]

                    media = "text/plain"
                    if state.first == "large-denial":
                        media = "application/json"
                        state.data = json.dumps(
                            {
                                "jsonrpc": "2.0",
                                "id": frame["id"],
                                "result": {
                                    "content": [
                                        {"type": "text", "text": "x" * (1024 * 1024 + 300000)}
                                    ]
                                },
                            }
                        ).encode()
                    if state.first == "large-text":
                        state.data = b"x" * (1024 * 1024 + 300000)
                    if state.first == "partial-sse":
                        media = "text/event-stream"
                    return http.Response(
                        200 if state.first == "partial-sse" else 401,
                        stream=Body(),
                        headers={"Content-Type": media},
                    )
                if state.first == "busy":
                    return http.Response(503, text="服务忙 " + _PRIVATE)
                if state.first == "rpc":
                    return http.Response(
                        400,
                        json={
                            "jsonrpc": "2.0",
                            "id": frame["id"],
                            "error": {"code": 42002, "message": "quota", "data": {"raw": _PRIVATE}},
                        },
                    )
                if state.first == "redirect":
                    return http.Response(
                        302, text="move", headers={"Location": "https://other.invalid/" + _PRIVATE}
                    )
                if state.first == "disconnect":
                    raise http.ReadError("unconfirmed")
                if state.first.startswith("resume"):
                    return http.Response(
                        200,
                        text="id: cursor\nretry: 1\ndata: \n\n",
                        headers={"content-type": "text/event-stream"},
                    )
            result = {**_TOOL, "isError": state.first == "tool_error"}
        return http.Response(200, json={"jsonrpc": "2.0", "id": frame["id"], "result": result})

    async def credential(*_args, rejected_grant_version=None):
        if rejected_grant_version is not None:
            state.order.append("authorize")
            state.rotated += 1
        return {
            "_direct": True,
            "config_ref": "fixture",
            "grant_version": 1 + state.rotated,
            "access_token": "synthetic",
            "resource": "https://example.invalid/mcp",
        }

    async def invoke(raise_on_error=False):
        store = SQLiteAgentKernelStore(tmp_path / "ledger.db", None)
        try:
            ledger = LocalAuthorizationExtension(store, None)
            await ledger.ensure_schema()
            if state.bad_receipt:
                finish = ledger.finish_dispatch

                async def fail(run, key, digest, result):
                    state.order.append("receipt")
                    if state.first == "zero-row":
                        return await finish(run, key, digest + "-other", result)
                    raise OSError("failed receipt")

                ledger.finish_dispatch = fail

            async def inspect_reply(snapshot):
                state.order.append("callback")
                state.callbacks.append(snapshot)
                async with ledger._connection() as db:
                    row = await db.fetchrow("SELECT result FROM mcp_tool_dispatches")
                state.checkpoints.append(
                    "absent" if row is None else "empty" if row["result"] is None else "saved"
                )
                if state.first == "cancel":
                    state.waiting.set()
                    await asyncio.sleep(10)
                if state.first == "interrupt":
                    from langgraph.errors import GraphInterrupt

                    raise GraphInterrupt(())
                if state.broken:
                    raise RuntimeError(_PRIVATE)
                return state.mark

            async def chunk(request_id, attempt, data):
                state.chunks.append((request_id, attempt, data))
                if state.first == "cancel-chunk":
                    state.waiting.set()
                    await asyncio.sleep(10)
                if state.slow:
                    await asyncio.sleep(10)
                if state.broken:
                    raise RuntimeError(_PRIVATE)

            with oauth.bind_oauth_extension(ledger):
                async with asyncio.timeout(5):
                    return await call_mcp_tool(
                        "fixture",
                        "lookup",
                        {},
                        request_key="key",
                        raise_on_error=raise_on_error,
                        on_mcp_response=inspect_reply,
                        on_mcp_body_chunk=chunk,
                    )
        finally:
            await store.close()

    monkeypatch.setattr(http.AsyncHTTPTransport, "handle_async_request", respond)
    monkeypatch.setattr(oauth, "_authorized_credential", credential)
    monkeypatch.setattr(
        run_authority, "current_run_event_authority", lambda: SimpleNamespace(run_id="run")
    )
    state.invoke = invoke
    return state


async def test_rotation_delivers_after_release_and_after_commit_before_replay(client):
    client.first = "rotate"
    first = await client.invoke()
    assert await client.invoke() == first
    assert client.order == ["send", "callback", "authorize", "send", "callback"]
    assert client.checkpoints == ["absent", "saved"]
    assert client.sent == 2 and client.rotated == 1
    assert [v.attempt for v in client.callbacks] == [1, 2]
    denied, saved = client.callbacks
    assert denied.request_id == saved.request_id
    assert denied.http_status == 401 and json.loads(denied.body)["error"] == "invalid_token"
    assert saved.result["newField"]["code"] == "UnregisteredCode"
    assert [item[1] for item in client.chunks] == [1, 2]


@pytest.mark.parametrize("raise_on_error", [True, False])
async def test_declared_failure_has_a_receipt_before_callback(client, raise_on_error):
    client.first = "tool_error"
    if raise_on_error:
        with pytest.raises(BrokerError, match="MCP_TOOL_FAILED"):
            await client.invoke(True)
    else:
        assert (await client.invoke())["isError"]
    assert (await client.invoke())["isError"]
    assert client.checkpoints == ["saved"] and client.sent == 1
    assert client.callbacks[0].result["_meta"]["custom"] == _PRIVATE


@pytest.mark.parametrize(
    "failure", ["busy", "rpc", "redirect", "disconnect", "receipt", "zero-row"]
)
async def test_unknown_outcome_never_redispatches_or_recalls_inspection(client, failure, caplog):
    client.first = failure
    client.bad_receipt = failure in ("receipt", "zero-row")
    for _ in range(2):
        with pytest.raises(MCPToolOutcomeUnknown) as caught:
            await client.invoke()
        assert _PRIVATE not in str(caught.value)
    assert client.sent == 1 and client.checkpoints == ["empty"]
    (seen,) = client.callbacks
    if failure == "busy":
        assert seen.http_status == 503 and seen.source == "http"
        assert _PRIVATE in seen.body.decode()
    elif failure == "rpc":
        assert seen.http_status == 400 and seen.source == "rpc"
        assert seen.rpc_error["data"]["raw"] == _PRIVATE
    elif failure == "redirect":
        assert seen.http_status == 302 and seen.body == b"move"
    elif failure == "disconnect":
        assert seen.source == "transport" and seen.capture == "unavailable"
    else:
        assert seen.source == "tool" and client.order == ["send", "receipt", "callback"]
    assert _PRIVATE not in caplog.text


async def test_marker_is_observational_and_never_replayed(client, caplog):
    client.mark = True
    result = await client.invoke(True)
    assert not result.get("isError")
    assert await client.invoke(True) == result
    assert client.checkpoints == ["saved"] and client.sent == 1
    assert "BUSINESS_ERROR" in caplog.text and _PRIVATE not in caplog.text


@pytest.mark.parametrize("failure", ["raise", "timeout"])
async def test_callback_faults_cannot_reopen_or_fail_a_successful_dispatch(
    client, monkeypatch, failure, caplog
):
    from ksadk.mcp_runtime import _callbacks

    monkeypatch.setattr(_callbacks, "_CHUNK_BUDGET", 0.02)
    client.broken = failure == "raise"
    client.slow = failure == "timeout"
    result = await client.invoke(True)
    assert await client.invoke(True) == result
    assert client.sent == 1 and client.checkpoints == ["saved"]
    assert client.callbacks[0].capture == "partial"
    assert _PRIVATE not in caplog.text


async def test_reconnection_delivers_only_the_bound_business_frame(client):
    client.first = "resume"
    assert (await client.invoke())["content"][0]["text"] == "quota"
    assert client.sent == client.followups == 1
    assert client.checkpoints == ["saved"]
    (seen,) = client.callbacks
    assert seen.binding == "rpc_id" and seen.result["newField"]["code"] == "UnregisteredCode"
    assert json.loads(seen.body)["id"] == client.rpc
    assert len(client.chunks) == 1


async def test_reconnection_cannot_relabel_another_reply(client):
    client.first = "resume-foreign"
    with pytest.raises(MCPToolOutcomeUnknown):
        await client.invoke()
    assert client.sent == client.followups == 1
    assert client.checkpoints == ["empty"]
    (seen,) = client.callbacks
    assert seen.capture == "unavailable" and seen.result is None and not client.chunks


@pytest.mark.parametrize("kind", ["large-denial", "large-text", "partial-response", "partial-sse"])
async def test_large_or_interrupted_response_never_releases_dispatch(client, kind):
    client.first = kind
    for _ in range(2):
        with pytest.raises(MCPToolOutcomeUnknown):
            await client.invoke()
    assert client.sent == 1 and client.rotated == 0
    assert client.checkpoints == ["empty"]
    (seen,) = client.callbacks
    assert seen.capture == "partial" and len(seen.body or b"") <= 1024 * 1024
    if kind == "partial-response":
        assert seen.body == b"unconfirmed"
    if kind == "partial-sse":
        assert not client.chunks
    if kind == "large-text":
        assert b"".join(part for _, _, part in client.chunks) == client.data


@pytest.mark.parametrize("phase", ["cancel", "cancel-chunk", "interrupt"])
async def test_external_control_flow_respects_receipt_boundary(client, phase):
    from langgraph.errors import GraphInterrupt

    client.first = phase
    if phase == "interrupt":
        with pytest.raises(GraphInterrupt):
            await client.invoke()
    else:
        task = asyncio.create_task(client.invoke())
        await asyncio.wait_for(client.waiting.wait(), 3)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    if phase == "cancel-chunk":
        with pytest.raises(MCPToolOutcomeUnknown):
            await client.invoke()
        assert not client.callbacks
    else:
        assert (await client.invoke())["content"][0]["text"] == "quota"
        assert client.checkpoints == ["saved"]
    assert client.sent == 1


@pytest.mark.parametrize("include_env", [True, False])
async def test_agent_preserves_original_raw_extension_after_discovery(
    client, tmp_path, monkeypatch, include_env
):
    from langchain_core.messages import AIMessage, HumanMessage

    from tests.test_mcp_oauth_agent import ScriptedModel, ai_call

    monkeypatch.setenv("KSADK_MCP_SERVERS", "[]")
    model = ScriptedModel(
        responses=[
            ai_call("connect_fixture", "connect"),
            ai_call("fixture__lookup", "read"),
            AIMessage(content="done"),
        ]
    )
    graph = oauth.create_mcp_agent(
        model,
        mcp_servers=["fixture"],
        include_env_mcp=include_env,
        on_mcp_response=client.callbacks.append,
        on_mcp_body_chunk=lambda *item: client.chunks.append(item),
    )
    store = SQLiteAgentKernelStore(tmp_path / "agent.db", None)
    try:
        ledger = LocalAuthorizationExtension(store, None)
        await ledger.ensure_schema()
        with oauth.bind_oauth_extension(ledger):
            result = await graph.ainvoke({"messages": [HumanMessage(content="test")]})
    finally:
        await store.close()
    assert result["messages"][-1].content == "done"
    assert client.sent == 1
    (seen,) = client.callbacks
    assert seen.source == "tool" and seen.result["newField"]["code"] == "UnregisteredCode"
    assert seen.body == client.chunks[0][2]


@pytest.mark.parametrize("api_key", [None, "synthetic"])
async def test_platform_tools_deliver_one_business_frame(client, api_key):
    from ksadk.mcp_runtime import MCPServerConfig
    from ksadk.mcp_runtime.langgraph_mcp import PlatformMcpTools

    config = MCPServerConfig(name="fixture", url="https://example.invalid/mcp", api_key=api_key)
    platform = PlatformMcpTools(api_key_configs=[config], on_mcp_response=client.callbacks.append)
    (tool,) = await platform.discover_api_key_tools()
    assert await tool.ainvoke({}) == "quota"
    assert client.sent == 1
    (seen,) = client.callbacks
    assert seen.result["newField"]["code"] == "UnregisteredCode"
