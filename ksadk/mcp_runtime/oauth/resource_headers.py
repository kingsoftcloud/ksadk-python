"""Static MCP resource descriptors. Neither Broker nor graph receives resolved secrets."""

from __future__ import annotations

import os
import re

from .._diagnostics import parse_json, remember_bearer
from .._metadata import validate_headers
from .client import BrokerError

_ENV = re.compile(r"[A-Za-z_][A-Za-z0-9_]{0,127}")


def canonical_headers(literals, references) -> dict[str, dict[str, str]]:
    """Keep absent descriptors out of the original declaration digest."""
    static = validate_headers(literals)
    refs = validate_headers(references)
    if static.keys() & refs.keys():
        raise ValueError("MCP_REQUEST_METADATA_INVALID")
    if any(
        re.search(r"(?:^|[-_])(?:key|signature|credential|credentials)(?:$|[-_])", name)
        or re.match(r"(?i)(?:bearer |basic |sk-|ak-|eyJ[\w-]+\.[\w-]+\.)", value)
        for name, value in static.items()
    ):
        raise ValueError("MCP_HEADER_NOT_ALLOWED")
    if any(
        not _ENV.fullmatch(env) or env == "KSADK_MCP_RESOURCE_HEADER_BINDINGS"
        for env in refs.values()
    ):
        raise ValueError("MCP_HEADER_NOT_ALLOWED")
    validate_headers({**static, **refs})
    result = {}
    if static:
        result["resource_headers"] = static
    if refs:
        result["resource_headers_env"] = refs
    return result


def _bindings(resource):
    from ksadk import _MCP_RESOURCE_HEADER_BINDINGS

    try:
        data = parse_json(_MCP_RESOURCE_HEADER_BINDINGS)
        allowed = data.get(resource, {})
        return canonical_headers({}, allowed).get("resource_headers_env", {})
    except (AttributeError, ValueError, TypeError, RecursionError):
        raise BrokerError("MCP_HEADER_NOT_ALLOWED") from None


def resolve_resource_headers(credential) -> dict[str, str]:
    """Validate a frozen credential and resolve only exact runtime-authorized references."""
    try:
        descriptor = canonical_headers(
            credential.get("resource_headers", {}), credential.get("resource_headers_env", {})
        )
        headers = descriptor.get("resource_headers", {})
        references = descriptor.get("resource_headers_env")
        if not references:
            return headers
        allowed = _bindings(credential.get("resource"))
        if any(allowed.get(name) != key for name, key in references.items()):
            raise BrokerError("MCP_HEADER_NOT_ALLOWED")
        for name, key in references.items():
            value = os.getenv(key)
            if not value:
                raise BrokerError("MCP_HEADER_ENV_MISSING")
            remember_bearer(value)
            headers[name] = value
        return validate_headers(headers)
    except ValueError as exc:
        code = (
            "MCP_HEADER_NOT_ALLOWED"
            if str(exc) == "MCP_HEADER_NOT_ALLOWED"
            else "MCP_REQUEST_METADATA_INVALID"
        )
        raise BrokerError(code) from None
