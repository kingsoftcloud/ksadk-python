"""Correlation on outbound MCP requests, independent of the tool's input schema."""

from __future__ import annotations

import inspect
import json

import anyio

from ._request import current_mcp_request_id, log_provider_request_id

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
        kwargs = {"meta": {REQUEST_META: request_id}}
    else:
        kwargs = {}
    exchange = session_exchange(session)
    if exchange is None:
        return await call(name, arguments, **kwargs)
    # MCP may silently rewrite a foreign SSE frame's ID or leave the call
    # waiting forever. Abort this invocation only. Outer cancellations propagate.
    with anyio.CancelScope() as scope:
        exchange.abort = scope.cancel
        try:
            reply = await call(name, arguments, **kwargs)
        finally:
            exchange.abort = None
    if scope.cancel_called:
        raise ValueError("Invalid MCP response")
    return reply


def prepare_request(request, *, identify=False, trace_headers=None):
    """Strip automatic trace propagation from the buffered MCP envelope only.

    The client SDK injects trace context after call_tool receives meta. Do not touch
    nested application keys (including arguments._meta) or read streaming bodies.
    """
    # A transport or instrumentor can overwrite caller headers. Restore only
    # the explicitly configured values, without copying ambient context.
    for name in _TRACE_KEYS:
        if trace_headers and name in trace_headers:
            request.headers[name] = trace_headers[name]
        else:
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


def _denial(response):
    if response.status_code == 401:
        return "REAUTHORIZATION_REQUIRED"
    if response.status_code == 403:
        if "insufficient_scope" in response.headers.get("WWW-Authenticate", ""):
            return "INSUFFICIENT_SCOPE"
        return "BUSINESS_PERMISSION_DENIED"
    return None


class Exchange:
    """One MCP session can issue many POSTs, but owns at most one business call."""

    def __init__(self, *, configured_headers=None, streamable=True):
        # Legacy SSE delivers RPC frames on GET, the POST only acknowledges receipt.
        self.streamable = streamable
        self._trace_headers = {
            key.lower(): value
            for key, value in (configured_headers or {}).items()
            if key.lower() in _TRACE_KEYS
        }
        self.stateful = False
        self.phase = "initialize"
        self.status = None
        self.denial = None
        self._tool = None
        self._request = None
        self._ambiguous = False
        self._evidence = None
        self._confirmed = False
        self.abort = None

    def ready(self):
        # A notification may have failed without preventing a successful listing.
        self.phase = "ready"
        self.denial = self.status = None

    def begin(self, tool):
        self.phase = "call_tool"
        self._tool = tool

    async def request(self, request):
        message = prepare_request(
            request, identify=self._tool is not None, trace_headers=self._trace_headers
        )
        if self._tool is None or request.method != "POST":
            return
        if message is None:
            self._ambiguous = True
            return
        if message.get("method") != "tools/call":
            return
        rpc_id = message.get("id")
        params = message.get("params")
        if (
            self._request is not None
            or type(rpc_id) not in (int, str)
            or not isinstance(params, dict)
            or params.get("name") != self._tool
        ):
            self._ambiguous = True
            return
        self._request = (object(), rpc_id)
        request.extensions["ksadk.mcp.request"] = self._request

    async def response(self, response):
        log_provider_request_id("mcp", response)
        self.stateful |= "mcp-session-id" in response.headers
        request = response.request
        if request.method != "POST":
            return
        if self.phase in {"initialize", "catalog"}:
            self.status = response.status_code
            self.denial = _denial(response) or self.denial
        elif self._request and request.extensions.get("ksadk.mcp.request") is self._request:
            if self.status is not None:
                self._ambiguous = True
            self.status = response.status_code
            self.denial = _denial(response)
            if self.status >= 400 and not self._ambiguous:
                from ._response import capture_error

                self._evidence = await capture_error(
                    response, self._request[1], confirm=self._confirm if self.denial else None
                )
            elif self.streamable and 200 <= self.status < 300 and not self._ambiguous:
                from ._response import observe_reply

                self._evidence = {}
                await observe_reply(response, self._request[1], self._evidence, self.abort)

    def _confirm(self):
        self._confirmed = True

    @property
    def evidence(self):
        return None if self._ambiguous else self._evidence or None

    def check_failure(self, error):
        # A group with several causes may include an unrelated denial.
        while isinstance(error, BaseExceptionGroup):
            if len(error.exceptions) != 1:
                self._ambiguous = True
                break
            error = error.exceptions[0]

    @property
    def rejected_call(self):
        if self.phase == "call_tool" and self._request and self._confirmed and not self._ambiguous:
            return self.denial
        return None


def session_exchange(session):
    exchange = getattr(session, "_ksadk_exchange", None)
    return exchange if isinstance(exchange, Exchange) else None
