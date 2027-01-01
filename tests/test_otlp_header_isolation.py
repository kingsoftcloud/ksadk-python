"""Check the prepared HTTP request, including OTel's own environment merge."""

import pytest
import requests
from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor, SpanExportResult
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

from ksadk.tracing._otlp_session import OtlpSession


@pytest.mark.parametrize(
    "variable", ["OTEL_EXPORTER_OTLP_HEADERS", "OTEL_EXPORTER_OTLP_TRACES_HEADERS"]
)
@pytest.mark.parametrize("routed", [True, False])
def test_only_this_destinations_headers_reach_send(monkeypatch, variable, routed):
    endpoint = "https://collector.example/v1/traces"
    headers = {"X-Target": "approved"}
    for name in ("OTEL_EXPORTER_OTLP_HEADERS", "OTEL_EXPORTER_OTLP_TRACES_HEADERS"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv(variable, "X-Ambient=unrelated,Authorization=other")
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_TRACES_COMPRESSION", "gzip")
    sent = []

    def capture(self, request, **kwargs):
        sent.append(request)
        response = requests.Response()
        response.status_code = 200
        response._content = b""
        return response

    monkeypatch.setattr(requests.Session, "send", capture)
    session = OtlpSession(endpoint, headers, routed=routed)
    session.cookies.set("session", "private")
    exporter = OTLPSpanExporter(endpoint=endpoint, headers=headers, session=session)
    provider = TracerProvider()
    memory = InMemorySpanExporter()
    provider.add_span_processor(SimpleSpanProcessor(memory))
    try:
        with provider.get_tracer("example").start_as_current_span("test"):
            pass
        assert exporter.export(memory.get_finished_spans()) == SpanExportResult.SUCCESS
        (request,) = sent
        assert request.headers["X-Target"] == "approved"
        assert request.headers["Content-Encoding"] == "gzip"
        assert int(request.headers["Content-Length"]) == len(request.body)
        for name in ("X-Ambient", "Authorization", "Cookie"):
            assert name not in request.headers
        with pytest.raises(requests.RequestException):
            session.post("https://different.example/v1/traces", data=b"example")
        assert len(sent) == 1
    finally:
        exporter.shutdown()
        provider.shutdown()
