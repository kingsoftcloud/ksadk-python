"""Correlation on outbound MCP requests, independent of the tool's input schema."""

from __future__ import annotations

import json

import anyio

from ._metadata import REQUEST_META as REQUEST_META
from ._request import log_provider_request_id

_TRACE_KEYS = frozenset({"baggage", "tracestate", "traceparent"})


async def invoke_tool(session, name, arguments):
    """Determine support before the single send. A TypeError may follow execution."""
    call = session.call_tool
    exchange = session_exchange(session)
    fields = getattr(exchange, "outbound", None)
    kwargs = {"meta": fields[1]} if fields else {}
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


def _encode_envelope(request, message):
    from ksadk._mcp_compat import httpx_module

    encoded = json.dumps(message, ensure_ascii=False, separators=(",", ":")).encode()
    # httpx and httpx2 cache .content separately from the outgoing byte stream.
    request.stream = httpx_module().ByteStream(encoded)
    request._content = encoded
    request.headers["Content-Length"] = str(len(encoded))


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
        for key in _TRACE_KEYS:
            meta.pop(key, None)
        if not meta:
            del params["_meta"]
        _encode_envelope(request, message)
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
        self.outbound = None
        self.bound_result = None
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

    def begin(self, tool, *, fields=None):
        self.bound_result = None
        self.outbound = fields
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
            if self.outbound:
                raise ValueError("Invalid MCP business envelope")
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
            if self.outbound:
                raise ValueError("Ambiguous MCP dispatch")
            return
        if self.outbound:
            headers, expected = self.outbound
            meta = params.get("_meta")
            if (
                not isinstance(meta, dict)
                or any(meta.get(k) != v for k, v in expected.items())
                or "X-Request-Id" in request.headers
                or any(k in request.headers for k in headers)
            ):
                raise ValueError("Invalid MCP request metadata")
            # Both MCP client generations omit top-level null metadata during
            # model serialization. Restore only those admitted nulls, never
            # replace conflicting values or modify the tool arguments.
            missing = expected.keys() - meta.keys()
            if missing:
                meta.update(dict.fromkeys(missing))
                _encode_envelope(request, message)
            request.headers.update(headers)
            request.headers["X-Request-Id"] = expected[REQUEST_META]
        self._request = (object(), rpc_id)
        request.extensions["ksadk.mcp.request"] = self._request
        request.extensions["ksadk.mcp.redirect_observer"] = self._redirect

    async def _redirect(self, response):
        # OAuth transport rejects redirects before HTTPX's response hooks.
        self.status = response.status_code
        attempt = getattr(self, "raw_attempt", None)
        if attempt and not self._ambiguous:
            from ._response import observe_unparsed

            attempt.headers(response)
            await observe_unparsed(response, self._request[1], attempt)

    def _bind_result(self, result):
        self.bound_result = result

    def take_bound_result(self):
        """A validated model may have dropped provider-specific fields."""
        result, self.bound_result = self.bound_result, None
        return None if self._ambiguous else result

    def _cursor(self, url, value):
        self._resume = (url, value) if value else None

    async def response(self, response):
        log_provider_request_id("mcp", response)
        self.stateful |= "mcp-session-id" in response.headers
        request = response.request
        if request.method != "POST":
            if (
                not self.streamable
                and request.method == "GET"
                and response.status_code == 200
                and response.headers.get("content-type", "").partition(";")[0].strip().lower()
                == "text/event-stream"
            ):
                from ._response import observe_reply

                await observe_reply(
                    response, None, {}, None, on_result=self._bind_result, legacy=self
                )
                return
            # A resumed event stream is not an independent business attempt.
            # Do not attach a background reader's events or authorization errors.
            if (
                request.method == "GET"
                and self.abort
                and not self._ambiguous
                and response.status_code == 200
                and response.headers.get("content-type", "").partition(";")[0].strip().lower()
                == "text/event-stream"
                and getattr(self, "_resume", None)
                == (request.url, request.headers.get("last-event-id"))
            ):
                from ._response import observe_reply

                await observe_reply(
                    response,
                    self._request[1],
                    self._evidence,
                    self.abort,
                    attempt=getattr(self, "raw_attempt", None),
                    on_result=self._bind_result,
                    on_cursor=self._cursor,
                )
            return
        if self.phase in {"initialize", "catalog"}:
            self.status = response.status_code
            self.denial = _denial(response) or self.denial
        elif self._request and request.extensions.get("ksadk.mcp.request") is self._request:
            if not self.streamable and self.status == 200 and 200 <= response.status_code < 300:
                # The matched GET event can precede the POST acknowledgement.
                return
            if self.status is not None:
                self._ambiguous = True
            self.status = response.status_code
            self.denial = _denial(response)
            attempt = getattr(self, "raw_attempt", None) if not self._ambiguous else None
            if attempt and (self.streamable or self.status >= 300):
                attempt.headers(response)
            if self.status >= 400 and not self._ambiguous:
                from ._response import capture_error, observe_unparsed

                self._evidence = await capture_error(
                    response, self._request[1], confirm=self._confirm if self.denial else None
                )
                if attempt:
                    await observe_unparsed(response, self._request[1], attempt)
            elif self.streamable and 200 <= self.status < 300 and not self._ambiguous:
                from ._response import observe_reply

                self._evidence = {}
                await observe_reply(
                    response,
                    self._request[1],
                    self._evidence,
                    self.abort,
                    attempt=attempt,
                    on_result=self._bind_result,
                    on_cursor=self._cursor,
                )
            elif attempt and 300 <= self.status < 400:
                await self._redirect(response)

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
