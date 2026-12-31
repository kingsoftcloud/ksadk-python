from __future__ import annotations

import inspect
import json
import os
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Coroutine, Sequence, cast
from urllib.parse import unquote, urlparse

import httpx

from ._request import current_mcp_request_id as current_mcp_request_id
from ._request import mcp_request_context as mcp_request_context

if TYPE_CHECKING:
    from ksadk.compat.adk_compat import (
        CheckableMcpHttpClientFactory,
        McpToolset,
        StreamableHTTPConnectionParams as StreamableHTTPConnectionParams,
    )

MCP_TOOLSET_KEY_ATTR = "_ksadk_mcp_toolset_key"


@dataclass(frozen=True)
class MCPServerConfig:
    name: str
    url: str = field(repr=False)
    api_key: str | None = field(default=None, repr=False)
    tool_filter: tuple[str, ...] = ()
    tool_name_prefix: str | None = None
    auth_mode: str | None = None
    oauth_config_id: str | None = None
    oauth: dict | None = field(default=None, repr=False)
    tool_policies: dict = field(default_factory=dict)
    transport: str = "streamable-http"
    custom_headers: dict[str, str] = field(default_factory=dict, repr=False)
    server_id: str | None = None
    declaration_name: str | None = None
    description: str | None = None
    resource_headers: dict[str, str] = field(default_factory=dict, repr=False)
    resource_headers_env: dict[str, str] = field(default_factory=dict, repr=False)

    def __post_init__(self):
        normalized_transport = _normalize_transport(self.transport)
        if normalized_transport != self.transport:
            object.__setattr__(self, "transport", normalized_transport)
        if self.resource_headers != {} or self.resource_headers_env != {}:
            from .oauth.resource_headers import canonical_headers

            if self.auth_mode != "oauth":
                raise ValueError("Resource headers require OAuth")
            fields = canonical_headers(self.resource_headers, self.resource_headers_env)
            for key in ("resource_headers", "resource_headers_env"):
                object.__setattr__(self, key, fields.get(key, {}))
        if self.auth_mode == "oauth":
            if self.api_key or not (self.oauth_config_id or self.oauth):
                raise ValueError("OAuth requires a declaration or oauth_config_id, without api_key")
            if self.oauth:
                from .oauth.declarations import McpServerDeclaration

                decl_name = self.declaration_name or self.name
                McpServerDeclaration.model_validate({"name": decl_name, "url": self.url,
                    "auth_mode": "oauth", "oauth": self.oauth,
                    "tool_filter": list(self.tool_filter), "tool_policies": self.tool_policies})

    @property
    def dedupe_key(self) -> str:
        return f"{self.url}|{self.transport}|{self.tool_name_prefix or ''}"

    @property
    def headers(self) -> dict[str, str] | None:
        merged = {str(k): str(v) for k, v in (self.custom_headers or {}).items() if str(k).strip()}
        if self.api_key and not any(k.lower() == "authorization" for k in merged):
            merged["Authorization"] = f"Bearer {self.api_key}"
        return merged or None


def mcp_tools_enabled() -> bool:
    value = os.environ.get("KSADK_ENABLE_MCP_TOOLS", "1").strip().lower()
    return value not in {"0", "false", "no", "off"}


def load_mcp_server_configs(raw_value: str | None = None) -> list[MCPServerConfig]:
    raw = raw_value if raw_value is not None else os.environ.get("KSADK_MCP_SERVERS", "")
    raw = raw.strip()
    if not raw:
        return []

    try:
        payload = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise ValueError("KSADK_MCP_SERVERS must be a valid JSON array") from exc

    if not isinstance(payload, list):
        raise ValueError("KSADK_MCP_SERVERS must be a JSON array")

    return [_parse_server_config(item, index) for index, item in enumerate(payload)]


def build_connection_params(
    config: MCPServerConfig,
    *,
    httpx_client_factory: CheckableMcpHttpClientFactory | None = None,
) -> Any:
    if config.auth_mode == "oauth":
        raise ValueError("OAuth MCP requires the explicit LangGraph call_mcp_tool helper")
    from ._adk import _RedactedSseConnectionParams, _RedactedStreamableHTTPConnectionParams

    if config.transport == "sse":
        if _RedactedSseConnectionParams is None:
            raise RuntimeError("Installed google-adk does not provide SseConnectionParams")
        return _RedactedSseConnectionParams(url=config.url, headers=config.headers)

    kwargs: dict[str, Any] = {"url": config.url, "headers": config.headers}
    kwargs["httpx_client_factory"] = httpx_client_factory or _default_httpx_client_factory(
        config.url
    )
    return _RedactedStreamableHTTPConnectionParams(**kwargs)


def build_mcp_toolset(
    config: MCPServerConfig,
    *,
    httpx_client_factory: CheckableMcpHttpClientFactory | None = None,
) -> McpToolset:
    from ksadk.compat.adk_compat import McpToolset

    toolset = McpToolset(
        connection_params=build_connection_params(
            config,
            httpx_client_factory=httpx_client_factory,
        ),
        tool_filter=list(config.tool_filter) or None,
        tool_name_prefix=config.tool_name_prefix,
    )
    setattr(toolset, MCP_TOOLSET_KEY_ATTR, config.dedupe_key)
    setattr(toolset, "_ksadk_mcp_server_name", config.name)
    return toolset


def load_mcp_toolsets_from_env() -> list[McpToolset]:
    # OAuth descriptors are lazy: startup discovery must not ask for consent.
    return [build_mcp_toolset(config) for config in load_mcp_server_configs() if config.auth_mode != "oauth"]


def register_mcp_toolset_descriptors(toolset: Any) -> list[str]:
    """Best-effort registration of MCP tool descriptors for ksadk tool_search.

    Execution stays with the MCP runtime/toolset. This only makes the tools
    discoverable in ksadk's unified tool catalog.
    """

    try:
        from ksadk.toolsets import register_external_tools
    except Exception:
        return []

    tools = _mcp_toolset_tools_sync(toolset)
    if not tools:
        return []
    server_name = str(getattr(toolset, "_ksadk_mcp_server_name", "") or "mcp").strip() or "mcp"
    return register_external_tools(
        tools,
        group=f"mcp:{server_name}",
        boundary="ksadk_managed_mcp_tool",
        risk_level="medium",
        enabled=True,
    )


def _default_httpx_client_factory(url: str) -> CheckableMcpHttpClientFactory:
    hostname = (urlparse(url).hostname or "").lower()
    trust_env = hostname not in {"localhost", "127.0.0.1", "::1"}

    def _factory(headers=None, timeout=None, auth=None):
        return httpx.AsyncClient(
            headers=headers,
            timeout=timeout,
            auth=auth,
            follow_redirects=True,
            trust_env=trust_env,
        )

    return _factory


def _mcp_toolset_tools_sync(toolset: Any) -> list[Any]:
    get_tools = getattr(toolset, "get_tools_with_prefix", None)
    if not callable(get_tools):
        return []
    try:
        result = get_tools()
    except Exception:
        return []
    if inspect.isawaitable(result):
        try:
            import asyncio

            try:
                asyncio.get_running_loop()
            except RuntimeError:
                result = asyncio.run(cast(Coroutine[Any, Any, Any], result))
            else:
                close = getattr(result, "close", None)
                if callable(close):
                    close()
                return []
        except Exception:
            return []
    if isinstance(result, Sequence) and not isinstance(result, (str, bytes, bytearray)):
        return list(result)
    return []


def _normalize_transport(value: Any) -> str:
    raw = str(value or "").strip().lower().replace("_", "-")
    if raw == "sse":
        return "sse"
    if raw in {"", "http", "streamable-http"}:
        return "streamable-http"
    raise ValueError(f"Unsupported MCP transport: {value!r}")


def _parse_headers(value: Any, field_name: str) -> dict[str, str]:
    if value is None:
        return {}
    if not isinstance(value, Mapping):
        raise ValueError(f"{field_name} must be an object")
    parsed: dict[str, str] = {}
    for k, v in value.items():
        if not isinstance(k, str) or not k.strip() or not isinstance(v, str):
            raise ValueError(f"{field_name} entries must map non-empty string keys to string values")
        parsed[k.strip()] = v
    return parsed


def _parse_server_config(item: Any, index: int) -> MCPServerConfig:
    if not isinstance(item, dict):
        raise ValueError(f"KSADK_MCP_SERVERS[{index}] must be an object")

    name = _require_non_empty_string(item.get("name"), f"KSADK_MCP_SERVERS[{index}].name")
    transport = _normalize_transport(item.get("transport") or item.get("type"))
    url = _validate_mcp_url(
        _require_non_empty_string(item.get("url"), f"KSADK_MCP_SERVERS[{index}].url"),
        transport=transport,
    )
    api_key = _optional_string(item.get("api_key"))
    custom_headers = _parse_headers(item.get("headers"), f"KSADK_MCP_SERVERS[{index}].headers")
    tool_filter = tuple(
        _string_list(
            item.get("tool_filter"),
            f"KSADK_MCP_SERVERS[{index}].tool_filter",
        )
    )
    tool_name_prefix = _optional_string(item.get("tool_name_prefix"))

    return MCPServerConfig(
        name=name,
        url=url,
        api_key=api_key,
        tool_filter=tool_filter,
        tool_name_prefix=tool_name_prefix,
        auth_mode="oauth" if item.get("auth_mode") == "oauth" else None,
        oauth_config_id=_optional_string(item.get("oauth_config_id")),
        oauth=item.get("oauth"),
        tool_policies=item.get("tool_policies") or {},
        transport=transport,
        custom_headers=custom_headers,
        server_id=_optional_string(item.get("id")),
        declaration_name=_optional_string(item.get("declaration_name")),
        description=_optional_string(item.get("description")),
        resource_headers=item.get("resource_headers", {}),
        resource_headers_env=item.get("resource_headers_env", {}),
    )


def _require_non_empty_string(value: Any, field_name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{field_name} must be a non-empty string")
    return value.strip()


def _optional_string(value: Any) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError("Optional MCP config fields must be strings")
    stripped = value.strip()
    return stripped or None


def _string_list(value: Any, field_name: str) -> Sequence[str]:
    if value is None:
        return ()
    if not isinstance(value, list) or any(
        not isinstance(item, str) or not item.strip() for item in value
    ):
        raise ValueError(f"{field_name} must be a list of non-empty strings")
    return [item.strip() for item in value]


def _validate_mcp_url(url: str, *, transport: str = "streamable-http") -> str:
    parsed = urlparse(url)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        raise ValueError("MCP server url must be an absolute http(s) URL")
    path = parsed.path or ""
    if ".." in path.split("/") or ".." in unquote(path).split("/"):
        raise ValueError("MCP server url must not contain '..' path segments")
    has_mcp_path = path.endswith("/mcp") or bool(re.match(r"^/mcp(?:$|/|-stream(?:$|/))", path))
    has_sse_path = transport == "sse" and (path == "/sse" or path.endswith("/mcp/sse"))
    if not has_mcp_path and not has_sse_path:
        raise ValueError("MCP server url must point to a /mcp endpoint")
    return url


def load_langgraph_mcp_tools_from_env(*args: Any, **kwargs: Any):
    from .langgraph_mcp import load_langgraph_mcp_tools_from_env as _load

    return _load(*args, **kwargs)


__all__ = [
    "MCPServerConfig",
    "MCP_TOOLSET_KEY_ATTR",
    "build_connection_params",
    "build_mcp_toolset",
    "load_langgraph_mcp_tools_from_env",
    "load_mcp_server_configs",
    "load_mcp_toolsets_from_env",
    "mcp_tools_enabled",
    "register_mcp_toolset_descriptors",
]
