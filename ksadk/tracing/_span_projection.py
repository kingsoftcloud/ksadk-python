"""Clone spans for SDK exporters with a restricted projection for MCP transport."""

import json
from collections import OrderedDict
from threading import Lock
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


_RESULT_KEYS = ("isError", "is_error", "structuredContent", "structured_content")
_MAX_PROJECTION_CHARS = 256 * 1024

# The API key adapter returns flattened structuredContent. Only correlate
# identical copies of a marked failure within its trace. Never retain bodies.
_flat_failures: OrderedDict[int, tuple[int, ...]] = OrderedDict()
_flat_lock = Lock()


def _remember_flat_failure(trace_id, content):
    if not trace_id or not isinstance(content, str):
        return
    fingerprint = hash(content)
    with _flat_lock:
        previous = _flat_failures.get(trace_id, ())
        if fingerprint not in previous:
            previous = (fingerprint, *previous[:15])
        _flat_failures[trace_id] = previous
        _flat_failures.move_to_end(trace_id)
        if len(_flat_failures) > 32:
            _flat_failures.popitem(last=False)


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
    from ksadk.mcp_runtime._diagnostics import business_failure

    raw = value
    if isinstance(value, str):
        if known and hash(value) in known:
            return True
        if not value.lstrip().startswith("{"):
            return False
        value = json.loads(value)
    if not isinstance(value, dict):
        return False
    if marked and business_failure(value):
        _remember_flat_failure(trace_id, raw)
        return True
    return (
        value.get("isError") is True
        or value.get("is_error") is True
        or business_failure(value.get("structuredContent", value.get("structured_content")))
    )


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
            if not direct and not known and not any(k in raw for k in _RESULT_KEYS):
                continue
            if not raw.lstrip().startswith(("{", "[")):
                continue
            if len(raw) > _MAX_PROJECTION_CHARS:
                return True
            value = json.loads(raw)
            if direct and isinstance(value, dict):
                value = _tool_message(value)
                if value.get("status") == "error" or _failed_result(value, known, marked=True):
                    return True
                if _failed_result(value.get("content"), known, marked=True, trace_id=trace_id):
                    return True
            if _has_failed_message(value, known):
                return True

        # LLM input may retain only flattened messages after SDK attribute limits.
        for key, role in attributes.items():
            if role == "tool" and key.endswith(".message.role"):
                content = attributes.get(key.removesuffix("role") + "content")
                if isinstance(content, str) and (known or any(k in content for k in _RESULT_KEYS)):
                    if len(content) > _MAX_PROJECTION_CHARS or _failed_result(content, known):
                        return True
    except (ValueError, RecursionError):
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
