"""Request-scoped resource metadata, including real HTTP client hooks and recovery."""

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from ksadk._mcp_compat import httpx_module
from ksadk.events import run_authority
from ksadk.mcp_runtime._metadata import (
    REQUEST_META,
    bind_mcp_context,
    call_options,
    outbound,
    preflight,
    validate_headers,
    validated_context,
)
from ksadk.mcp_runtime.oauth import BrokerError, McpOAuthTools, call_mcp_tool, create_mcp_agent
from ksadk.mcp_runtime.oauth import langgraph as oauth
from ksadk.mcp_runtime.oauth import transport

POLICY = {"cloud": {"lookup": {"headers": ["X-App-Scene"], "namespaces": ["com.example"]}}}


@pytest.fixture
def allowed(monkeypatch):
    monkeypatch.setenv("KSADK_MCP_REQUEST_METADATA", "1")
    monkeypatch.setenv("KSADK_MCP_REQUEST_POLICY", json.dumps(POLICY))


def mapping(connection, tool, inputs):
    assert (connection, tool) == ("cloud", "lookup")
    with pytest.raises(TypeError):
        inputs["scene"] = "override"
    return {
        "request_headers": {"X-App-Scene": inputs["scene"]},
        "request_meta": {"com.example/channel": {"items": [inputs["channel"], 1, False, None]}},
    }


@pytest.mark.parametrize(
    "name",
    [
        "Authorization",
        "Host",
        "X-Forwarded-Host",
        "X_Forwarded_Host",
        "Cookie",
        "Connection",
        "content-type",
        "x-request-id",
        "x-ksc-request-id",
        "traceparent",
        "MCP-Session-Id",
        "Mcp-Protocol-Version",
        "X-MCP-Extensions",
        "Proxy-Authorization",
        "x-b3-traceid",
        "baggage",
        "X-Api-Key",
        "X-App-Token",
        "Content-Length",
        " Content",
        "tracestate",
        "Transfer-Encoding",
    ],
)
def test_reserved_even_if_configured(name):
    with pytest.raises(ValueError, match="MCP_HEADER_NOT_ALLOWED"):
        validate_headers({name: "hello"})


@pytest.mark.parametrize(
    "headers",
    [
        {"X-Scene": "begin", "x-scene": "end"},
        {"X-F": " leading"},
        {"X-F": "%s" % ("z" * 1025)},
        {"X-F": "x\nUser-Agent: fake"},
        {"X-F": "non-ascii-图"},
        {"X-F": "x\t"},
        {f"X-{n}": "v" for n in range(17)},
        {f"X-{n}": "v" * 1024 for n in range(8)},
    ],
)
def test_header_limits(headers):
    with pytest.raises(ValueError):
        validate_headers(headers)


@pytest.mark.parametrize(
    "bad",
    [
        {"com.example/a": [[[[[0]]]]]},
        {"com.example/a": {5: 1}},
        {"com.example/a": float("inf")},
        {"com.example/a": float("nan")},
        {"com.example/a": "图" * 2730},
        {"com.example/a": set()},
        {"io.modelcontextprotocol/key": "x"},
        {"com.ksyun.ksadk/requestId": "x"},
        {"com.example/traceparent": "x"},
        {"com.example/": "x"},
        {"com.foo/bar": "x"},
        {"progressToken": "x"},
        {f"com.example/{n}": "x" for n in range(16)},
    ],
)
def test_meta_limits(allowed, bad):
    with pytest.raises(BrokerError, match="MCP_REQUEST_METADATA_INVALID"):
        outbound("cloud", "lookup", None, bad, "id")


def test_only_bound_destinations(allowed, monkeypatch):
    with pytest.raises(BrokerError, match="MCP_HEADER_NOT_ALLOWED"):
        outbound("other", "lookup", {"X-App-Scene": "preview"}, None, "id")
    with pytest.raises(BrokerError, match="MCP_HEADER_NOT_ALLOWED"):
        outbound("cloud", "write", {"X-App-Scene": "preview"}, None, "id")
    with pytest.raises(BrokerError, match="MCP_REQUEST_METADATA_INVALID"):
        call_options("cloud", "lookup", mapping, None, None)
    cyclic = []
    cyclic.append(cyclic)
    with pytest.raises(BrokerError):
        outbound("cloud", "lookup", None, {"com.example/cycle": cyclic}, "id")
    fields = outbound("cloud", "lookup", {"X-App-Scene": "p"}, None, "id")
    legacy = SimpleNamespace(call_tool=lambda a, b: None)
    with pytest.raises(BrokerError, match="MCP_REQUEST_METADATA_INVALID"):
        preflight(legacy, fields, {"X-App-Scene": "static"})
    with pytest.raises(BrokerError, match="MCP_REQUEST_METADATA_UNSUPPORTED"):
        preflight(legacy, fields, {})
    monkeypatch.delenv("KSADK_MCP_REQUEST_METADATA")
    assert outbound("cloud", "lookup", None, None, "id") is None
    with pytest.raises(BrokerError, match="MCP_REQUEST_METADATA_UNSUPPORTED"):
        outbound("cloud", "lookup", {}, None, "id")


async def test_isolated_actual_sessions(allowed, monkeypatch):
    backend = httpx_module()
    logs = []
    saved = []
    marker = "synthetic-test-value"

    async def respond(request):
        assert "X-Ksc-Request-Id" not in request.headers
        assert request.headers["x-app-client"] == "static"
        assert request.headers["x-app-service-key"] == marker
        assert request.headers["authorization"] == "Bearer fixture"
        if request.method != "POST":
            assert "X-App-Scene" not in request.headers and "X-Request-Id" not in request.headers
            return backend.Response(405)
        body = json.loads(request.content)
        method = body["method"]
        meta = body.get("params", {}).get("_meta", {})
        if method != "tools/call":
            assert "X-App-Scene" not in request.headers and "X-Request-Id" not in request.headers
            assert REQUEST_META not in meta and "com.example/channel" not in meta
        if method == "initialize":
            result = {
                "protocolVersion": body["params"]["protocolVersion"],
                "serverInfo": {"name": "fake", "version": "1"},
                "capabilities": {"tools": {}},
            }
        elif method == "notifications/initialized":
            return backend.Response(202)
        elif method == "tools/list":
            result = {"tools": [{"name": "lookup", "inputSchema": {"type": "object"}}]}
        else:
            assert method == "tools/call"
            rid = request.headers["X-Request-Id"]
            assert body["params"]["arguments"] == {"_meta": {"traceparent": "user data"}}
            assert meta[REQUEST_META] == rid
            scene = request.headers["X-App-Scene"]
            assert meta["com.example/channel"]["items"] == [scene + "-channel", 1, False, None]
            logs.append((scene, rid))
            result = {"content": [{"type": "text", "text": "document"}]}
        return backend.Response(200, json={"jsonrpc": "2.0", "id": body["id"], "result": result})

    import ksadk

    resource = "https://example.invalid/mcp"
    monkeypatch.setattr(
        ksadk,
        "_MCP_RESOURCE_HEADER_BINDINGS",
        json.dumps({resource: {"x-app-service-key": "TEST_SERVICE_VAR"}}),
    )
    monkeypatch.setenv("TEST_SERVICE_VAR", marker)

    def client(_):
        return lambda **kw: backend.AsyncClient(transport=backend.MockTransport(respond), **kw)

    cred = {
        "config_ref": "abc",
        "grant_version": 1,
        "access_token": "fixture",
        "resource": resource,
        "resource_headers": {"x-app-client": "static"},
        "resource_headers_env": {"x-app-service-key": "TEST_SERVICE_VAR"},
    }
    monkeypatch.setattr(transport, "http_client_factory", client)
    monkeypatch.setattr(oauth, "_authorized_credential", AsyncMock(return_value=cred))
    monkeypatch.setattr(
        run_authority, "current_run_event_authority", lambda: SimpleNamespace(run_id="run-example")
    )
    ext = SimpleNamespace(claim_dispatch=AsyncMock(return_value=None), finish_dispatch=AsyncMock())

    async def invoke(n):
        inputs = {"scene": n, "channel": n + "-channel"}
        with bind_mcp_context({"cloud": {"lookup": inputs}}):
            inputs.clear()
            await asyncio.sleep(0)
            opts = call_options("cloud", "lookup", mapping, saved.append, None)
            return await call_mcp_tool(
                "cloud", "lookup", {"_meta": {"traceparent": "user data"}}, request_key=n, **opts
            )

    with oauth.bind_oauth_extension(ext):
        results = await asyncio.gather(invoke("call-1"), invoke("call-2"))
        assert all(item["content"][0]["text"] == "document" for item in results)
        assert len(logs) == 2 and len(set(r for _, r in logs)) == 2
        assert dict(logs)["call-1"] == "mcp-1efa3c889f1336b7ddd02b4d92aa2888"
        assert set(s.request_id for s in saved) == set(r for _, r in logs)
        assert all(
            s.source == "tool" and s.result["content"][0]["text"] == "document" for s in saved
        )
        assert ext.finish_dispatch.await_count == 2
        with pytest.raises(BrokerError, match="MCP_HEADER_NOT_ALLOWED"):
            await call_mcp_tool(
                "cloud", "lookup", {}, request_key="bad", request_headers={"Host": "untrusted"}
            )
        cred["resource_headers"]["x-app-scene"] = "static"
        with pytest.raises(BrokerError, match="MCP_REQUEST_METADATA_INVALID"):
            await invoke("collision")
        assert ext.claim_dispatch.await_count == 2 and len(logs) == 2


def test_public_entry_points_propagate_hooks(allowed):
    options = dict(request_metadata=mapping, on_mcp_response=list().append, on_mcp_body_chunk=print)
    env = McpOAuthTools.from_env("[]", extra_oauth_servers=["cloud"], **options)
    assert env.oauth._hooks == tuple(options.values())
    model = SimpleNamespace()
    assert create_mcp_agent(model, mcp_servers=["cloud"], **options)
    assert create_mcp_agent(model, mcp_servers=["cloud"], include_env_mcp=True, **options)


@pytest.mark.parametrize("kind", ["adk", "fake"])
async def test_worker_only_original_snapshot_bound_and_recovered(allowed, kind):
    from ksadk.kernel.worker import AgentKernelWorker
    from tests.kernel.control_harness import AGENT, FakeAdapter, command, kernel_stack

    snapshots = []

    def read_inputs():
        call_options("cloud", "lookup", lambda c, t, i: snapshots.append(dict(i)) or {}, None, None)

    class Reader(FakeAdapter):
        async def stream(self, handle):
            read_inputs()
            if False:
                yield

    adapter = Reader()
    adapter.runtime.runtime_type = kind
    stack = await kernel_stack(adapter=adapter)
    lease = await stack.lease()
    permitted = {"cloud": {"lookup": {"scene": "first", "channel": "web"}}}
    await stack.kernel.submit(
        command(
            payload={
                "content": {"text": "user", "mcp_context": {"scene": "fake"}},
                "mcp_context": permitted,
            }
        ),
        permit=stack.permit("enqueue"),
    )
    worker = AgentKernelWorker(
        stack.store, adapter_factory=lambda: adapter, session_events=stack.events
    )
    rec = await worker.run_once(AGENT, lease)
    assert rec.outcome == "completed"
    assert adapter.start_requests[-1].metadata["mcp_context"] == permitted
    run = await stack.store.load_run(rec.run_id)
    other = AgentKernelWorker(
        stack.store, adapter_factory=lambda: adapter, session_events=stack.events
    )

    async def inspect(*args):
        read_inputs()

    other._consume_bound_stream = inspect
    await other._consume_stream(None, run, None)
    read_inputs()
    assert snapshots == [permitted["cloud"]["lookup"]] * 2 + [{}]
    for event in await stack.events.read("s1", 0, 30):
        if event.event_type == "control.run_transition":
            assert "mcp_context" not in event.payload
    for value in [{"cloud": {"lookup": {"scene": ["x"]}}}, {"cloud": {"lookup": {"scene": "x\r"}}}]:
        with pytest.raises(ValueError):
            validated_context(value)
