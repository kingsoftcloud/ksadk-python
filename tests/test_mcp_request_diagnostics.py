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
    assert caught.value.request_id.startswith("mcp-") and len(caught.value.request_id) == 36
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
    assert seen[2] == "external" and len(seen[1]) == 36
    assert current_mcp_request_id() is None
    for rid in seen.values():
        assert f"MCP started request_id={rid}" in caplog.text
        assert f"MCP completed request_id={rid}" in caplog.text


async def test_broker_and_catalog_never_receive_tool_request_header(monkeypatch, caplog):
    from ksadk.mcp_runtime.oauth import transport

    received = []

    async def broker(request):
        received.append(request.headers.get("X-Ksc-Request-Id"))
        assert "request_id" not in json.loads(request.content)
        return httpx.Response(
            200, json={"status": "authorized"}, headers={"X-Ksc-Request-Id": "gateway-id"}
        )

    def factory(credential):
        @asynccontextmanager
        async def client(*, headers, timeout):
            received.append(headers.get("X-Ksc-Request-Id"))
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
    assert received == [None, None]
    assert "provider_request_id=gateway-id" in caplog.text
    assert current_mcp_request_id() is None
    with pytest.raises(ValueError), mcp_request_context("unsafe\r\ninjected: value"):
        pytest.fail("header injection")


def test_request_id_is_stable_within_one_run(monkeypatch):
    from ksadk.mcp_runtime._request import logged_call

    authority = SimpleNamespace(run_id="first")
    monkeypatch.setattr(run_authority, "current_run_event_authority", lambda: authority)

    def request(key, explicit=None):
        with logged_call("demo", "Read", request_key=key, request_id=explicit) as call:
            return call.request_id

    original = request("one")
    assert original == request("one") != request("two")
    authority.run_id = "second"
    assert original != request("one")
    with mcp_request_context("bound"):
        assert request("one") == "bound"
        assert request("one", "explicit") == "explicit"


async def test_metadata_support_checked_before_sending():
    from ksadk.mcp_runtime._wire import invoke_tool

    sent = []

    async def legacy(name, arguments):
        sent.append(name)

    async def modern(name, arguments, *, meta=None):
        sent.append(meta)
        raise TypeError("after sending")

    with mcp_request_context("example"):
        await invoke_tool(SimpleNamespace(call_tool=legacy), "Read", {})
        with pytest.raises(TypeError, match="after sending"):
            await invoke_tool(SimpleNamespace(call_tool=modern), "Read", {})
    assert sent == ["Read", None]


@pytest.mark.parametrize("resource", [True, False])
@pytest.mark.parametrize("outcome", ["TIMEOUT", "INVALID_JSON", "HTTP_STATUS"])
async def test_discovery_diagnostics_keep_original_code(resource, outcome):
    from ksadk.mcp_runtime.oauth.local.protocol import MCPConnection, OAuthError, OAuthProtocol

    url = "https://resource.example/mcp"
    issuer = "https://issuer.example"
    config = MCPConnection(
        id="demo", resource=url, issuer=issuer, redirect_uri="https://client.example/callback"
    )

    def provider(request):
        if str(request.url) == url:
            return httpx.Response(401)
        if resource == (request.url.host == "resource.example"):
            if outcome == "TIMEOUT":
                raise httpx.ReadTimeout("private")
            if outcome == "INVALID_JSON":
                return httpx.Response(502, text="private")
            return httpx.Response(503, json={"error": "private"})
        return httpx.Response(200, json={"resource": url, "authorization_servers": [issuer]})

    async with httpx.AsyncClient(transport=httpx.MockTransport(provider)) as client:
        with pytest.raises(OAuthError) as error:
            await OAuthProtocol(client).metadata(config)
    exc = error.value
    expected = (
        "OAUTH_RESOURCE_MISMATCH"
        if resource and outcome == "HTTP_STATUS"
        else "OAUTH_DISCOVERY_FAILED"
    )
    assert exc.code == expected
    assert exc.reason == outcome
    assert exc.phase == ("discovery_resource" if resource else "discovery_metadata")
    assert exc.http_status == {"TIMEOUT": None, "INVALID_JSON": 502, "HTTP_STATUS": 503}[outcome]
    assert "private" not in str(exc)


def test_mcp_transport_span_drops_provider_text_before_sdk_export():
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export import SimpleSpanProcessor
    from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
    from opentelemetry.trace import Status, StatusCode

    from ksadk.tracing.setup import _register_span_processor

    exporter = InMemorySpanExporter()
    provider = TracerProvider()
    _register_span_processor(provider, SimpleSpanProcessor(exporter))
    try:
        tracer = provider.get_tracer("mcp-python-sdk")
        with tracer.start_as_current_span("MCP send tools/call Read") as span:
            span.set_status(Status(StatusCode.ERROR, "private"))
            span.set_attribute("unexpected", "private")
            span.add_event("private")
        (record,) = exporter.get_finished_spans()
        assert record.status.status_code == StatusCode.ERROR
        assert record.name == "MCP send tools/call"
        assert "private" not in record.to_json()
        for name, expected in (
            ("MCP send initialize", "MCP send initialize"),
            ("MCP send tools/list", "MCP send tools/list"),
            ("MCP send resources/read private", "MCP send resources/read"),
            ("MCP send private", "mcp.transport"),
        ):
            with tracer.start_as_current_span(name):
                pass
            assert exporter.get_finished_spans()[-1].name == expected
    finally:
        provider.shutdown()


async def test_logged_key_is_opaque_without_changing_ledger_key(connection, caplog):
    connection.call_tool.side_effect = None
    connection.call_tool.return_value = SimpleNamespace(model_dump=lambda **kw: {"isError": False})
    ext = SimpleNamespace(claim_dispatch=AsyncMock(return_value=None), finish_dispatch=AsyncMock())
    keys = ["order-13800000000", "order-13800000000", "different"]
    caplog.set_level(logging.INFO, "ksadk.mcp_runtime")
    with oauth.bind_oauth_extension(ext):
        for key in keys:
            await call_mcp_tool("demo", "Read", {}, request_key=key)
    assert [call.args[1] for call in ext.claim_dispatch.await_args_list] == keys
    assert [call.args[1] for call in ext.finish_dispatch.await_args_list] == keys
    records = [record for record in caplog.records if hasattr(record, "mcp_request_key")]
    assert keys[0] not in caplog.text
    assert all(keys[0] not in str(vars(record)) for record in records)
    labels = [record.mcp_request_key for record in records if "MCP started" in record.getMessage()]
    assert len(labels) == 3 and labels[0] == labels[1] != labels[2]
    assert all(label.startswith("hmac:") for label in labels)


@pytest.mark.parametrize("method", ["GET", "POST", "DELETE"])
async def test_explicit_trace_headers_are_isolated_from_automatic_context(method):
    from ksadk._mcp_compat import httpx_module
    from ksadk.mcp_runtime._wire import Exchange

    backend = httpx_module()
    supplied = {"TrAceParenT": "explicit-parent", "BAGGAGE": "example=local", "X-Test": "custom"}
    original = dict(supplied)
    message = {
        "method": "tools/call",
        "params": {
            "_meta": {"traceparent": "ambient", "baggage": "ambient", "other": "keep"},
            "arguments": {"_meta": {"baggage": "business"}},
        },
    }
    for config in (supplied, None):
        request = backend.Request(
            method,
            "https://example.invalid/mcp",
            headers={"traceparent": "ambient", "tracestate": "ambient", "baggage": "ambient"},
            json=message if method == "POST" else None,
        )
        await Exchange(configured_headers=config).request(request)
        assert request.headers.get("traceparent") == ("explicit-parent" if config else None)
        assert request.headers.get("baggage") == ("example=local" if config else None)
        assert "tracestate" not in request.headers
        if method == "POST":
            params = json.loads(request.content)["params"]
            assert params["_meta"] == {"other": "keep"}
            assert params["arguments"] == message["params"]["arguments"]
    assert supplied == original


@pytest.mark.parametrize("field", ["success", "ok"])
async def test_explicit_business_failure_is_observation_only(field, connection, caplog):
    raw = {
        "isError": False,
        "content": [],
        "structuredContent": {field: False},
        "_meta": {
            "error": {"message": "本月额度已用尽", "code": "NovelLimit", "other": "private-meta"}
        },
    }
    connection.call_tool.side_effect = None
    connection.call_tool.return_value = SimpleNamespace(model_dump=lambda **kwargs: raw)
    ext = SimpleNamespace(claim_dispatch=AsyncMock(return_value=None), finish_dispatch=AsyncMock())
    with oauth.bind_oauth_extension(ext):
        assert await call_mcp_tool("demo", "Read", {}, request_key="read") == raw
    ext.finish_dispatch.assert_awaited_once()
    events = [
        json.loads(r.getMessage())
        for r in caplog.records
        if "mcp.downstream_error" in r.getMessage()
    ]
    assert len(events) == 1
    assert events[0]["message"] == "本月额度已用尽"
    assert events[0]["tool_error_code"] == "NovelLimit"
    assert "private-meta" not in caplog.text


@pytest.mark.parametrize("echo", ["workload-opaque", "downstream-opaque", "13800000000"])
async def test_broker_response_id_does_not_log_credentials(echo, caplog):
    async def respond(request):
        return httpx.Response(
            200, json={"access_token": "downstream-opaque"}, headers={"X-Ksc-Request-Id": echo}
        )

    caplog.set_level(logging.INFO, "ksadk.mcp_runtime")
    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        client = BrokerClient("https://broker.example", lambda: "workload-opaque", http=http)
        with mcp_request_context("caller"):
            assert (await client.call("LookupMcpCredential"))["access_token"] == "downstream-opaque"
    assert not any(hasattr(r, "mcp_provider_request_id") for r in caplog.records)
    assert echo not in caplog.text


def test_response_id_does_not_echo_active_bearer(caplog):
    from ksadk.mcp_runtime._diagnostics import remember_bearer
    from ksadk.mcp_runtime._request import log_provider_request_id, logged_call

    caplog.set_level(logging.INFO, "ksadk.mcp_runtime")
    with logged_call("example", "Read", arguments={"password": "arg-marker"}):
        remember_bearer("opaque-credential")
        for marker in ("opaque-credential", "prefix-opaque-credential", "arg-marker"):
            log_provider_request_id(
                "mcp", httpx.Response(200, headers={"X-Ksc-Request-Id": marker})
            )
    assert not any(hasattr(r, "mcp_provider_request_id") for r in caplog.records)
    assert "opaque-credential" not in caplog.text and "arg-marker" not in caplog.text


@pytest.mark.parametrize("request_id", [None, "explicit-correlation"])
async def test_model_gets_only_stable_error_and_opted_in_id(monkeypatch, request_id):
    from contextlib import nullcontext

    from ksadk.mcp_runtime.oauth.tools import McpOAuthTools
    from tests.test_mcp_oauth_agent import ai_call

    exc = BrokerError(
        "CONNECTION_FAILED",
        request_id=request_id or "generated",
        phase="list_tools",
        reason="HTTP_STATUS",
        http_status=503,
        rpc_code=-32603,
        rpc_message="private explanatory text",
    )
    monkeypatch.setattr(oauth, "list_mcp_tools", AsyncMock(side_effect=exc))
    component = McpOAuthTools(["cloud"])
    msg = ai_call("connect_cloud", "id")
    with mcp_request_context(request_id) if request_id else nullcontext():
        update = await component._execute_call({"messages": [msg]}, {}, msg.tool_calls[0])
    reply = update["messages"][0]
    expected = {"error": "CONNECTION_FAILED"}
    if request_id:
        expected["error_info"] = {"request_id": request_id}
    assert reply.status == "error" and json.loads(reply.content) == expected
    assert exc.rpc_code == -32603 and exc.http_status == 503


@pytest.mark.parametrize("in_replay", [False, True])
def test_private_request_id_stays_on_wire_not_logs_or_trace(in_replay, monkeypatch, caplog):
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export import SimpleSpanProcessor
    from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

    from ksadk.mcp_runtime._request import log_provider_request_id, logged_call
    from ksadk.tracing import setup

    provider = TracerProvider()
    exporter = InMemorySpanExporter()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    monkeypatch.setattr(setup, "get_tracer", provider.get_tracer)
    caplog.set_level(logging.INFO, "ksadk.mcp_runtime")
    private = "test-13900000000"
    active = "safe-repeat" if in_replay else private
    with pytest.raises(MCPToolOutcomeUnknown) as caught:
        with logged_call("sample", "Read", request_id=active) as call:
            assert current_mcp_request_id() == call.request_id == active
            log_provider_request_id(
                "mcp", httpx.Response(200, headers={"X-Ksc-Request-Id": "upstream"})
            )
            raise MCPToolOutcomeUnknown(
                "MCP_TOOL_OUTCOME_UNKNOWN",
                request_id=private,
                diagnostic={"source": "rpc", "message": "fixture"},
            )
    assert caught.value.request_id == private
    assert current_mcp_request_id() is None
    (span,) = exporter.get_finished_spans()
    assert span.attributes["mcp.status"] == "failed"
    if in_replay:
        assert span.attributes["mcp.request_id"] == active
    else:
        assert "langfuse.observation.output" in span.attributes
    assert private not in repr(dict(span.attributes))
    assert private not in repr([vars(r) for r in caplog.records])
    assert private not in str(caught.value)
    provider.shutdown()


def test_private_id_not_copied_to_exception_diagnostics_or_model():
    from ksadk.mcp_runtime._request import logged_call

    private = "test-13900000000"
    with pytest.raises(ValueError) as caught:
        with logged_call("sample", "Read", request_id=private):
            raise ValueError("invalid")
    assert private not in repr(caught.value.mcp_diagnostic)
    assert private not in repr(caught.value.__notes__)
    failure = BrokerError("FAILED", request_id=private)
    assert failure.public_error(include_request_id=True) == {"error": "FAILED"}
    assert failure.request_id == private
