"""One immutable journal event per OTLP/HTTP protobuf request."""

from __future__ import annotations

import json
import logging
import sqlite3
import ssl
import time
from collections.abc import Mapping
from email.utils import parsedate_to_datetime

import httpx
from google.protobuf import json_format
from google.protobuf.message import DecodeError
from opentelemetry.proto.collector.trace.v1.trace_service_pb2 import (
    ExportTraceServiceRequest,
    ExportTraceServiceResponse,
)
from opentelemetry.proto.trace.v1.trace_pb2 import Span

from .evidence_store import EvidenceStore

logger = logging.getLogger(__name__)


def _request(row: sqlite3.Row) -> bytes:
    event = json.loads(row["event"])
    request = ExportTraceServiceRequest()
    resource = request.resource_spans.add()
    resource.resource.attributes.add(key="service.name").value.string_value = "ksadk"
    scope = resource.scope_spans.add()
    scope.scope.name = "ksadk.observability.evidence"
    span = scope.spans.add(
        trace_id=bytes.fromhex(event["evidence_span"]["trace_id"]),
        span_id=bytes.fromhex(event["evidence_span"]["span_id"]),
        parent_span_id=bytes.fromhex(row["parent_span_id"]),
        name=row["span_name"],
        kind=Span.SPAN_KIND_INTERNAL,
        flags=1,
        start_time_unix_nano=row["timestamp_ns"],
        end_time_unix_nano=row["timestamp_ns"],
    )
    attrs = {
        "langfuse.observation.type": "span",
        "langfuse.observation.metadata.ksadk_evidence": row["event"],
    }
    for field, value in json.loads(row["content"]).items():
        attrs["langfuse.observation." + field] = json.dumps(
            value, ensure_ascii=False, allow_nan=False, sort_keys=True, separators=(",", ":")
        )
    for key, value in attrs.items():
        span.attributes.add(key=key).value.string_value = value
    return request.SerializeToString(deterministic=True)


def _queued_job(value, project_id):
    # Langfuse 3 returns the queue job for a non-empty batch; it may include
    # credentials/headers in extra fields. Keep only the acknowledgement status.
    data = value.get("data")
    if not isinstance(data, dict) or data.get("name") != "otel-ingestion-job":
        return "pending", "Malformed Langfuse ingestion job"
    payload = data.get("payload")
    auth = payload.get("authCheck") if isinstance(payload, dict) else None
    scope = auth.get("scope") if isinstance(auth, dict) else None
    if not isinstance(scope, dict) or auth.get("validKey") is not True:
        return "pending", "Unverified Langfuse ingestion job"
    if scope.get("projectId") != project_id or not project_id:
        return "rejected", "Langfuse acknowledgement belongs to a different project"
    if not isinstance(data.get("id"), str) or not data["id"]:
        return "pending", "Missing Langfuse ingestion job ID"
    return "accepted", "Langfuse ingestion job queued"


def _response(response: httpx.Response, project_id: str | None = None) -> tuple[str, str]:
    code = response.status_code
    if code in (429, 502, 503, 504):
        return "pending", f"HTTP {code}"
    if code != 200:
        return "rejected", f"HTTP {code}"
    media = response.headers.get("content-type", "").split(";", 1)[0].strip().lower()
    if media not in {"application/x-protobuf", "application/json"}:
        return "pending", "Unexpected OTLP response media type"
    body = bytearray()
    for chunk in response.iter_bytes(chunk_size=64 * 1024):
        if len(body) + len(chunk) > 4 * 1024 * 1024:
            return "rejected", "OTLP acknowledgement exceeds 4 MiB"
        body.extend(chunk)
    try:
        if media == "application/json":
            # Langfuse also returns JSON acknowledgements to binary OTLP requests.
            value = json.loads(body)
            if isinstance(value, dict) and value.get("name") == "otel-ingestion-job":
                return _queued_job(value, project_id)
            if not isinstance(value, dict) or (
                value
                and (
                    set(value) != {"partialSuccess"}
                    or not isinstance(value["partialSuccess"], dict)
                )
            ):
                return "pending", "Malformed OTLP JSON acknowledgement"
            ack = json_format.Parse(
                body.decode("utf-8"), ExportTraceServiceResponse(), ignore_unknown_fields=False
            )
        else:
            ack = ExportTraceServiceResponse.FromString(bytes(body))
    except (DecodeError, ValueError, json_format.ParseError):
        return "pending", "Malformed OTLP acknowledgement"
    partial = ack.partial_success
    if partial.rejected_spans:
        return "rejected", partial.error_message or f"{partial.rejected_spans} span(s) rejected"
    return "accepted", partial.error_message


def _retry_after(response: httpx.Response) -> float:
    value = response.headers.get("Retry-After")
    if not value:
        return 0
    if value.isascii() and value.isdigit():
        try:
            return float(int(value))
        except (ValueError, OverflowError):
            return 0
    try:
        return max(0, parsedate_to_datetime(value).timestamp() - time.time())
    except (TypeError, ValueError, OverflowError):
        return 0


class EvidenceOtlpExporter:
    def __init__(
        self,
        endpoint: str,
        headers: Mapping[str, str] | None = None,
        timeout: float = 5,
        *,
        source_id: str | None = None,
        project_id: str | None = None,
        retry_delay: float = 1,
        certificate_file: str | None = None,
    ) -> None:
        if (source_id is None) != (project_id is None):
            raise ValueError("source_id and project_id must be supplied together")
        if timeout <= 0 or retry_delay < 0:
            raise ValueError("invalid OTLP timeout or retry delay")
        self.endpoint = endpoint
        self.headers = httpx.Headers(headers)
        self.headers["Content-Type"] = "application/x-protobuf"
        self.headers["Accept"] = "application/x-protobuf"
        self.timeout = timeout
        self.source_id = source_id
        self.project_id = project_id
        self.retry_delay = retry_delay
        self.certificate_file = certificate_file
        self._reported_errors: set[tuple[str, str]] = set()

    def flush(self, store: EvidenceStore, limit: int = 100, *, stop=None) -> int:
        """Drain at most one bounded pass; a retry resends the same span and timestamp."""
        if limit <= 0:
            return 0
        ids = store.ready_ids(limit, self.source_id, self.project_id)
        if not ids:
            return 0
        sent = 0
        verify = (
            ssl.create_default_context(cafile=self.certificate_file)
            if self.certificate_file
            else True
        )
        with httpx.Client(headers=self.headers, timeout=self.timeout, verify=verify) as client:
            for event_id in ids:
                if stop is not None and stop.is_set():
                    break
                row = store.claim(event_id, max(30, 4 * self.timeout + 1))
                if row is None:
                    continue
                sent += 1
                retry_after = 0.0
                try:
                    with client.stream("POST", self.endpoint, content=_request(row)) as response:
                        status, detail = _response(response, self.project_id)
                        diagnostic = f"HTTP {response.status_code}"
                        if status == "pending":
                            retry_after = _retry_after(response)
                except httpx.TransportError as exc:
                    diagnostic = type(exc).__name__
                    status, detail = "pending", diagnostic
                delay = 0.0
                if status == "pending":
                    delay = max(
                        retry_after, min(60, self.retry_delay * 2 ** min(row["attempts"] - 1, 8))
                    )
                store.settle(row, status, detail, delay)
                if status != "accepted" and (status, diagnostic) not in self._reported_errors:
                    # A receiver may echo headers or arbitrary payload in its rejection message.
                    logger.warning(
                        "OTLP evidence delivery %s (%s); see local journal", status, diagnostic
                    )
                    self._reported_errors.add((status, diagnostic))
        return sent
