"""Clone spans for SDK exporters with a restricted projection for MCP transport."""

import json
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
        return False
    if span.status.status_code != StatusCode.ERROR and not any(
        e.name == "exception" for e in span.events or ()
    ):
        return False
    metadata = attributes.get("metadata")
    if not isinstance(metadata, str) or MCP_TOOL_METADATA_KEY not in metadata:
        return False
    try:
        decoded = json.loads(metadata)
    except (ValueError, RecursionError):
        # OTel may have truncated a marked tool's metadata.
        return True
    return isinstance(decoded, dict) and decoded.get(MCP_TOOL_METADATA_KEY) is True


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
        allowed.update({"openinference.span.kind", "tool.name"})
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
