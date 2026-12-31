"""Clone spans for SDK exporters with a restricted projection for MCP transport."""

from typing import Any

from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import ReadableSpan
from opentelemetry.trace import Status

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


def clone_span(
    span: ReadableSpan,
    *,
    attributes: dict[str, Any],
    resource: Resource | None,
    mcp_transport: bool = False,
) -> ReadableSpan:
    if mcp_transport:
        # The MCP client puts remote error text in status.description and events.
        attributes = {
            key: value
            for key, value in attributes.items()
            if key in {"ksadk.session_id", "ksadk.user_id", "mcp.request_id"}
        }
    return ReadableSpan(
        name=_mcp_transport_name(span.name) if mcp_transport else span.name,
        context=span.context,
        parent=span.parent,
        resource=resource,
        attributes=attributes,
        events=() if mcp_transport else span.events,
        links=() if mcp_transport else span.links,
        kind=span.kind,
        status=Status(span.status.status_code) if mcp_transport else span.status,
        start_time=span.start_time,
        end_time=span.end_time,
        instrumentation_scope=getattr(span, "instrumentation_scope", None),
    )
