"""Clone spans for SDK exporters with a restricted projection for MCP transport."""

import json
from collections import OrderedDict
from threading import Lock
from time import monotonic
from typing import Any

from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import ReadableSpan
from opentelemetry.trace import Status, StatusCode

from ksadk.common.diagnostics import MCP_FAILURE_NOTE, MCP_TOOL_METADATA_KEY

# Only protocol methods are stable labels. The SDK can append tool names,
# resource URIs and other caller-controlled text to the transport span name.
_MCP_METHODS = frozenset({
    "initialize", "ping", "tools/list", "tools/call", "prompts/list", "prompts/get",
    "resources/list", "resources/read", "resources/templates/list", "resources/subscribe",
    "resources/unsubscribe", "logging/setLevel", "completion/complete", "roots/list",
    "sampling/createMessage", "elicitation/create", "tasks/list", "tasks/get",
    "tasks/result", "tasks/cancel",
})


def _mcp_transport_name(name: str) -> str:
    prefix = "MCP send "
    if name.startswith(prefix):
        method = name[len(prefix):].partition(" ")[0]
        if method in _MCP_METHODS:
            return prefix + method
    return "mcp.transport"


_MAX_PROJECTION_CHARS = 256 * 1024

# API key tools flatten their results; provider extensions and callback
# decisions can also disappear before LangChain sees the result. Correlate
# copies within the tool's trace. Never retain bodies.
_flat_failures: OrderedDict[int, tuple[int, ...]] = OrderedDict()
_pending: OrderedDict[int, tuple[float, int]] = OrderedDict()
_flat_lock = Lock()


def remember_tool_failure(content: str) -> None:
    # OpenInference can start a different trace than the SDK. Allow a short,
    # one-shot handoff only to a marked tool publishing the identical result.
    key = hash(content)
    now = monotonic()
    with _flat_lock:
        deadline, count = _pending.get(key, (0, 0))
        _pending[key] = (now + 10, count + 1 if deadline > now else 1)
        _pending.move_to_end(key)
        if len(_pending) > 128:
            _pending.popitem(last=False)


def _bind_failure(trace_id, content, *, explicit=False):
    if not trace_id or not isinstance(content, str):
        return False
    fingerprint = hash(content)
    with _flat_lock:
        if not explicit:
            deadline, count = _pending.pop(fingerprint, (0, 0))
            if deadline <= monotonic():
                return False
            if count > 1:
                _pending[fingerprint] = (deadline, count - 1)
        previous = _flat_failures.get(trace_id, ())
        if fingerprint not in previous:
            previous = (fingerprint, *previous[:15])
        _flat_failures[trace_id] = previous
        _flat_failures.move_to_end(trace_id)
        if len(_flat_failures) > 32:
            _flat_failures.popitem(last=False)
    return True


def _marked_tool(attributes) -> bool:
    metadata = attributes.get("metadata")
    if not isinstance(metadata, str) or MCP_TOOL_METADATA_KEY not in metadata:
        return False
    try:
        decoded = json.loads(metadata)
    except (ValueError, RecursionError):
        # OTel may have truncated a marked tool's metadata.
        return True
    return isinstance(decoded, dict) and decoded.get(MCP_TOOL_METADATA_KEY) is True


def _failed_result(value, known, *, marked=False, trace_id=None) -> bool:
    from ksadk.mcp_runtime._diagnostics import Redactor, business_failure

    raw = value
    if isinstance(value, str):
        if len(value) > _MAX_PROJECTION_CHARS or (known and hash(value) in known):
            return True
        if marked and _bind_failure(trace_id, value):
            return True
        if value.lstrip().startswith(("{", "[")):
            value = json.loads(value)
    if isinstance(value, dict):
        if marked and business_failure(value):
            _bind_failure(trace_id, raw, explicit=True)
            return True
        if (
            value.get("isError") is True
            or value.get("is_error") is True
            or business_failure(value.get("structuredContent", value.get("structured_content")))
        ):
            return True
        if "_meta" in value and value["_meta"] is None:
            value = {key: item for key, item in value.items() if key != "_meta"}

    # Resume on another worker has no in-process marker. Inspect only tool
    # messages for sensitive echoes; leave unrelated prompts and text intact.
    redactor = Redactor()
    redactor.clean(value)
    return redactor.redacted or redactor.remaining < 0


def _tool_message(value):
    # Newer LangChain versions wrap the legacy fields in {type: tool, data: ...}.
    if value.get("type") == "tool" and isinstance(value.get("data"), dict):
        return value["data"]
    return value


def _has_failed_message(value, known) -> bool:
    # OpenInference serializes ToolMessage as a dict on chains and inside
    # constructor kwargs for LLMs. Do not inspect arbitrary user message text.
    if isinstance(value, list):
        return any(_has_failed_message(item, known) for item in value)
    if not isinstance(value, dict):
        return False
    if value.get("type") == "tool" or value.get("role") == "tool":
        return _failed_result(_tool_message(value).get("content"), known)
    return any(_has_failed_message(item, known) for item in value.values())


def _returned_failure(span, *, marked=False) -> bool:
    # An OAuth result may reappear from history in another process or trace.
    # Check protocol fields on tool messages, never names or prose.
    attributes = span.attributes or {}
    trace_id = span.context.trace_id if span.context else None
    known = _flat_failures.get(trace_id, ())
    try:
        for key in ("output.value", "input.value"):
            raw = attributes.get(key)
            if not isinstance(raw, str):
                continue
            direct = marked and key == "output.value"
            if direct and ((known and hash(raw) in known) or _bind_failure(trace_id, raw)):
                return True
            if not direct and '"tool"' not in raw:
                continue
            if not raw.lstrip().startswith(("{", "[")):
                if direct and _failed_result(raw, known):
                    return True
                continue
            if len(raw) > _MAX_PROJECTION_CHARS:
                return True
            value = json.loads(raw)
            if direct and isinstance(value, dict):
                message = _tool_message(value)
                if message.get("status") == "error":
                    return True
                if value.get("type") == "tool" or "tool_call_id" in message:
                    message = message.get("content")
                if _failed_result(message, known, marked=True, trace_id=trace_id):
                    return True
            if _has_failed_message(value, known):
                return True

        # LLM input may retain only flattened messages after SDK attribute limits.
        for key, role in attributes.items():
            if role == "tool" and key.endswith(".message.role"):
                content = attributes.get(key.removesuffix("role") + "content")
                if isinstance(content, str) and _failed_result(content, known):
                    return True
    except (ValueError, RecursionError, OverflowError):
        # Fail closed for truncated or malformed MCP projections.
        return True
    return False


def _is_mcp_failure(span: ReadableSpan) -> bool:
    # A LangChain tool and its enclosing runnable can each record the full
    # ExceptionGroup, including errors with provider-controlled text. Parent
    # chains do not inherit tool metadata but retain the SDK's exception note.
    description = span.status.description or ""
    if MCP_FAILURE_NOTE in description:
        return True
    for event in span.events or ():
        if event.name == "exception":
            fields = event.attributes or {}
            for key in ("exception.stacktrace", "exception.message"):
                value = fields.get(key)
                if isinstance(value, str) and MCP_FAILURE_NOTE in value:
                    return True
    attributes = span.attributes or {}
    if attributes.get("openinference.span.kind") != "TOOL":
        return _returned_failure(span)
    if not _marked_tool(attributes):
        return False
    return (
        span.status.status_code == StatusCode.ERROR
        or any(e.name == "exception" for e in span.events or ())
        or _returned_failure(span, marked=True)
    )


def project_mcp_span(span: ReadableSpan) -> ReadableSpan:
    """Restrict only MCP transport and failed MCP callbacks before SDK export."""
    scope = getattr(getattr(span, "instrumentation_scope", None), "name", "")
    transport = scope == "mcp-python-sdk"
    if not transport and not (
        scope == "openinference.instrumentation.langchain" and _is_mcp_failure(span)
    ):
        return span
    allowed = {"ksadk.session_id", "ksadk.user_id", "mcp.request_id"}
    if not transport:
        allowed.update({"openinference.span.kind", "tool.name", "llm.model_name", "llm.provider"})
        # Keep usage aggregation even when the model prompt includes a failed tool.
        allowed.update(
            key for key, value in (span.attributes or {}).items()
            if key.startswith(("gen_ai.usage.", "llm.usage.", "llm.token_count."))
            and type(value) is int
        )
    return clone_span(
        span,
        attributes={k: v for k, v in (span.attributes or {}).items() if k in allowed},
        resource=span.resource,
        safe_name=_mcp_transport_name(span.name) if transport else span.name,
    )


def clone_span(
    span: ReadableSpan,
    *,
    attributes: dict[str, Any],
    resource: Resource | None,
    safe_name: str | None = None,
) -> ReadableSpan:
    restricted = safe_name is not None
    return ReadableSpan(
        name=safe_name if restricted else span.name,
        context=span.context,
        parent=span.parent,
        resource=resource,
        attributes=attributes,
        events=() if restricted else span.events,
        links=() if restricted else span.links,
        kind=span.kind,
        status=Status(span.status.status_code) if restricted else span.status,
        start_time=span.start_time,
        end_time=span.end_time,
        instrumentation_scope=getattr(span, "instrumentation_scope", None),
    )
