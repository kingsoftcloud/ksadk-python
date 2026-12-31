"""可进入运行事件和日志的异常摘要。"""

from __future__ import annotations

import re
import traceback

# LangChain callbacks may finish on another thread, outside the MCP call context.
MCP_TOOL_METADATA_KEY = "ksadk.mcp.tool"
MCP_FAILURE_NOTE = "[ksadk.mcp.failure]"

_URL = re.compile(r"\b[A-Za-z][A-Za-z0-9+.-]*://[^\s<>\"']+")
_AUTH = re.compile(r"\b(?:bearer|basic)\s+[^\s,;\"']+", re.IGNORECASE)
_PRIVATE_HEADER = re.compile(
    r"\b(?:[A-Za-z0-9]+[_-])*(?:set-cookie|cookie|authorization)[\"']?"
    r"\s*[:=]\s*[^\r\n]+",
    re.IGNORECASE,
)
_CREDENTIAL = re.compile(
    r"\b(?:[A-Za-z0-9]+[_-])*(?:api[_-]?key|access[_-]?key(?:[_-]?id)?|"
    r"secret[_-]?access[_-]?key|"
    r"authorization|password|passwd|(?:access[_-]?|refresh[_-]?|session[_-]?)token|"
    r"secret|client[_-]?secret|_authToken)[\"']?\s*[:=]\s*"
    r"(?:\"(?:\\.|[^\"\\])*\"|'(?:\\.|[^'\\])*'|[^\s,;}\]]+)",
    re.IGNORECASE,
)
_API_KEY = re.compile(r"\bsk-[A-Za-z0-9_-]{8,}\b", re.IGNORECASE)


def safe_exception_locations(error: BaseException) -> list[dict[str, object]]:
    """Exception types and source locations, without text, code, or locals."""
    chain = []
    current: BaseException | None = error
    seen: set[int] = set()
    while current is not None and id(current) not in seen and len(chain) < 5:
        seen.add(id(current))
        chain.append({"type": type(current).__name__, "locations": [
            f"{frame.name}:{frame.lineno}" for frame in traceback.extract_tb(current.__traceback__)
        ]})
        current = current.__cause__ or current.__context__
    return chain


def safe_exception_detail(error: Exception, *, limit: int = 2048) -> str:
    """保留异常类型与诊断文本，去掉 URL、凭证和 cookie 后再截断。

    URL 整体移除，避免遗漏签名下载地址中厂商各异的鉴权参数。
    不使用 exc_info，防止日志在安全摘要后再次打印原始异常。
    """
    return safe_diagnostic_text(f"{type(error).__name__}: {error}", limit=limit)


def safe_diagnostic_text(detail: str, *, limit: int = 2048) -> str:
    """Redact a diagnostic message without adding a Python exception type."""
    for pattern in (_URL, _AUTH, _PRIVATE_HEADER, _CREDENTIAL, _API_KEY):
        detail = pattern.sub("[REDACTED]", detail)
    return detail[:limit]


def mcp_public_request_id(value: object) -> str | None:
    """Allow a safe correlation ID only, including after a durable replay."""
    if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.:-]{0,127}", value):
        return None
    from ksadk.mcp_runtime._diagnostics import safe_message

    return value if safe_message(value) == value else None


def mcp_unknown_message(request_id: object = None) -> str:
    message = "工具可能已执行，暂未收到确认。请先查询执行记录，避免重复操作。"
    value = mcp_public_request_id(request_id)
    return f"{message} RequestId: {value}" if value else message


def langgraph_failure_details(
    error: Exception, default_code: str,
) -> tuple[str, str, dict[str, object]]:
    """Never infer an execution outcome from provider or model text."""
    cause = error
    while isinstance(cause, ExceptionGroup) and len(cause.exceptions) == 1:
        cause = cause.exceptions[0]
    if isinstance(cause, RuntimeError):
        from ksadk.mcp_runtime._errors import _MCPCallError

        if isinstance(cause, _MCPCallError):
            if cause.outcome_unknown:
                code = "MCP_TOOL_OUTCOME_UNKNOWN"
                fact: dict[str, object] = {"code": code, "outcome_unknown": True}
                request_id = mcp_public_request_id(cause.request_id)
                if request_id:
                    fact["request_id"] = request_id
                return code, mcp_unknown_message(request_id), {
                    "error_type": type(cause).__name__, "mcp": fact,
                }
            # Keep the diagnostic on the exception for trusted code only.
            public = cause.public_error()["error"]
            message = public if isinstance(public, str) and re.fullmatch(
                r"[A-Z][A-Z0-9_]{0,79}", public
            ) else "MCP_TOOL_FAILED"
            return default_code, message, {"error_type": type(cause).__name__}
    return default_code, _ordinary_failure(error), {"error_type": type(error).__name__}


def public_langgraph_failure(error: Exception) -> str:
    return langgraph_failure_details(error, "langgraph_failed")[1]


def _ordinary_failure(error: Exception) -> str:
    """A2UI 校验异常的原文含组件输入，只在运行事件中替换为可展示的提示。"""
    from pydantic import ValidationError

    if isinstance(error, ValidationError) and error.title == (
        "union[CreateSurfaceMessage,UpdateComponentsMessage,UpdateDataModelMessage,DeleteSurfaceMessage]"
    ):
        return "A2UI 卡片格式不正确，无法展示。"
    return str(error) or type(error).__name__
