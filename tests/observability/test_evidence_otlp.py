import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread

from opentelemetry.proto.collector.trace.v1.trace_service_pb2 import (
    ExportTracePartialSuccess,
    ExportTraceServiceRequest,
    ExportTraceServiceResponse,
)

from ksadk.observability.evidence_otlp import EvidenceOtlpExporter
from ksadk.observability.evidence_store import EvidenceStore
from tests.observability.test_evidence_store import ATTEMPT, ROOT, started
from tests.test_tunnel_tls import certificates as tls_certificates  # noqa: F401


def test_wire_ack_lost_and_partial_success(tmp_path):
    calls = []
    responses = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            calls.append(self.rfile.read(int(self.headers["Content-Length"])))
            assert self.path == "/v1/traces"
            assert self.headers["Content-Type"] == "application/x-protobuf"
            response = responses.pop(0)
            if response is None:
                self.close_connection = True
                return
            status, rejected, message = response
            self.send_response(status)
            self.send_header("Content-Type", "application/x-protobuf")
            self.end_headers()
            self.wfile.write(
                ExportTraceServiceResponse(
                    partial_success=ExportTracePartialSuccess(
                        rejected_spans=rejected, error_message=message
                    )
                ).SerializeToString()
            )

        def log_message(self, *args):
            pass

    store = EvidenceStore(tmp_path / "db")
    stream = started(store)
    received = store.append(
        stream,
        "a2a.result.received",
        {
            "output_id": "output",
            "child_run_id": None,
        },
        fact_key="recv",
        delegation_ref=ATTEMPT,
        output_value=None,
    )
    finish = store.append(
        stream,
        "run.finished",
        {"status": "completed"},
        fact_key="finished",
        output_value={"answer": 42},
    )
    closed = store.close_run(
        stream,
        dict.fromkeys(
            ["delegation", "child_link", "result_received", "result_consumed", "business_spans"],
            "partial",
        ),
    )
    responses.extend([(200, 0, ""), None, (200, 1, "discarded"), (400, 0, ""), (200, 0, "warn")])
    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            client = EvidenceOtlpExporter(
                f"http://127.0.0.1:{server.server_port}/v1/traces", retry_delay=0
            )
            assert client.flush(store) == 4
            assert store.delivery(received) == "pending"
            assert store.delivery(finish) == "rejected"
            assert store.delivery(closed) == "rejected"
            assert client.flush(EvidenceStore(tmp_path / "db")) == 1
            assert client.flush(store) == 0
        finally:
            server.shutdown()
            thread.join()
    assert store.delivery(received) == "accepted"
    assert calls[1] == calls[4]
    spans = []
    for body in calls:
        request = ExportTraceServiceRequest.FromString(body)
        assert len(request.resource_spans[0].scope_spans[0].spans) == 1
        spans.append(request.resource_spans[0].scope_spans[0].spans[0])
    span = spans[1]
    attrs = {attr.key: attr.value.string_value for attr in span.attributes}
    event = json.loads(attrs["langfuse.observation.metadata.ksadk_evidence"])
    assert [item.name for item in spans] == [
        "run.started",
        "a2a.result.received",
        "run.finished",
        "run.evidence.closed",
        "a2a.result.received",
    ]
    assert span.name == event["event_type"]
    assert span.parent_span_id.hex() == ROOT["span_id"]
    assert span.trace_id.hex() == ROOT["trace_id"]
    assert span.span_id.hex() == event["evidence_span"]["span_id"]
    assert span.start_time_unix_nano == span.end_time_unix_nano > 0
    assert attrs["langfuse.observation.output"] == "null"
    assert "langfuse.observation.input" not in attrs


def test_upgrade_preserves_legacy_outbox_span_name(tmp_path):
    # Simulate the pre-migration table with a queued run.started. Its OTLP name
    # must stay stable even when a new event is appended to the same stream.
    import sqlite3

    from ksadk.observability.evidence_otlp import _request

    path = tmp_path / "journal.sqlite"
    original = EvidenceStore(path)
    stream = started(original)
    with sqlite3.connect(path) as db:
        if "span_name" in {row[1] for row in db.execute("PRAGMA table_info(ev_fact)")}:
            db.execute("ALTER TABLE ev_fact DROP COLUMN span_name")

    upgraded = EvidenceStore(path)
    upgraded.append(
        stream, "run.finished", {"status": "completed", "output_ref": None}, fact_key="finish"
    )
    names = []
    for event_id in upgraded.ready_ids(10, None, None):
        row = upgraded.claim(event_id, 30)
        request = ExportTraceServiceRequest.FromString(_request(row))
        names.append(request.resource_spans[0].scope_spans[0].spans[0].name)
    assert names == ["ksadk.evidence", "run.finished"]


def test_http_error_and_ack_classification():
    import httpx

    from ksadk.observability.evidence_otlp import _response, _retry_after

    for code in [429, 502, 503, 504]:
        reply = httpx.Response(code, headers={"Retry-After": "123"})
        assert _response(reply)[0] == "pending"
        assert _retry_after(reply) == 123.0
    for code in [400, 401, 403, 413, 500]:
        assert _response(httpx.Response(code))[0] == "rejected"
    assert _response(httpx.Response(200, text="queued"))[0] == "pending"
    assert (
        _response(
            httpx.Response(200, content=b"bad", headers={"Content-Type": "application/x-protobuf"})
        )[0]
        == "pending"
    )


def test_langfuse_json_ack_for_protobuf_export():
    import httpx

    from ksadk.observability.evidence_otlp import _response

    def ack(raw):
        return _response(
            httpx.Response(
                200,
                content=raw,
                headers={
                    "content-type": "application/json; charset=utf-8",
                },
            )
        )

    assert ack(b"{}") == ("accepted", "")
    assert ack(b'{"partialSuccess":{"rejectedSpans":"1","errorMessage":"invalid span"}}') == (
        "rejected",
        "invalid span",
    )
    assert ack(b'{"partialSuccess":{"errorMessage":"warning"}}') == ("accepted", "warning")
    for raw in [
        b"null",
        b"[]",
        b"oops",
        b'{"ok":true}',
        b'{"partialSuccess":null}',
        b'{"partialSuccess":{"bogus":true}}',
        b'{"partialSuccess":{"rejectedSpans":"oops"}}',
    ]:
        assert ack(raw)[0] == "pending"


def test_nonempty_langfuse_queue_ack_is_bound_to_expected_project():
    import httpx

    from ksadk.observability.evidence_otlp import _response

    job = {
        "name": "otel-ingestion-job",
        "data": {
            "name": "otel-ingestion-job",
            "id": "job123",
            "payload": {"authCheck": {"validKey": True, "scope": {"projectId": "target"}}},
        },
    }
    reply = httpx.Response(200, json=job)
    assert _response(reply, "target")[0] == "accepted"
    assert _response(reply, "other")[0] == "rejected"
    job["data"].pop("payload")
    assert _response(httpx.Response(200, json=job), "target")[0] == "pending"


def test_exporter_requires_the_configured_private_ca(tmp_path, tls_certificates):  # noqa: F811
    import ssl

    ca_file, leaf = tls_certificates
    cert, key = leaf()
    context = ssl.create_default_context(ssl.Purpose.CLIENT_AUTH)
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    context.load_cert_chain(cert, key)
    requests = []

    class Receiver(BaseHTTPRequestHandler):
        def do_POST(self):
            requests.append(self.rfile.read(int(self.headers["Content-Length"])))
            self.send_response(200)
            self.send_header("Content-Type", "application/x-protobuf")
            self.end_headers()

        def log_message(self, *args):
            pass

    store = EvidenceStore(tmp_path / "journal")
    started(store)
    with ThreadingHTTPServer(("127.0.0.1", 0), Receiver) as server:
        server.socket = context.wrap_socket(server.socket, server_side=True)
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            endpoint = f"https://127.0.0.1:{server.server_port}/v1/traces"
            assert EvidenceOtlpExporter(endpoint, retry_delay=0).flush(store) == 1
            assert not requests
            trusted = EvidenceOtlpExporter(endpoint, certificate_file=str(ca_file))
            assert trusted.flush(store) == 1
            assert len(requests) == 1
            assert trusted.flush(store) == 0
        finally:
            server.shutdown()
            thread.join()
