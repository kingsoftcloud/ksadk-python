"""Per-session HTTP evidence. Never keep request bodies or consume the SSE stream."""

from __future__ import annotations

import json

from .._request import log_provider_request_id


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

    def __init__(self):
        self.stateful = False
        self.phase = "initialize"
        self.status = None
        self.denial = None
        self._tool = None
        self._request = None
        self._ambiguous = False

    def ready(self):
        # A notification may have failed without preventing a successful listing.
        self.phase = "ready"
        self.denial = self.status = None

    def begin(self, tool):
        self.phase = "call_tool"
        self._tool = tool

    async def request(self, request):
        if self._tool is None or request.method != "POST":
            return
        try:
            message = json.loads(request.content)
        except (ValueError, RuntimeError):
            # Some third-party transports stream bodies. Never guess their outcome.
            self._ambiguous = True
            return
        if not isinstance(message, dict) or message.get("method") != "tools/call":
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

    def check_failure(self, error):
        # A group with several causes may include an unrelated denial.
        while isinstance(error, BaseExceptionGroup):
            if len(error.exceptions) != 1:
                self._ambiguous = True
                break
            error = error.exceptions[0]

    @property
    def rejected_call(self):
        if self.phase == "call_tool" and self._request and not self._ambiguous:
            return self.denial
        return None


def session_exchange(session):
    exchange = getattr(session, "_ksadk_exchange", None)
    return exchange if isinstance(exchange, Exchange) else None
