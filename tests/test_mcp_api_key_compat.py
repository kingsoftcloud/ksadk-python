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
    monkeypatch.setenv("KSADK_MCP_REQUEST_METADATA", "1")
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
            assert request.headers["X-Request-Id"] == "attempt-one"
            if state.failure == "business":
                result = {
                    "isError": False,
                    "content": [],
                    "structuredContent": {"ok": False, "message": "busy " + state.marker},
                }
                return backend.Response(
                    200,
                    json={**envelope, "result": result},
                    headers={"X-Ksc-Request-Id": state.marker},
                )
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


async def test_sdk_filters_mcp_errors_on_tool_and_parent_but_not_same_named_tool(provider):
    import traceback

    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export import SimpleSpanProcessor
    from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
    from opentelemetry.trace import Status, StatusCode

    from ksadk.tracing.setup import _register_span_processor

    provider.failure = "rpc"
    tool, = await provider.platform.discover_api_key_tools()
    with mcp_request_context("attempt-one"), pytest.raises(ExceptionGroup) as caught:
        await tool.ainvoke({})
    # OpenInference records the exception separately on the tool and parent chain.
    # Tool metadata does not propagate up to the parent.
    stack = "".join(traceback.format_exception(caught.value))
    assert provider.marker in stack
    exporter = InMemorySpanExporter()
    traces = TracerProvider()
    _register_span_processor(traces, SimpleSpanProcessor(exporter))
    try:
        tracer = traces.get_tracer("openinference.instrumentation.langchain")
        with tracer.start_as_current_span("parent") as span:
            span.set_attribute("openinference.span.kind", "CHAIN")
            span.set_status(Status(StatusCode.ERROR, stack))
            span.add_event("exception", {"exception.stacktrace": stack})
        with tracer.start_as_current_span(tool.name) as span:
            span.set_attribute("openinference.span.kind", "TOOL")
            span.set_attribute("metadata", json.dumps(tool.metadata))
            span.set_attribute("ksadk.session_id", "fixture-session")
            # Also protect the tool if its stack and exception note were truncated.
            span.set_status(Status(StatusCode.ERROR, provider.marker))
            span.add_event("exception", {"exception.stacktrace": provider.marker})
        with tracer.start_as_current_span(tool.name) as span:
            span.set_attribute("openinference.span.kind", "TOOL")
            span.set_status(Status(StatusCode.ERROR, "ordinary failure"))
            span.add_event("exception", {"exception.stacktrace": "ordinary stack"})
        with tracer.start_as_current_span(tool.name) as span:
            span.set_attribute("openinference.span.kind", "TOOL")
            span.set_attribute("metadata", json.dumps(tool.metadata))
            span.set_attribute("output.value", "success")
        parent, failed, ordinary, success = exporter.get_finished_spans()
        for record in (parent, failed):
            assert record.status.status_code == StatusCode.ERROR
            assert not record.status.description and not record.events
            assert provider.marker not in record.to_json()
        assert failed.attributes["session.id"] == "fixture-session"
        assert ordinary.status.description == "ordinary failure"
        assert ordinary.events[0].attributes["exception.stacktrace"] == "ordinary stack"
        assert success.attributes["output.value"] == "success"
    finally:
        traces.shutdown()



async def test_api_key_business_error_keeps_return_but_not_echoed_key(provider, caplog):
    import logging

    caplog.set_level(logging.INFO, "ksadk.mcp_runtime")
    provider.failure = "business"
    tool, = await provider.platform.discover_api_key_tools()
    with mcp_request_context("attempt-one"):
        result = await tool.ainvoke({})
    assert json.loads(result) == {"ok": False, "message": "busy " + provider.marker}
    assert "BUSINESS_ERROR" in caplog.text and provider.marker not in caplog.text
    assert not any(hasattr(r, "mcp_provider_request_id") for r in caplog.records)
    assert provider.calls == 1
