"""Generate bounded diagnostics independently of the result returned to the tool caller."""

from __future__ import annotations

import json
import math
import re
import unicodedata
from contextlib import contextmanager
from contextvars import ContextVar
from itertools import islice

from ksadk.common.diagnostics import safe_diagnostic_text

MASK = "[REDACTED]"
MAX_MESSAGE = 512
MAX_EVENT = 8192
_PRIVATE = re.compile(
    r"authorization|cookie|password|passwd|secret|token|credential|api.?key|access.?key|"
    r"signature|headers?|arguments|raw.?request|raw.?response|stack.?trace|traceback|"
    r"e.?mail|phone|mobile|identity.?card|id.?card|national.?id|身份证|手机号|邮箱|"
    r"(?:user|account|tenant|session|customer|project|client)[_.-]?id|"
    r"^(?:ak|sk|uid|tel|address|code_verifier|private_key)$",
    re.I,
)
_PERSONAL = re.compile(
    r"[\w.+%-]{1,128}@[\w.-]{1,200}\.[a-zA-Z]{2,63}|"
    r"(?<!\d)(?:\+?86[- ]?)?1[3-9]\d[- ]?\d{4}[- ]?\d{4}(?!\d)|"
    r"(?<!\d)\d{17}[\dXx](?!\d)|(?<!\d)\d{15}(?!\d)|"
    r"\+\d{1,3}[- ]?\(?\d{2,4}\)?(?:[- ]?\d){6,10}\b|"
    r"\beyJ[\w-]{6,}\.[\w-]+\.[\w-]+",
    re.I,
)
_NAMED = re.compile(
    r"""(?i)(?:\b(?:ak|sk|uid|phone|mobile|e?mail|user[_-]?id|account[_-]?id|"""
    r"""session[_-]?id|signature|code_verifier)\b|手机号|身份证号?|邮箱)"""
    r"""["']?\s*[:=：]\s*(?:"[^"]*"|'[^']*'|[^\s,;}\]]+)"""
)
_ESCAPED = re.compile(r"\\u([0-9a-fA-F]{4})")
_SCRIPT = re.compile(r"<\s*(?:script|style|iframe|svg|img|object)\b|javascript:", re.I)
_CODE = re.compile(r"[a-zA-Z0-9_][a-zA-Z0-9_.:-]{0,95}")
_values = ContextVar("mcp_sensitive_values", default=())


def compact(value):
    return json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(",", ":"))


@contextmanager
def protect_inputs(arguments=None, headers=None):
    """Remember sensitive scalar inputs only for this call, including unlabelled echoes."""
    # A nested Broker request must also protect the enclosing tool's inputs.
    outer = _values.get()
    values = set(outer or ())
    remaining = 256

    def collect(obj, private=False, depth=0):
        nonlocal remaining
        remaining -= 1
        if depth > 8 or remaining < 0:
            raise ValueError
        if isinstance(obj, dict):
            for k, v in obj.items():
                collect(v, private or bool(_PRIVATE.search(str(k))), depth + 1)
        elif isinstance(obj, (list, tuple)):
            for v in obj:
                collect(v, private, depth + 1)
        elif isinstance(obj, str) and not private and obj.lstrip().startswith(("{", "[")):
            if len(obj) <= 16384:
                try:
                    nested = parse_json(obj)
                except ValueError:
                    return
                collect(nested, False, depth + 1)
        elif private and type(obj) in (str, int) and obj != "":
            text = str(obj)
            if len(text) > 16384 or len(values) >= 64:
                raise ValueError
            values.add(unicodedata.normalize("NFKC", text))
            if text.lower().startswith(("bearer ", "basic ")):
                values.add(text.split(" ", 1)[1])

    try:
        if outer is None:
            raise ValueError
        collect(arguments)
        collect(headers, True)
    except Exception:
        values = None  # if inspection was incomplete, suppress the downstream text
    token = _values.set(values)
    try:
        yield
    finally:
        _values.reset(token)
        if values is not None:
            values.clear()


def remember_bearer(credential):
    values = _values.get()
    if isinstance(values, set) and isinstance(credential, str) and credential:
        values.add(credential)


def _unique(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("ambiguous JSON")
    return result


def parse_json(text):
    return json.loads(text, object_pairs_hook=_unique)


class Redactor:
    def __init__(self):
        self.redacted = False
        self.truncated = False
        self.remaining = 192

    def mask(self):
        self.redacted = True
        return MASK

    def text(self, value, limit=MAX_MESSAGE):
        if not isinstance(value, str) or _values.get() is None:
            return self.mask()
        if len(value) > 16384:
            self.truncated = True
            return self.mask()
        value = _ESCAPED.sub(lambda m: chr(int(m[1], 16)), value).replace(r"\"", '"')
        normalized = unicodedata.normalize("NFKC", value)
        text = normalized
        if _SCRIPT.search(text):
            return self.mask()
        text = " ".join("".join(c if c.isprintable() else " " for c in text).split())
        for secret in sorted(_values.get() or (), key=len, reverse=True):
            if secret:
                text = text.replace(secret, MASK)
        text = _PERSONAL.sub(MASK, _NAMED.sub(MASK, safe_diagnostic_text(text, limit=16384)))
        self.redacted |= MASK in text
        if text == normalized and value.isprintable():
            text = value
        encoded = text.encode()
        if len(encoded) > limit:
            self.truncated = True
            text = encoded[:limit].decode("utf-8", "ignore")
        return text

    def clean(self, value, depth=0):
        self.remaining -= 1
        if depth >= 6 or self.remaining < 0:
            self.truncated = True
            return "[TRUNCATED]"
        if isinstance(value, str):
            if len(value) > 16384:
                self.truncated = True
                return self.mask()
            stripped = value.strip()
            if stripped.startswith(("{", "[")) and stripped.endswith(("}", "]")):
                try:
                    nested = parse_json(stripped)
                except (ValueError, RecursionError):
                    return self.mask()
                return self.clean(nested, depth + 1)
            return self.text(value, 2048)
        if isinstance(value, dict):
            result = {}
            self.truncated |= len(value) > 32
            for key, item in islice(value.items(), 32):
                if not isinstance(key, str) or key == "_meta":
                    self.redacted = True
                    continue
                label = self.text(key, 96)
                if not label or label in result or MASK in label:
                    self.redacted = True
                    continue
                result[label] = (
                    self.mask() if _PRIVATE.search(label) else self.clean(item, depth + 1)
                )
            return result
        if isinstance(value, (list, tuple)):
            self.truncated |= len(value) > 16
            return [self.clean(item, depth + 1) for item in value[:16]]
        if value is None or isinstance(value, bool):
            return value
        if type(value) in (int, float) and math.isfinite(value):
            return self.mask() if self.text(str(value)) == MASK else value
        return self.mask()

    def diagnostic(self, source, message, detail=None, *, capture="complete", **extra):
        message = self.text(message)
        if detail is not None and len(compact(detail).encode()) > 6000:
            detail = None
            self.truncated = True
        result = dict(
            source=source,
            message=message,
            capture=capture,
            redacted=self.redacted,
            truncated=self.truncated,
            **extra,
        )
        if detail is not None:
            result["detail"] = detail
        return result


def unavailable(source="transport"):
    return dict(source=source, message=MASK, redacted=True, truncated=False, capture="unavailable")


def safe_message(value):
    try:
        redactor = Redactor()
        cleaned = redactor.clean(value)
        return redactor.text(cleaned if isinstance(cleaned, str) else compact(cleaned))
    except Exception:
        return MASK


def _reason(value):
    if isinstance(value, str):
        return value if value.strip() and value != MASK else None
    if isinstance(value, dict):
        for key in ("error", "message", "detail", "reason", "description", "title"):
            if message := _reason(value.get(key)):
                return message
    return None


def business_failure(value):
    """Observe explicit business flags without changing protocol or tool results."""
    return isinstance(value, dict) and (value.get("success") is False or value.get("ok") is False)


def declared_failure(result):
    """Only the envelope and structuredContent can declare a business failure."""
    return business_failure(result) or (
        isinstance(result, dict)
        and business_failure(result.get("structuredContent", result.get("structured_content")))
    )


def remember_business_result(value):
    """Correlate the unchanged ToolMessage with a failure only the application saw."""
    try:
        from opentelemetry import trace

        context = trace.get_current_span().get_span_context()
        if context.is_valid:
            from ksadk.tracing._span_projection import remember_tool_failure

            text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
            remember_tool_failure(text)
    except Exception:
        # Optional tracing must not change the receipt or the tool result.
        pass


def tool_diagnostic(result, *, is_error=None):
    """Project text blocks and structured errors. Do not copy arbitrary tool metadata."""
    try:
        redactor = Redactor()
        structured = result.get("structuredContent") or result.get("structured_content")
        structured = redactor.clean(structured)
        blocks = result.get("content") or []
        texts = []
        for part in islice(blocks, 16):
            text = part.get("text") if isinstance(part, dict) else part
            if isinstance(text, str) and text.strip():
                texts.append(redactor.clean(text))
        redactor.truncated |= len(blocks) > 16
        detail = {"content": texts}
        if structured is not None:
            detail["structuredContent"] = structured
        # Unknown provider fields belong to the raw callback, not the log.
        root = redactor.clean(
            {
                key: result[key]
                for key in (
                    "ok",
                    "success",
                    "error",
                    "code",
                    "errorCode",
                    "error_code",
                    "message",
                    "detail",
                    "reason",
                    "description",
                    "title",
                )
                if key in result
            }
        )
        if root:
            detail["result"] = root
        candidates = {}
        metadata = result.get("_meta")
        meta_error = None
        if isinstance(metadata, dict):
            # Never include the complete metadata object in diagnostics.
            error = metadata.get("error")
            if isinstance(error, dict):
                fields = {key: error.get(key) for key in ("code", "errorCode", "error_code")}
                if isinstance(error.get("message"), str):
                    fields["message"] = error["message"]
                meta_error = redactor.clean(fields)
        for source, data in [
            ("structured", structured),
            ("result", root),
            ("meta", meta_error),
            *(("text_json", t) for t in texts),
        ]:
            if isinstance(data, dict):
                for item in (data.get("error"), data):
                    if isinstance(item, dict):
                        for key in ("code", "error_code", "errorCode"):
                            code = item.get(key)
                            if type(code) in (str, int) and _CODE.fullmatch(str(code)):
                                candidates.setdefault(str(code), source)
        extra = {}
        if len(candidates) == 1:
            code, source = candidates.popitem()
            extra.update(tool_error_code=code, tool_error_source=source)
        message = (
            _reason(structured)
            or _reason(root)
            or next((m for t in texts if (m := _reason(t))), None)
        )
        if message is None and meta_error:
            message = _reason(meta_error)
        if message is None and structured:
            message = compact(structured)
        if is_error is None:
            is_error = result.get("isError", result.get("is_error")) is True
        return redactor.diagnostic(
            "tool", message or "MCP_TOOL_FAILED", detail, is_error=is_error, **extra
        )
    except Exception:
        return unavailable("tool")


def receipt_summary(detail):
    """Apply today's policy to both incoming and historical error summaries."""
    try:
        if isinstance(detail, str):
            detail = parse_json(detail)
        if not isinstance(detail, dict):
            return {}
        data = {}
        for key in ("phase", "reason"):
            label = detail.get(key)
            if isinstance(label, str) and re.fullmatch(r"[a-zA-Z_]{1,64}", label):
                data[key] = label
        for key in ("http_status", "rpc_code"):
            value = detail.get(key)
            if type(value) is int:
                data[key] = value
        for key in ("rpc_message", "http_message", "tool_message"):
            if isinstance(detail.get(key), str):
                data[key] = safe_message(detail[key])
        return data
    except Exception:
        return {}


def safe_log(logger, level, *args, **kwargs):
    """A broken application log handler must not change a tool's outcome."""
    try:
        logger.log(level, *args, **kwargs)
    except Exception:
        pass


def render_event(fields, diagnostic):
    """One single-line JSON value for the log and the tool observation."""
    try:
        data = dict(diagnostic)
        data.update(
            event="mcp.downstream_error",
            request_id=fields["mcp_request_id"],
            code=fields.get("mcp_error_code"),
            retryable=False,
            outcome_unknown=fields.get("mcp_outcome_unknown", False),
        )
        for name in ("phase", "reason", "http_status", "rpc_code", "attempt", "server", "tool"):
            value = fields.get("mcp_" + name)
            if value is not None:
                data[name] = value
        try:
            from opentelemetry import trace

            context = trace.get_current_span().get_span_context()
            if context.is_valid:
                data.update(trace_id=f"{context.trace_id:032x}", span_id=f"{context.span_id:016x}")
        except Exception:
            pass
        payload = compact(data)
        if len(payload.encode()) > MAX_EVENT:
            data.pop("detail", None)
            data["truncated"] = True
            payload = compact(data)
        if len(payload.encode()) <= MAX_EVENT:
            return data, payload
    except Exception:
        pass
    data = dict(event="mcp.downstream_error", request_id=fields["mcp_request_id"], **unavailable())
    return data, json.dumps(data, ensure_ascii=True, separators=(",", ":"))
