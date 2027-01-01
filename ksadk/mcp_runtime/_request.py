"""Per-call correlation for MCP clients. Never mutate a shared HTTP client's headers."""

from __future__ import annotations

import hmac
import logging
import os
import re
import time
import uuid
from contextlib import ExitStack, contextmanager
from contextvars import ContextVar
from dataclasses import dataclass

from ksadk.common.diagnostics import MCP_FAILURE_NOTE, mcp_public_request_id

from ._diagnostics import MASK, protect_inputs, render_event, safe_log, safe_message
from ._errors import _MCPCallError, failure_details

logger = logging.getLogger(__name__)
REQUEST_HEADER = "X-Ksc-Request-Id"
_IDENTIFIER = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.:-]{0,127}")
_current = ContextVar[str | None]("ksadk_mcp_request_id", default=None)

# Short-lived, process-local correlation only. Cross-worker searches use request_id.
_LOG_KEY = os.urandom(32)


def _key_label(request_key):
    if not isinstance(request_key, str) or not request_key:
        return "-"
    # A plain digest would allow guessing low-entropy identifiers such as phone numbers.
    value = request_key.encode("utf-8", "surrogatepass")
    return "hmac:" + hmac.digest(_LOG_KEY, value, "sha256").hex()[:32]


def current_mcp_request_id() -> str | None:
    """Return the active MCP correlation ID, if any."""
    return _current.get()


def diagnostic_request_id(value: str | None) -> str:
    """Project IDs for log and trace sinks only. Keep the wire and receipt keys intact."""
    return mcp_public_request_id(value) or MASK


@contextmanager
def mcp_request_context(request_id: str | None = None):
    """Bind an explicit ID or allocate one for a group of related MCP calls."""
    if request_id is None:
        request_id = _current.get() or uuid.uuid4().hex
    if not isinstance(request_id, str) or not _IDENTIFIER.fullmatch(request_id):
        raise ValueError("Invalid MCP request_id")
    token = _current.set(request_id)
    try:
        yield request_id
    finally:
        _current.reset(token)


def _stable_request_id(request_key):
    if not isinstance(request_key, str) or not request_key:
        return None
    from ksadk.events.run_authority import current_run_event_authority

    from .oauth.security import digest

    run_id = getattr(current_run_event_authority(), "run_id", None)
    if isinstance(run_id, str) and run_id:
        return "mcp-" + digest(["ksadk.mcp.request/v1", run_id, request_key])[:32]
    return None


def configured_request_id(headers):
    """Respect static custom headers unless a caller bound a per-request ID."""
    if request_id := _current.get():
        return request_id
    for key, value in (headers or {}).items():
        if key.lower() == REQUEST_HEADER.lower() and _IDENTIFIER.fullmatch(value):
            return value
    return None


def log_provider_request_id(provider, response):
    """Keep the mapping if a gateway assigns its own ID on the return path."""
    request_id = _current.get()
    headers = getattr(response, "headers", None)
    upstream = headers.get(REQUEST_HEADER) if headers else None
    if (
        request_id
        and isinstance(upstream, str)
        and upstream != request_id
        and _IDENTIFIER.fullmatch(upstream)
        and safe_message(upstream) == upstream
    ):
        request_id = diagnostic_request_id(request_id)
        safe_log(
            logger,
            logging.INFO,
            "MCP provider=%s request_id=%s provider_request_id=%s",
            provider,
            request_id,
            upstream,
            extra={"mcp_request_id": request_id, "mcp_provider_request_id": upstream},
        )


def _label(value):
    # Neither server URLs nor arbitrary caller input belong in log labels.
    return value if isinstance(value, str) and _IDENTIFIER.fullmatch(value) else "-"


@dataclass
class CallLog:
    request_id: str
    tool_error: str | None = None
    http_status: int | None = None
    reason: str | None = None
    rpc_code: int | None = None
    replayed: bool = False
    original_request_id: str | None = None
    replay_message: str | None = None
    diagnostic: dict | None = None
    attempt: int = 0
    output: str | None = None

    def report_rejection(self, server, tool, code, exchange):
        # The next attempt owns the final span. Keep the earlier refusal in logs.
        fields = dict(
            mcp_server=_label(server),
            mcp_tool=_label(tool),
            mcp_request_id=diagnostic_request_id(self.request_id),
            mcp_attempt=self.attempt,
            mcp_error_code=code,
            mcp_http_status=exchange.status,
            mcp_phase="call_tool",
            mcp_reason="HTTP_STATUS",
            mcp_rpc_code=exchange.evidence.get("rpc_code"),
        )
        _, output = render_event(fields, exchange.evidence["diagnostic"])
        safe_log(logger, logging.WARNING, "%s", output, extra=fields)

    def report(self, fields):
        if self.replayed or not self.diagnostic:
            return
        event, self.output = render_event(fields, self.diagnostic)
        self.diagnostic = event
        for key in (
            "source",
            "capture",
            "redacted",
            "truncated",
            "is_error",
            "tool_error_code",
            "tool_error_source",
            "client_rpc_code",
        ):
            if key in event:
                fields["mcp_" + key] = event[key]
        safe_log(logger, logging.WARNING, "%s", self.output, extra=fields)


_claim_log = ContextVar[CallLog | None]("ksadk_mcp_claim_log", default=None)


@contextmanager
def capture_receipt(call: CallLog):
    """Keep receipt metadata out of the extension API and the raw tool result."""
    token = _claim_log.set(call)
    try:
        yield
    finally:
        _claim_log.reset(token)


def note_receipt(request_id, message):
    call = _claim_log.get()
    if call is not None:
        if isinstance(request_id, str) and _IDENTIFIER.fullmatch(request_id):
            call.original_request_id = request_id
        call.replay_message = message


def _span_value(value):
    if type(value) is int and not -(2**63) <= value < 2**63:
        return str(value)
    return value


@contextmanager
def _span(fields, call):
    """Publish only the same bounded, sanitized projection used by SDK logs."""
    stack = ExitStack()
    span = None
    try:
        from ksadk.tracing.setup import get_tracer

        tracer = get_tracer("ksadk.mcp")
        if tracer:
            catalog = fields["mcp_tool"] == "tools.list"
            span = stack.enter_context(
                tracer.start_as_current_span(
                    "mcp.tools.list" if catalog else "mcp.tool.call",
                    attributes={
                        "openinference.span.kind": "CHAIN" if catalog else "TOOL",
                        "langfuse.observation.type": "span" if catalog else "tool",
                        "mcp.request_id": fields["mcp_request_id"],
                    },
                    record_exception=False,
                    set_status_on_exception=False,
                )
            )
    except Exception:
        safe_log(logger, logging.DEBUG, "MCP tracing unavailable")
    try:
        yield
    finally:
        try:
            if span is not None and span.is_recording():
                from opentelemetry.trace import StatusCode

                span.set_attributes(
                    {
                        k.replace("mcp_", "mcp.", 1): _span_value(v)
                        for k, v in fields.items()
                        if k != "mcp_request_key" and v is not None
                    }
                )
                for key in (
                    "request_id",
                    "source",
                    "error_code",
                    "http_status",
                    "rpc_code",
                    "tool_error_code",
                    "outcome_unknown",
                ):
                    value = fields.get("mcp_" + key)
                    if value is not None:
                        span.set_attribute(
                            "langfuse.observation.metadata.mcp_" + key,
                            str(value).lower() if isinstance(value, bool) else str(value),
                        )
                if fields.get("mcp_status") == "failed":
                    span.set_status(StatusCode.ERROR)
                    span.set_attribute("langfuse.observation.level", "ERROR")
                    if call.output:
                        span.set_attribute(
                            "langfuse.observation.status_message", call.diagnostic["message"]
                        )
                        span.set_attribute("langfuse.observation.output", call.output)
        except Exception:
            safe_log(logger, logging.DEBUG, "MCP trace attributes unavailable")
        finally:
            try:
                stack.close()
            except Exception:
                safe_log(logger, logging.DEBUG, "MCP trace completion unavailable")


def _annotate_failure(error, call, fields):
    """Expose a safe projection without changing the exception type or args."""
    try:
        diagnostic = call.diagnostic or {}
        message = diagnostic.get("message") or fields.get("mcp_reason") or "MCP_TOOL_FAILED"
        info = {"request_id": fields["mcp_request_id"], "message": message}
        for key in ("http_status", "rpc_code", "reason"):
            if (value := fields.get("mcp_" + key)) is not None:
                info[key] = value
        error.mcp_diagnostic = info
        if getattr(error, "request_id", None) is None:
            error.request_id = call.request_id
        error.add_note(f"{MCP_FAILURE_NOTE} RequestId: {fields['mcp_request_id']} | MCP: {message}")
    except Exception:
        # Custom third-party exceptions may reject additional attributes.
        pass


@contextmanager
def logged_call(server, tool, *, request_id=None, request_key=None, arguments=None, headers=None):
    """Log the whole operation, including lookup and catalog discovery."""
    try:
        from langgraph.errors import GraphBubbleUp
    except ImportError:  # API key tools can run with LangChain alone.
        GraphBubbleUp = ()

    if request_id is None and _current.get() is None:
        request_id = _stable_request_id(request_key)
    with mcp_request_context(request_id) as rid, ExitStack() as stack:
        stack.enter_context(protect_inputs(arguments, headers))
        call = CallLog(rid)
        display_id = diagnostic_request_id(rid)
        start = time.monotonic()
        fields = {
            "mcp_request_id": display_id,
            "mcp_server": _label(server),
            "mcp_tool": _label(tool),
            "mcp_request_key": _key_label(request_key),
        }
        labels = (
            f"request_id={display_id} server={fields['mcp_server']} tool={fields['mcp_tool']} "
            f"request_key={fields['mcp_request_key']}"
        )
        stack.enter_context(_span(fields, call))
        safe_log(logger, logging.INFO, "MCP started %s", labels, extra=fields)
        status = "completed"
        original_error = None
        message = ""
        try:
            yield call
            if call.tool_error is not None:
                status, message = "failed", call.tool_error
                fields.update(
                    mcp_error_code="MCP_TOOL_FAILED",
                    mcp_phase="call_tool",
                    mcp_reason=call.reason or "TOOL_ERROR",
                    mcp_rpc_code=call.rpc_code,
                )
        except GraphBubbleUp:
            status = "interrupted"
            raise
        except Exception as exc:
            status = "failed"
            if isinstance(exc, _MCPCallError):
                exc.request_id = exc.request_id or rid
                call.replayed = call.replayed or exc.replayed
                if exc.request_id != rid:
                    # A replay may have a new ID but belongs to an earlier dispatch.
                    fields["mcp_original_request_id"] = diagnostic_request_id(exc.request_id)
                    labels += f" original_request_id={fields['mcp_original_request_id']}"
                call.diagnostic = exc.diagnostic or call.diagnostic
                message = safe_message(str(exc)) if not call.diagnostic else _label(exc.code)
                fields.update(
                    mcp_error_code=_label(str(exc.code).split(":", 1)[0]),
                    mcp_phase=exc.phase,
                    mcp_rpc_code=exc.rpc_code,
                    mcp_reason=exc.reason,
                    mcp_http_status=exc.http_status,
                    mcp_outcome_unknown=exc.outcome_unknown,
                )
                if exc.outcome_unknown:
                    fields["mcp_retryable"] = False
            else:
                # Local exceptions may contain authorization headers, URLs, or inputs.
                original_error = exc
                # A matched HTTP response outranks any synthetic client RPC code.
                if call.reason is None:
                    detail = failure_details(exc, call.http_status)
                    call.diagnostic = call.diagnostic or detail.get("diagnostic")
                    call.rpc_code = detail.get("rpc_code")
                    call.reason = detail["reason"]
                    call.http_status = detail.get("http_status")
                message = type(exc).__name__
                fields.update(
                    mcp_rpc_code=call.rpc_code,
                    mcp_reason=call.reason,
                    mcp_http_status=call.http_status,
                )
                if call.attempt:
                    fields.update(mcp_error_code="MCP_TOOL_FAILED", mcp_phase="call_tool")
            raise
        except BaseException:
            status = "cancelled"
            raise
        finally:
            elapsed = round((time.monotonic() - start) * 1000, 1)
            fields.update(mcp_status=status, mcp_duration_ms=elapsed, mcp_replayed=call.replayed)
            if fields.get("mcp_http_status") is None:
                fields["mcp_http_status"] = call.http_status
            if call.original_request_id and call.original_request_id != rid:
                if "mcp_original_request_id" not in fields:
                    fields["mcp_original_request_id"] = diagnostic_request_id(
                        call.original_request_id
                    )
                    labels += f" original_request_id={fields['mcp_original_request_id']}"
            if call.attempt:
                fields["mcp_attempt"] = call.attempt
            if (
                status == "failed"
                and not call.diagnostic
                and fields.get("mcp_reason")
                in {
                    "TIMEOUT",
                    "TRANSPORT_ERROR",
                    "HTTP_STATUS",
                    "INVALID_JSON",
                    "INVALID_METADATA",
                    "RESOURCE_MISMATCH",
                    "RECEIPT_UNCONFIRMED",
                    "RELEASE_UNCONFIRMED",
                    "SERIALIZATION_FAILED",
                }
            ):
                # A local or OAuth failure can lack a safe response. Never turn
                # an exception repr, OAuth body or Broker response into detail.
                phase = _label(fields.get("mcp_phase"))
                summary = f"{phase}: {fields['mcp_reason']}"
                if fields.get("mcp_http_status") is not None:
                    summary += f" (HTTP {fields['mcp_http_status']})"
                source = "transport"
                if phase in {
                    "discovery_metadata",
                    "discovery_resource",
                    "refresh",
                    "token_exchange",
                    "revoke",
                    "register_client",
                }:
                    source = "oauth"
                elif phase in {"save_receipt", "serialize_reply", "release_declined_dispatch"}:
                    source = "sdk"
                call.diagnostic = dict(
                    source=source,
                    message=summary,
                    capture="unavailable",
                    redacted=False,
                    truncated=False,
                )
            if status == "failed" and call.diagnostic:
                call.report(fields)
                message = fields.get("mcp_error_code") or "MCP_TOOL_FAILED"
            if original_error is not None:
                _annotate_failure(original_error, call, fields)
            for key in ("phase", "reason", "http_status", "rpc_code", "outcome_unknown"):
                if fields.get("mcp_" + key) is not None:
                    labels += f" {key}={fields['mcp_' + key]}"
            safe_log(
                logger,
                logging.ERROR if status == "failed" else logging.INFO,
                "MCP %s %s duration_ms=%.1f%s",
                status,
                labels,
                elapsed,
                f" error={message}" if message else "",
                extra=fields,
            )
