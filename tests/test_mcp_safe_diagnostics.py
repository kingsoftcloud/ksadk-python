"""Runtime diagnostics must not alter, replay or expose the actual downstream data."""

import json
import logging

import pytest
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

from ksadk._mcp_compat import httpx_module
from ksadk.mcp_runtime._diagnostics import (
    MAX_EVENT,
    MAX_MESSAGE,
    Redactor,
    protect_inputs,
    receipt_summary,
    tool_diagnostic,
)
from ksadk.mcp_runtime._request import logged_call
from ksadk.mcp_runtime._response import capture_error
from ksadk.tracing import setup

http = httpx_module()


def test_same_safe_diagnostic_in_log_and_observation(monkeypatch, caplog):
    exporter = InMemorySpanExporter()
    provider = TracerProvider()
    setup._register_span_processor(provider, SimpleSpanProcessor(exporter))
    monkeypatch.setattr(setup, "get_tracer", provider.get_tracer)
    result = {
        "isError": True,
        "content": [
            {"text": "first line\nsecond line echo-from-input"},
            {"text": '{"nested":[{"phone":"13800000000","value":"case@example.invalid"}]}'},
        ],
        "structuredContent": {
            "error": {"code": "CustomLimit", "message": "今日额度用尽", "limit": 10}
        },
        "_meta": {"private": "sensitive-metadata"},
    }
    original = json.dumps(result)
    try:
        with caplog.at_level(logging.INFO, logger="ksadk.mcp_runtime"):
            with logged_call("fixture", "Read", arguments={"password": "echo-from-input"}) as call:
                call.diagnostic = tool_diagnostic(result)
                call.tool_error = call.diagnostic["message"]
        (span,) = exporter.get_finished_spans()
        (line,) = [
            r.getMessage() for r in caplog.records if "mcp.downstream_error" in r.getMessage()
        ]
        assert line == span.attributes["langfuse.observation.output"]
        event = json.loads(line)
        assert (
            event["message"]
            == span.attributes["langfuse.observation.status_message"]
            == "今日额度用尽"
        )
        assert event["redacted"] and event["tool_error_code"] == "CustomLimit"
        assert event["detail"]["structuredContent"]["error"]["limit"] == 10
        assert len(event["detail"]["content"]) == 2
        assert "\n" not in line and len(line.encode()) <= MAX_EVENT
        for value in (
            "echo-from-input",
            "13800000000",
            "case@example.invalid",
            "sensitive-metadata",
        ):
            assert value not in caplog.text + span.to_json()
        assert json.dumps(result) == original
    finally:
        provider.shutdown()


def test_legacy_error_summary_and_fail_closed_redaction(monkeypatch):
    raw = '{"rpc_code":42001,"rpc_message":"失败 old@example.invalid 13800000000"}'
    safe = receipt_summary(raw)
    assert safe["rpc_code"] == 42001 and "失败" in safe["rpc_message"]
    assert "old@example.invalid" not in str(safe) and "13800000000" not in str(safe)
    assert receipt_summary("{invalid") == {}
    result = {"content": [{"text": "中" * 4096}] * 32}
    event = tool_diagnostic(result)
    assert len(event["message"].encode()) <= MAX_MESSAGE and event["truncated"]

    def broken(*args):
        raise ValueError("sensitive")

    monkeypatch.setattr(Redactor, "clean", broken)
    assert receipt_summary(raw)["rpc_message"] == "[REDACTED]"
    with protect_inputs():
        assert tool_diagnostic(result)["message"] == "[REDACTED]"


@pytest.mark.parametrize(
    "status, media, body",
    [
        (503, "text/plain", "服务繁忙"),
        (429, "application/problem+json", '{"detail":"今日额度用尽"}'),
        (
            400,
            "application/json",
            '{"jsonrpc":"2.0","id":7,"error":{"code":42001,"message":"超限"}}',
        ),
    ],
)
async def test_non_success_http_body_is_readable_by_the_original_consumer(status, media, body):
    class Stream(http.AsyncByteStream):
        async def __aiter__(self):
            yield body.encode()[:2]
            yield body.encode()[2:]

    response = http.Response(status, headers={"Content-Type": media}, stream=Stream())
    evidence = await capture_error(response, 7)
    assert await response.aread() == body.encode()
    assert evidence["diagnostic"]["message"] in body
    if status == 400:
        assert evidence["rpc_code"] == 42001
    else:
        assert "rpc_code" not in evidence


@pytest.mark.parametrize("media", ["text/event-stream", "application/octet-stream"])
async def test_diagnostics_never_drain_streams(media):
    class Stream(http.AsyncByteStream):
        async def __aiter__(self):
            pytest.fail("unexpected read")
            yield b""

    response = http.Response(503, headers={"Content-Type": media}, stream=Stream())
    assert (await capture_error(response, 1))["diagnostic"]["capture"] == "unavailable"
    await response.aclose()


async def test_wrong_frame_id_and_oversized_preview():
    response = http.Response(
        400, json={"jsonrpc": "2.0", "id": 2, "error": {"code": 42001, "message": "other-call"}}
    )
    assert "other-call" not in str(await capture_error(response, 1))
    response = http.Response(503, text="private" * 10000)
    evidence = await capture_error(response, 7)
    assert evidence["diagnostic"]["capture"] == "partial"
    assert "private" not in str(evidence)


def test_metadata_message_alone_is_safe_and_never_exposes_other_fields():
    event = tool_diagnostic(
        {
            "isError": True,
            "_meta": {
                "error": {"message": "限额已用尽 case@example.invalid", "extra": "private"},
                "other": "private",
            },
        }
    )
    assert "限额已用尽" in event["message"]
    assert event["redacted"] and "example.invalid" not in str(event) and "private" not in str(event)


@pytest.mark.parametrize("value", [None, 0, "false", True, [], {"ok": False}])
def test_no_guesses_about_business_failure(value):
    from ksadk.mcp_runtime._diagnostics import business_failure

    assert not business_failure({"ok": value, "success": value})
