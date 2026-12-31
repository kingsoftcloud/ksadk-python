"""Bounded, redacted diagnostics from MCP protocol errors and tool results."""

from __future__ import annotations

import json
import re
from typing import Any

from ksadk.common.diagnostics import safe_diagnostic_text

_PRIVATE = re.compile(
    r"authorization|cookie|password|passwd|secret|token|credential|api.?key|access.?key|"
    r"signature|headers?|arguments|raw.?request|raw.?response|stack.?trace|traceback",
    re.I,
)
_ESCAPED = re.compile(r"\\u([0-9a-fA-F]{4})")


def _unescape(match: re.Match) -> str:
    char = chr(int(match.group(1), 16))
    return char if char.isprintable() else " "


def safe_message(value: str) -> str:
    # Nested JSON errors often come back as quoted strings with escaped Unicode.
    text = _ESCAPED.sub(_unescape, value[:16384]).replace(r"\"", '"')
    text = "".join(char if char.isprintable() else " " for char in text)
    return safe_diagnostic_text(" ".join(text.split()), limit=1024)


def _clean(value: Any, depth: int = 0) -> Any:
    if depth >= 5:
        return "[TRUNCATED]"
    if isinstance(value, str):
        return safe_message(value)
    if isinstance(value, dict):
        if len(value) > 32:
            return "[TRUNCATED]"
        return {
            safe_message(k)[:100]: "[REDACTED]" if _PRIVATE.search(k) else _clean(v, depth + 1)
            for k, v in value.items()
            if isinstance(k, str)
        }
    if isinstance(value, list):
        return [_clean(v, depth + 1) for v in value[:16]]
    if type(value) in (int, float, bool):
        return value
    return None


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
    data = _clean(getattr(remote, "data", None))
    try:
        if len(json.dumps(data, ensure_ascii=False, allow_nan=False)) > 2048:
            data = None
    except (ValueError, TypeError):
        data = None
    return {"rpc_code": code, "rpc_message": safe_message(message), "rpc_data": data}


def tool_error_text(result: dict) -> str:
    for part in result.get("content") or ():
        text = part.get("text") if isinstance(part, dict) else part
        if isinstance(text, str) and text.strip():
            return safe_message(text)
    # Some tools only return structuredContent. Do not log the whole payload.
    data = result.get("structuredContent") or result.get("structured_content")
    if isinstance(data, dict):
        error = data.get("error")
        for value in (data.get("message"), error):
            if isinstance(value, dict):
                value = value.get("message")
            if isinstance(value, str) and value.strip():
                return safe_message(value)
    return ""


class _MCPCallError(RuntimeError):
    """Keep the original machine code and exception args for existing callers."""

    def __init__(
        self,
        code,
        *,
        request_id=None,
        phase=None,
        rpc_code=None,
        rpc_message=None,
        rpc_data=None,
        tool_message=None,
    ):
        self.code = code
        self.request_id = request_id
        self.phase = phase
        self.rpc_code = rpc_code
        self.rpc_message = rpc_message
        self.rpc_data = rpc_data
        self.tool_message = tool_message
        super().__init__(code)

    def __str__(self):
        message = super().__str__()
        if self.rpc_code is not None:
            message += f" | MCP Error ({self.rpc_code}): {self.rpc_message}"
        elif self.tool_message:
            message += f" | {self.tool_message}"
        if self.request_id:
            message += f" | RequestId: {self.request_id}"
        return message

    def public_error(self):
        result = {"error": self.code}
        if self.request_id:
            result["request_id"] = self.request_id
        if self.rpc_code is not None:
            result["rpc_code"] = self.rpc_code
            result["message"] = self.rpc_message
        elif self.tool_message:
            result["message"] = self.tool_message
        return result
