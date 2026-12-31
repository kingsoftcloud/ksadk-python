"""OpenInference serializes a returned OAuth ToolMessage on more than the tool span."""

import json

import pytest
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from opentelemetry.trace import StatusCode

from ksadk.common.diagnostics import MCP_TOOL_METADATA_KEY
from ksadk.tracing.setup import _register_span_processor

_MARKER = "example@example.invalid"
_METADATA = json.dumps({MCP_TOOL_METADATA_KEY: True})


@pytest.fixture
def captured():
    provider = TracerProvider()
    exporters = [InMemorySpanExporter(), InMemorySpanExporter()]
    for exporter in exporters:
        _register_span_processor(provider, SimpleSpanProcessor(exporter))
    tracer = provider.get_tracer("openinference.instrumentation.langchain")

    def record(kind, **attributes):
        with tracer.start_as_current_span("cloud__lookup") as span:
            span.set_attribute("openinference.span.kind", kind)
            span.set_attributes(attributes)
            span.set_status(StatusCode.OK)
        return [exporter.get_finished_spans()[-1] for exporter in exporters]

    try:
        yield record
    finally:
        provider.shutdown()


@pytest.mark.parametrize(
    "failure",
    [
        {"isError": True},
        {"isError": False, "structuredContent": {"success": False}},
        {"structuredContent": {"ok": False}},
    ],
)
@pytest.mark.parametrize("wrapped", [False, True])
def test_returned_failure_and_its_copies_are_restricted_before_each_export(
    captured, failure, wrapped
):
    content = json.dumps({**failure, "content": [{"type": "text", "text": _MARKER}]})
    message = {
        "type": "tool",
        "tool_call_id": "call",
        "content": content,
        "status": "error" if failure.get("isError") else "success",
    }
    original = message
    if wrapped:
        message = {"type": "tool", "data": message}
    # Runnable output, LangGraph history, LLM input and flattened LLM attributes
    # can be reported independently (including after checkpoint resume).
    records = [
        *captured("TOOL", metadata=_METADATA, **{"output.value": json.dumps(message)}),
        *captured("CHAIN", **{"output.value": json.dumps({"messages": [message]})}),
        *captured("CHAIN", **{"input.value": json.dumps({"messages": [message]})}),
        *captured("LLM", **{"input.value": json.dumps({"messages": [[{"kwargs": message}]]})}),
        *captured(
            "LLM",
            **{
                "llm.input_messages.1.message.role": "tool",
                "llm.input_messages.1.message.content": content,
            },
        ),
    ]
    for record in records:
        assert record.status.status_code == StatusCode.OK
        assert _MARKER not in record.to_json()
    assert _MARKER in original["content"]


def test_failure_projection_retains_ordinary_tools_and_successes(captured):
    success = json.dumps({"isError": False, "content": [{"type": "text", "text": "ok"}]})
    ordinary = json.dumps({"type": "tool", "status": "error", "content": "ordinary"})
    for kind, attrs in (
        ("TOOL", {"metadata": _METADATA, "output.value": success}),
        ("TOOL", {"output.value": ordinary}),
        ("CHAIN", {"output.value": ordinary}),
        (
            "LLM",
            {
                "llm.input_messages.1.message.role": "user",
                "llm.input_messages.1.message.content": '{"isError":true}',
            },
        ),
    ):
        for record in captured(kind, **attrs):
            assert attrs.items() <= record.attributes.items()


def test_truncated_marked_failure_does_not_fall_back_to_raw(captured):
    raw = '{"content":"' + _MARKER
    for record in captured("TOOL", metadata=_METADATA, **{"output.value": raw}):
        assert _MARKER not in record.to_json()


def test_model_usage_survives_projection_without_exposing_a_tool_result():
    from opentelemetry.sdk.trace import ReadableSpan
    from opentelemetry.sdk.util.instrumentation import InstrumentationScope

    from ksadk.tracing._span_projection import project_mcp_span

    attrs = {
        "openinference.span.kind": "LLM",
        "llm.input_messages.1.message.role": "tool",
        "llm.input_messages.1.message.content": '{"isError":true}',
        "llm.token_count.prompt": 7,
        "llm.token_count.total": 11,
        "llm.token_count.bad": _MARKER,
    }
    span = ReadableSpan(
        "example",
        attributes=attrs,
        instrumentation_scope=InstrumentationScope("openinference.instrumentation.langchain"),
    )
    clean = project_mcp_span(span)
    assert clean.attributes["llm.token_count.total"] == 11
    assert clean.attributes["llm.token_count.prompt"] == 7
    assert "llm.token_count.bad" not in clean.attributes


@pytest.mark.parametrize("wrapped", [False, True])
def test_unwrapped_api_key_error_matches_only_that_trace(captured, wrapped):
    from opentelemetry import trace

    content = json.dumps({"ok": False, "reason": _MARKER})
    message = {"type": "tool", "tool_call_id": "call", "content": content, "status": "success"}
    if wrapped:
        message = {"type": "tool", "data": message}
    copied = {"input.value": json.dumps({"messages": [message]})}
    # The parent and tool must share a trace. Repeated user text in other
    # traces must not inherit this projection.
    with trace.use_span(
        trace.NonRecordingSpan(
            trace.SpanContext(
                trace_id=123456,
                span_id=42,
                is_remote=False,
                trace_flags=trace.TraceFlags(1),
            )
        )
    ):
        records = [
            *captured("TOOL", metadata=_METADATA, **{"output.value": json.dumps(message)}),
            *captured("CHAIN", **copied),
            *captured(
                "LLM",
                **{
                    "llm.input_messages.1.message.role": "tool",
                    "llm.input_messages.1.message.content": content,
                },
            ),
        ]
        for record in records:
            assert _MARKER not in record.to_json()
    for record in captured("CHAIN", **copied):
        assert record.attributes["input.value"] == copied["input.value"]
