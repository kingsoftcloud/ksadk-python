"""Per-invocation MCP metadata, independent of model inputs and credential lookup."""

from __future__ import annotations

import inspect
import json
import math
import os
import re
from contextlib import contextmanager
from contextvars import ContextVar
from types import MappingProxyType

from ._diagnostics import parse_json

REQUEST_META = "com.ksyun.ksadk/requestId"
_CONTEXT = ContextVar("ksadk_mcp_inputs", default=None)
_HEADER = re.compile(r"[A-Za-z][A-Za-z0-9_-]{0,63}")
_RESERVED = frozenset(
    """
host connection user-agent keep-alive te trailer transfer-encoding upgrade expect date
via forwarded origin referer range traceparent tracestate baggage x-request-id x-real-ip
x-api-key api-key x-http-method-override x-original-url x-rewrite-url cache-control
pragma digest signature signature-input b3 dnt from
""".split()
)
_PREFIX = (
    "proxy-",
    "x-forwarded-",
    "mcp-",
    "x-mcp-",
    "sec-",
    "access-control-",
    "x-b3-",
    "x-ksc-",
    "content-",
    "accept",
    "if-",
)
_NAMESPACE = re.compile(
    r"(?:[a-z][a-z0-9-]{0,61}[a-z0-9]|[a-z])(?:\.(?:[a-z][a-z0-9-]{0,61}[a-z0-9]|[a-z]))+"
)
_NAME = re.compile(r"[A-Za-z0-9_](?:[A-Za-z0-9_.-]{0,125}[A-Za-z0-9_])?")
_INPUT = re.compile(r"[a-zA-Z0-9_][a-zA-Z0-9_.:-]{0,127}")


def validate_headers(headers):
    """Canonicalize custom resource headers only. Never process Authorization here."""
    if not isinstance(headers, dict) or len(headers) > 16:
        raise ValueError("MCP_REQUEST_METADATA_INVALID")
    output = {}
    for name, value in headers.items():
        if not isinstance(name, str) or not _HEADER.fullmatch(name):
            raise ValueError("MCP_HEADER_NOT_ALLOWED")
        name = name.lower()
        normalized = name.replace("_", "-")
        if (
            normalized in _RESERVED
            or normalized.startswith(_PREFIX)
            or re.search("cookie|auth|token|secret|password", normalized)
        ):
            raise ValueError("MCP_HEADER_NOT_ALLOWED")
        if name in output:
            raise ValueError("MCP_REQUEST_METADATA_INVALID")
        output[name] = value
    _header_budget(output)
    return output


def _header_budget(headers):
    if len(headers) > 16:
        raise ValueError("MCP_REQUEST_METADATA_INVALID")
    size = 0
    for name, value in headers.items():
        if (
            not isinstance(value, str)
            or not 0 < len(value) <= 1024
            or value.strip() != value
            or not value.isascii()
            or not value.isprintable()
        ):
            raise ValueError("MCP_REQUEST_METADATA_INVALID")
        size += len(name.encode("ascii")) + len(value) + 4
        if size > 8192:
            raise ValueError("MCP_REQUEST_METADATA_INVALID")


def _encode(data):
    encoded = json.dumps(data, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
    if len(encoded.encode()) > 8192:
        raise ValueError
    return encoded


def _check_json(value, depth, budget):
    budget[0] -= 1
    if budget[0] < 0 or depth > 4:
        raise ValueError
    if type(value) is dict:
        for k, v in value.items():
            if type(k) is not str or len(k) > 8192:
                raise ValueError
            _check_json(v, depth + 1, budget)
    elif type(value) is list:
        for v in value:
            _check_json(v, depth + 1, budget)
    elif type(value) is str:
        if len(value) > 8192:
            raise ValueError
    elif type(value) is float:
        if not math.isfinite(value):
            raise ValueError
    elif value is not None and type(value) not in (int, bool):
        raise ValueError


def validated_context(value):
    """Copy only the Server's admitted, JSON-serializable string matrix."""
    if value is None:
        return {}

    def checked(obj, level):
        if not isinstance(obj, dict) or len(obj) > 64:
            raise ValueError("MCP_REQUEST_METADATA_INVALID")
        for key, item in obj.items():
            if not isinstance(key, str) or not _INPUT.fullmatch(key):
                raise ValueError("MCP_REQUEST_METADATA_INVALID")
            if level:
                checked(item, level - 1)
            elif (
                not isinstance(item, str)
                or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", item)
                or item.lower().startswith(("sk-", "ak-"))
            ):
                raise ValueError("MCP_REQUEST_METADATA_INVALID")

    checked(value, 2)
    return json.loads(_encode(value))


@contextmanager
def bind_mcp_context(value):
    snapshot = validated_context(value)
    token = _CONTEXT.set(snapshot)
    try:
        yield
    finally:
        _CONTEXT.reset(token)
        snapshot.clear()


def _error(code="MCP_REQUEST_METADATA_INVALID"):
    from .oauth.client import BrokerError

    return BrokerError(code)


def _admitted_request(connection, tool):
    raw = os.environ.get("KSADK_MCP_REQUEST_POLICY", "{}")
    policy = parse_json(raw).get(connection, {}).get(tool, {})
    if not isinstance(policy, dict) or policy.keys() - {"headers", "namespaces", "required_inputs"}:
        raise ValueError
    if any(
        not isinstance(items, list) or any(type(x) is not str for x in items)
        for items in policy.values()
    ):
        raise ValueError
    inputs = (_CONTEXT.get() or {}).get(connection, {}).get(tool, {})
    if any(key not in inputs for key in policy.get("required_inputs", [])):
        raise ValueError
    return policy, inputs


def call_options(connection, tool, callback, on_mcp_response, on_mcp_body_chunk):
    """Evaluate a trusted mapping outside of model-controlled arguments."""
    options = {}
    if on_mcp_response is not None:
        options["on_mcp_response"] = on_mcp_response
    if on_mcp_body_chunk is not None:
        options["on_mcp_body_chunk"] = on_mcp_body_chunk
    if callback is None:
        return options
    if os.getenv("KSADK_MCP_REQUEST_METADATA") != "1":
        raise _error("MCP_REQUEST_METADATA_UNSUPPORTED")
    try:
        _, inputs = _admitted_request(connection, tool)
        selected = callback(connection, tool, MappingProxyType(dict(inputs)))
        if inspect.iscoroutine(selected):
            selected.close()
        if not isinstance(selected, dict) or selected.keys() - {"request_headers", "request_meta"}:
            raise ValueError
        return {**options, **selected}
    except Exception as error:
        from ._callbacks import _interrupted

        if _interrupted(error):
            raise
        raise _error() from None


def outbound(connection, tool, headers, meta, request_id):
    """Compute a private, immutable-by-ownership copy before claiming a dispatch."""
    if os.environ.get("KSADK_MCP_REQUEST_METADATA") != "1":
        if headers is not None or meta is not None:
            raise _error("MCP_REQUEST_METADATA_UNSUPPORTED")
        return None
    try:
        custom = validate_headers({} if headers is None else headers)
        meta = {} if meta is None else meta
        if not isinstance(meta, dict) or len(meta) > 15 or not request_id:
            raise ValueError
        # Required context also applies to direct calls and integrations
        # without a mapping callback. Check it before claiming a dispatch.
        allowed, _ = _admitted_request(connection, tool)
        if any(
            re.search(r"(?:^|[-_])(?:key|signature|credential|credentials)(?:$|[-_])", name)
            or re.match(r"(?i)(?:bearer |basic |sk-|ak-|eyJ[\w-]+\.[\w-]+\.)", value)
            for name, value in custom.items()
        ):
            raise ValueError("MCP_HEADER_NOT_ALLOWED")
        if custom.keys() - {name.lower() for name in allowed.get("headers", [])}:
            raise ValueError("MCP_HEADER_NOT_ALLOWED")
        budget = [4096]
        for key, value in meta.items():
            ns, _, name = key.partition("/")
            if (
                len(ns) > 253
                or not _NAMESPACE.fullmatch(ns)
                or not _NAME.fullmatch(name)
                or ns not in allowed.get("namespaces", [])
                or ns.startswith(("com.ksyun.ksadk", "io.modelcontextprotocol", "dev.mcp"))
                or {"mcp", "modelcontextprotocol"}.intersection(ns.split("."))
                or name.lower() in {"traceparent", "tracestate", "baggage", "progresstoken"}
            ):
                raise ValueError
            _check_json(value, 0, budget)
        return custom, json.loads(_encode({**meta, REQUEST_META: request_id}))
    except Exception as err:
        if type(err) is ValueError and err.args == ("MCP_HEADER_NOT_ALLOWED",):
            raise _error("MCP_HEADER_NOT_ALLOWED") from None
        raise _error() from None


def check_headers(fields, static):
    if fields is None:
        return
    custom, _ = fields
    if custom.keys() & {name.lower() for name in static}:
        raise _error()
    try:
        validate_headers({**static, **custom})
    except ValueError:
        raise _error() from None


def check_api_key_headers(fields, configured):
    """Budget combined custom headers without changing legacy credential handling."""
    if fields is None:
        return
    combined = dict(fields[0])
    for name, value in (configured or {}).items():
        name = name.lower()
        if name == "x-request-id" or name in combined:
            raise _error()
        if name not in {"authorization", "traceparent", "tracestate", "baggage"}:
            combined[name] = value
    try:
        _header_budget(combined)
    except ValueError:
        raise _error() from None


def preflight(session, fields, static):
    if fields is None:
        return
    check_headers(fields, static)
    try:
        param = inspect.signature(session.call_tool).parameters.get("meta")
        if param and param.kind in (param.KEYWORD_ONLY, param.POSITIONAL_OR_KEYWORD):
            return
    except (TypeError, ValueError):
        pass
    raise _error("MCP_REQUEST_METADATA_UNSUPPORTED")
