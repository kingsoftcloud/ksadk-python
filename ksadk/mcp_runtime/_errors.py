"""Bounded, redacted diagnostics from MCP protocol errors and tool results."""

from __future__ import annotations

from contextlib import contextmanager

from ._diagnostics import Redactor, compact, unavailable


def rpc_projection(code, message, data):
    """Only sanitized content can reach an exception or the dispatch ledger."""
    try:
        clean = Redactor()
        data = clean.clean(data)
        if len(compact(data).encode()) > 2048:
            clean.truncated = True
            data = None
        value = clean.clean(message)
        diagnostic = clean.diagnostic(
            "rpc", value if isinstance(value, str) else compact(value), data
        )
    except Exception:
        diagnostic = unavailable("rpc")
        data = None
    return {
        "rpc_code": code,
        "rpc_message": diagnostic["message"],
        "rpc_data": data,
        "diagnostic": diagnostic,
    }


def rpc_details(error: BaseException) -> dict:
    """MCP 1.x and 2.x both expose ErrorData via .error, including inside task groups."""
    if isinstance(error, BaseExceptionGroup):
        for child in error.exceptions:
            if details := rpc_details(child):
                return details
        return {}
    remote = getattr(error, "error", None)
    code = getattr(remote, "code", None)
    message = getattr(remote, "message", None)
    if type(code) is not int or not isinstance(message, str):
        return {}
    return rpc_projection(code, message, getattr(remote, "data", None))


def failure_details(error, status=None, evidence=None):
    """Describe a failed request without inferring an HTTP status from an RPC code."""
    details = rpc_details(error)
    if evidence is not None:
        client_code = details.get("rpc_code")
        details = dict(evidence)
        if client_code is not None and "rpc_code" not in details:
            details["diagnostic"] = {**details["diagnostic"], "client_rpc_code": client_code}
    while isinstance(error, BaseExceptionGroup) and len(error.exceptions) == 1:
        error = error.exceptions[0]
    if status is None:
        status = getattr(getattr(error, "response", None), "status_code", None)
    if type(status) is int and 100 <= status <= 599:
        details["http_status"] = status
    if details.get("http_status", 0) >= 400:
        # mcp 2.x synthesizes INTERNAL_ERROR when there is no JSON-RPC error body.
        if evidence is None and details.get("rpc_message") == "Server returned an error response":
            details = {"http_status": status}
        reason = "HTTP_STATUS"
    elif "rpc_code" in details:
        reason = "RPC_ERROR"
    else:
        reason = "UNKNOWN"
    if reason == "UNKNOWN":
        import httpx

        from ksadk._mcp_compat import httpx_module

        backend = httpx_module()
        if isinstance(error, (TimeoutError, httpx.TimeoutException, backend.TimeoutException)):
            reason = "TIMEOUT"
        elif isinstance(error, (OSError, httpx.TransportError, backend.TransportError)):
            reason = "TRANSPORT_ERROR"
    return {**details, "reason": reason}


@contextmanager
def failure_phase(phase):
    """Supply a fallback only when a more specific phase is unavailable."""
    try:
        yield
    except _MCPCallError as exc:
        exc.phase = exc.phase or phase
        raise


class _MCPCallError(RuntimeError):
    """Keep the original machine code and exception args for existing callers."""

    outcome_unknown = False
    replayed = False

    def __init__(
        self,
        code,
        *,
        request_id=None,
        phase=None,
        reason=None,
        http_status=None,
        rpc_code=None,
        rpc_message=None,
        rpc_data=None,
        tool_message=None,
        diagnostic=None,
    ):
        self.code = code
        self.request_id = request_id
        self.phase = phase
        self.reason = reason
        self.http_status = http_status
        self.rpc_code = rpc_code
        self.rpc_message = rpc_message
        self.rpc_data = rpc_data
        self.tool_message = tool_message
        self.diagnostic = diagnostic
        super().__init__(code)

    def __str__(self):
        message = super().__str__()
        if self.rpc_code is not None:
            message += f" | MCP Error ({self.rpc_code}): {self.rpc_message}"
        elif self.tool_message:
            message += f" | {self.tool_message}"
        elif self.diagnostic:
            message += f" | {self.diagnostic['message']}"
        if self.reason or self.http_status:
            message += f" | {self.phase or 'mcp'}: {self.reason or 'UNKNOWN'}"
            if self.http_status is not None:
                message += f" (HTTP {self.http_status})"
        if self.request_id:
            message += f" | RequestId: {self.request_id}"
        return message

    def public_error(self):
        result = {"error": self.code}
        if self.request_id:
            result["request_id"] = self.request_id
        if self.phase and self.reason:
            result.update(phase=self.phase, reason=self.reason)
        if self.http_status is not None:
            result["http_status"] = self.http_status
        if self.rpc_code is not None:
            result["rpc_code"] = self.rpc_code
            result["message"] = self.rpc_message
        elif self.tool_message:
            result["message"] = self.tool_message
        elif self.diagnostic:
            result["message"] = self.diagnostic["message"]
        return result
