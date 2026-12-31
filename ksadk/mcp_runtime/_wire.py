"""Correlation on outbound MCP requests, independent of the tool's input schema."""

from __future__ import annotations

import inspect
import json

from ._request import current_mcp_request_id

REQUEST_META = "com.ksyun.ksadk/requestId"
_TRACE_KEYS = frozenset({"baggage", "tracestate", "traceparent"})


async def invoke_tool(session, name, arguments):
    """Determine support before the single send. A TypeError may follow execution."""
    call = session.call_tool
    request_id = current_mcp_request_id()
    try:
        meta = inspect.signature(call).parameters.get("meta")
    except (ValueError, TypeError):
        meta = None
    if request_id and meta and meta.kind in (meta.KEYWORD_ONLY, meta.POSITIONAL_OR_KEYWORD):
        return await call(name, arguments, meta={REQUEST_META: request_id})
    return await call(name, arguments)


def prepare_request(request, *, identify=False):
    """Strip automatic trace propagation from the buffered MCP envelope only.

    The client SDK injects trace context after call_tool receives meta. Do not touch
    nested application keys (including arguments._meta) or read streaming bodies.
    """
    for name in _TRACE_KEYS:
        request.headers.pop(name, None)
    if request.method != "POST":
        return None
    try:
        raw = request.content
        if not identify and b'"_meta"' not in raw:
            return None
        message = json.loads(raw)
    except (ValueError, RuntimeError):
        return None
    if not isinstance(message, dict):
        return None
    params = message.get("params")
    meta = params.get("_meta") if isinstance(params, dict) else None
    if isinstance(meta, dict) and _TRACE_KEYS.intersection(meta):
        from ksadk._mcp_compat import httpx_module

        for key in _TRACE_KEYS:
            meta.pop(key, None)
        if not meta:
            del params["_meta"]
        encoded = json.dumps(message, ensure_ascii=False, separators=(",", ":")).encode()
        # httpx and httpx2 cache .content separately from the outgoing byte stream.
        request.stream = httpx_module().ByteStream(encoded)
        request._content = encoded
        request.headers["Content-Length"] = str(len(encoded))
    return message
