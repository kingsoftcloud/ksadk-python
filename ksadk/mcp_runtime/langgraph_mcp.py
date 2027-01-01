"""Unified platform MCP tool loader for LangGraph graphs.

Loads console/platform-injected ``KSADK_MCP_SERVERS`` (both API Key HTTP/SSE
and OAuth MCP servers), applies deterministic cross-MCP tool-name collision
disambiguation and ``[MCP: ...]`` description tags, and merges API Key tools
with ``McpOAuthTools`` so a single ``get_tools(state, tools=...)`` call serves
both model binding and LangGraph ``ToolNode`` execution with replay safety.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import re
from collections.abc import Mapping, Sequence
from typing import Any

from langchain_core.tools import BaseTool, StructuredTool, ToolException

from ksadk._mcp_compat import (
    field,
    httpx_module,
    list_tools_page,
    read_timeout_seconds,
    sse_transport,
    streamable_http,
    tool_input_schema,
)
from ksadk.common.diagnostics import MCP_TOOL_METADATA_KEY
from ksadk.mcp_runtime import MCPServerConfig, load_mcp_server_configs

from ._callbacks import ResponseAttempt
from ._diagnostics import (
    business_failure,
    declared_failure,
    remember_business_result,
    tool_diagnostic,
)
from ._errors import failure_details
from ._metadata import call_options, check_api_key_headers, outbound, preflight
from ._request import configured_request_id, logged_call
from ._wire import Exchange, invoke_tool, session_exchange

_DECL_NAME_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_.-]{0,63}$")


def _safe_declaration_name(name: str, server_id: str | None = None) -> str:
    if _DECL_NAME_RE.match(name):
        return name
    seed = (server_id or name).encode("utf-8")
    return "mcp_" + hashlib.sha256(seed).hexdigest()[:24]


def disambiguate_mcp_tool_name(raw_name: str, server_key: str, seen_names: set[str]) -> str:
    """Return a deterministic unique tool name within 64 chars.

    Preserves ``raw_name`` when unused; otherwise appends ``__<8hex>`` derived
    from ``server_key`` (and ``_2``, ``_3`` if the same server collides again).
    """
    base = str(raw_name or "").strip() or "mcp_tool"
    if base not in seen_names and len(base) <= 64:
        return base
    suffix_hex = hashlib.sha256(str(server_key or base).encode("utf-8")).hexdigest()[:8]
    suffix = f"__{suffix_hex}"
    max_base = max(1, 64 - len(suffix))
    candidate = f"{base[:max_base]}{suffix}"
    counter = 2
    while candidate in seen_names:
        extra = f"_{counter}"
        max_b = max(1, 64 - len(suffix) - len(extra))
        candidate = f"{base[:max_b]}{suffix}{extra}"
        counter += 1
    return candidate


def tag_mcp_description(base_description: str, *, server_label: str, raw_name: str) -> str:
    """Append a uniform ``[MCP: <server_label>]`` tag unless already present."""
    desc = str(base_description or "").strip()
    if "[MCP:" in desc or not server_label:
        return desc or f"MCP Tool {raw_name}"
    tag = f"[MCP: {server_label}]"
    return f"{desc} {tag}" if desc else f"MCP Tool {raw_name} {tag}"


def _display_label(config: MCPServerConfig) -> str:
    name = (config.name or "").strip()
    sid = (config.server_id or "").strip()
    if name and sid and name != sid:
        return f"{name} / {sid}"
    return name or sid or config.url


@contextlib.asynccontextmanager
async def _open_api_key_session(config: MCPServerConfig, *, timeout: float = 30.0):
    from mcp import ClientSession

    configured = config.headers
    exchange = Exchange(configured_headers=configured, streamable=config.transport != "sse")
    headers = dict(configured or {})
    http_mod = httpx_module()
    def make_client(**kwargs):
        client = http_mod.AsyncClient(follow_redirects=False, **kwargs)
        client.event_hooks["request"].append(exchange.request)
        client.event_hooks["response"].append(exchange.response)
        return client

    async with contextlib.AsyncExitStack() as stack:
        if config.transport == "sse":
            # Both supported legacy SSE clients own their HTTP client's lifecycle
            # and supply a separate long read timeout to the factory.
            transport_cm = sse_transport(
                config.url, headers=headers, httpx_client_factory=make_client, timeout=timeout
            )
        else:
            client = await stack.enter_async_context(make_client(headers=headers, timeout=timeout))
            transport_cm = streamable_http(
                config.url, headers=headers, http_client=client, timeout=timeout
            )
        async with transport_cm as (read, write):
            async with ClientSession(
                read,
                write,
                read_timeout_seconds=read_timeout_seconds(timeout),
            ) as session:
                session._ksadk_exchange = exchange
                await session.initialize()
                exchange.ready()
                yield session


def _format_tool_result(result: Any) -> str:
    structured = field(result, "structured_content", "structuredContent", default=None)
    if structured is not None:
        return json.dumps(structured, ensure_ascii=False)
    content = field(result, "content", default=None) or []
    parts: list[str] = []
    for block in content:
        text = getattr(block, "text", None)
        if text is not None:
            parts.append(str(text))
        elif isinstance(block, Mapping) and "text" in block:
            parts.append(str(block["text"]))
        else:
            parts.append(str(block))
    return "\n".join(parts)


async def _list_all_tools(session: Any) -> list[Any]:
    specs: list[Any] = []
    cursor: str | None = None
    seen_cursors: set[str] = set()
    while True:
        page = await list_tools_page(session, cursor=cursor)
        page_tools = field(page, "tools", default=None) or []
        specs.extend(page_tools)
        next_cursor = field(page, "next_cursor", "nextCursor", default=None)
        if not next_cursor:
            break
        if next_cursor in seen_cursors:
            raise RuntimeError("MCP catalog pagination repeated")
        seen_cursors.add(next_cursor)
        cursor = next_cursor
    return specs


async def discover_api_key_mcp_tools(
    configs: Sequence[MCPServerConfig],
    *,
    seen_names: set[str] | None = None,
    timeout: float = 30.0,
    request_metadata=None,
    on_mcp_response=None,
    on_mcp_body_chunk=None,
) -> tuple[list[BaseTool], list[dict[str, Any]], list[str]]:
    """Discover tools from API Key / no-auth MCP servers (HTTP & SSE).

    Returns ``(tools, summary_entries, warnings)``. One unreachable server does
    not block tools from other servers; it is recorded in ``warnings`` and
    marked ``unavailable=True`` in ``summary_entries``.
    """
    used = set(seen_names or ())
    tools: list[BaseTool] = []
    summary: list[dict[str, Any]] = []
    warnings: list[str] = []

    for cfg in configs:
        if cfg.auth_mode == "oauth":
            continue
        label = _display_label(cfg)
        server_key = cfg.server_id or cfg.name or cfg.url
        call = None
        try:
            with logged_call(
                cfg.name,
                "tools.list",
                request_id=configured_request_id(cfg.headers),
                headers=cfg.headers,
            ) as call:
                async with _open_api_key_session(cfg, timeout=timeout) as session:
                    specs = await _list_all_tools(session)
        except Exception:
            # This warning also enters the model's system prompt. Only reuse the
            # projection made while the configured header values were protected.
            diagnostic = call.diagnostic if call else None
            message = diagnostic["message"] if diagnostic else "MCP discovery failed"
            suffix = f" | RequestId: {call.request_id}" if call else ""
            warnings.append(f"MCP {label} 当前不可用：{message[:240]}{suffix}")
            summary.append(
                {
                    "id": cfg.server_id or cfg.name,
                    "label": cfg.name or cfg.server_id or cfg.url,
                    "auth_mode": "api_key" if cfg.headers else "none",
                    "transport": cfg.transport,
                    "tool_names": [],
                    "unavailable": True,
                }
            )
            continue

        exposed_names: list[str] = []
        allowed = set(cfg.tool_filter) if cfg.tool_filter else None
        for spec in specs:
            raw_name = str(field(spec, "name", default="") or "").strip()
            if not raw_name:
                continue
            if allowed is not None and raw_name not in allowed:
                continue
            prefixed = f"{cfg.tool_name_prefix}_{raw_name}" if cfg.tool_name_prefix else raw_name
            exposed_name = disambiguate_mcp_tool_name(prefixed, server_key, used)
            used.add(exposed_name)
            exposed_names.append(exposed_name)

            raw_desc = str(field(spec, "description", default="") or "")
            description = tag_mcp_description(raw_desc, server_label=label, raw_name=raw_name)
            schema = tool_input_schema(spec) or {"type": "object", "properties": {}}

            async def _invoke(
                _cfg: MCPServerConfig = cfg,
                _raw_name: str = raw_name,
                _timeout: float = timeout,
                /,  # Provider arguments must never override the bound connection or tool.
                **arguments: Any,
            ) -> str:
                with logged_call(
                    _cfg.name,
                    _raw_name,
                    request_id=configured_request_id(_cfg.headers),
                    arguments=arguments,
                    headers=_cfg.headers,
                ) as call:
                    exchange = seen = None
                    selected = call_options(_cfg.name, _raw_name, request_metadata, None, None)
                    fields = outbound(_cfg.name, _raw_name, selected.get("request_headers"),
                                      selected.get("request_meta"), call.request_id)
                    check_api_key_headers(fields, _cfg.headers)
                    try:
                        async with _open_api_key_session(_cfg, timeout=_timeout) as call_session:
                            exchange = session_exchange(call_session)
                            if fields is not None and exchange is None:
                                from .oauth.client import BrokerError
                                raise BrokerError("MCP_REQUEST_METADATA_UNSUPPORTED")
                            preflight(call_session, fields, {})
                            if exchange:
                                exchange.begin(_raw_name, fields=fields)
                            call.attempt = 1
                            if on_mcp_response is not None or on_mcp_body_chunk is not None:
                                seen = ResponseAttempt(
                                    exchange, request_id=call.request_id, attempt=1,
                                    on_mcp_response=on_mcp_response,
                                    on_mcp_body_chunk=on_mcp_body_chunk,
                                )
                            res = await invoke_tool(call_session, _raw_name, arguments)
                            call.http_status = exchange.status if exchange else None
                    except Exception as exc:
                        details = failure_details(
                            exc,
                            exchange.status if exchange else None,
                            exchange.evidence if exchange else None,
                        )
                        call.diagnostic = details.get("diagnostic")
                        call.http_status = details.get("http_status")
                        call.rpc_code = details.get("rpc_code")
                        call.reason = details["reason"]
                        if seen:
                            await seen.deliver()
                        # handle_tool_error=True consumes ToolException. Preserve
                        # protocol/transport errors and their original except* tree.
                        raise
                    else:
                        protocol_error = field(res, "is_error", "isError", default=False)
                        structured = field(res, "structured_content", "structuredContent")
                        bound = exchange.take_bound_result() if exchange else None
                        marked = seen and await seen.deliver(res)
                        if not protocol_error and not (
                            marked or declared_failure(bound) or business_failure(structured)
                        ):
                            return _format_tool_result(res)
                        result = bound or {
                            "_meta": field(res, "meta", "_meta"),
                            "structuredContent": structured,
                            "content": [
                                {"text": field(part, "text")} if not isinstance(part, str) else part
                                for part in (field(res, "content") or [])[:17]
                            ],
                        }
                        call.diagnostic = tool_diagnostic(result, is_error=bool(protocol_error))
                        if not protocol_error:
                            call.reason = "BUSINESS_ERROR"
                            call.tool_error = call.diagnostic["message"]
                            output = _format_tool_result(res)
                            remember_business_result(output)
                            return output
                        call.tool_error = (
                            f"MCP tool {_raw_name} failed: {call.diagnostic['message']}"
                        )
                        if code := call.diagnostic.get("tool_error_code"):
                            call.tool_error += f" | ToolErrorCode: {code}"
                raise ToolException(f"{call.tool_error} | RequestId: {call.request_id}")

            tool = StructuredTool.from_function(
                coroutine=_invoke,
                name=exposed_name,
                description=description,
                args_schema=schema,
                handle_tool_error=True,
                metadata={MCP_TOOL_METADATA_KEY: True},
            )
            tools.append(tool)

        summary.append(
            {
                "id": cfg.server_id or cfg.name,
                "label": cfg.name or cfg.server_id or cfg.url,
                "auth_mode": "api_key" if cfg.headers else "none",
                "transport": cfg.transport,
                "tool_names": exposed_names,
                "unavailable": False,
            }
        )

    return tools, summary, warnings


def _oauth_server_options(cfg: MCPServerConfig) -> tuple[str, dict[str, Any]]:
    decl_name = cfg.declaration_name or _safe_declaration_name(cfg.name, cfg.server_id)
    oauth_cfg = dict(cfg.oauth or {})
    label = cfg.description or cfg.name or decl_name
    opts: dict[str, Any] = {
        "url": cfg.url,
        "description": label,
        "scopes": list(oauth_cfg.get("scopes") or ["ksc/mcpserver"]),
    }
    if oauth_cfg.get("client_id"):
        opts["client_id"] = str(oauth_cfg["client_id"])
    if oauth_cfg.get("token_endpoint_auth_method"):
        opts["token_endpoint_auth_method"] = str(oauth_cfg["token_endpoint_auth_method"])
    if oauth_cfg.get("client_secret_env"):
        opts["client_secret_env"] = str(oauth_cfg["client_secret_env"])
    if oauth_cfg.get("client_ref"):
        opts["client_ref"] = str(oauth_cfg["client_ref"])
    if cfg.tool_filter:
        opts["tool_filter"] = list(cfg.tool_filter)
    for key in ("resource_headers", "resource_headers_env"):
        if value := getattr(cfg, key, None):
            opts[key] = dict(value)
    if cfg.tool_policies:
        opts["tool_policies"] = dict(cfg.tool_policies)
    return decl_name, opts


class PlatformMcpTools:
    """Unified platform MCP helper for LangGraph graphs (API Key HTTP/SSE + OAuth)."""

    def __init__(
        self,
        *,
        api_key_configs: Sequence[MCPServerConfig] = (),
        oauth_servers: Mapping[str, Any] | Sequence[str] | None = None,
        oauth_display_names: Mapping[str, str] | None = None,
        read_only_tools: Mapping[str, Sequence[str]] | None = None,
        execution_policies: Mapping[str, Mapping[str, Any]] | None = None,
        discovery_tools: bool = True,
        timeout: float = 30.0,
        request_metadata=None,
        on_mcp_response=None,
        on_mcp_body_chunk=None,
    ):
        from ksadk.mcp_runtime.oauth.tools import McpOAuthTools

        self.api_key_configs = tuple(api_key_configs)
        self.oauth_display_names = dict(oauth_display_names or {})
        self.timeout = float(timeout)
        self._hooks = {k: v for k, v in {
            "request_metadata": request_metadata, "on_mcp_response": on_mcp_response,
            "on_mcp_body_chunk": on_mcp_body_chunk}.items() if v is not None}
        self.oauth = (
            McpOAuthTools(
                oauth_servers,
                **self._hooks,
                read_only_tools=read_only_tools,
                execution_policies=execution_policies,
                discovery_tools=discovery_tools,
            )
            if oauth_servers
            else None
        )
        self._cached_api_key_tools: list[BaseTool] | None = None
        self._cached_reserved_names: frozenset[str] | None = None
        self._api_key_summary: list[dict[str, Any]] = []
        self._warnings: list[str] = []

    @classmethod
    def from_env(
        cls,
        raw_value: str | None = None,
        *,
        extra_oauth_servers: Mapping[str, Any] | Sequence[str] | None = None,
        read_only_tools: Mapping[str, Sequence[str]] | None = None,
        execution_policies: Mapping[str, Mapping[str, Any]] | None = None,
        discovery_tools: bool = True,
        timeout: float = 30.0,
        request_metadata=None,
        on_mcp_response=None,
        on_mcp_body_chunk=None,
    ) -> PlatformMcpTools:
        configs = load_mcp_server_configs(raw_value)
        api_key_configs = [cfg for cfg in configs if cfg.auth_mode != "oauth"]
        oauth_configs = [cfg for cfg in configs if cfg.auth_mode == "oauth"]

        merged_oauth: dict[str, Any] = {}
        oauth_display: dict[str, str] = {}
        for cfg in oauth_configs:
            decl_name, opts = _oauth_server_options(cfg)
            merged_oauth[decl_name] = opts
            oauth_display[decl_name] = cfg.name or decl_name

        if isinstance(extra_oauth_servers, Mapping):
            for name, value in extra_oauth_servers.items():
                merged_oauth[name] = value
                oauth_display.setdefault(name, name)
        elif isinstance(extra_oauth_servers, Sequence) and not isinstance(extra_oauth_servers, str):
            for name in extra_oauth_servers:
                merged_oauth.setdefault(name, "")
                oauth_display.setdefault(name, name)

        return cls(
            request_metadata=request_metadata,
            on_mcp_response=on_mcp_response,
            on_mcp_body_chunk=on_mcp_body_chunk,
            api_key_configs=api_key_configs,
            oauth_servers=merged_oauth or None,
            oauth_display_names=oauth_display,
            read_only_tools=read_only_tools,
            execution_policies=execution_policies,
            discovery_tools=discovery_tools,
            timeout=timeout,
        )

    @property
    def warnings(self) -> list[str]:
        return list(self._warnings)

    async def discover_api_key_tools(
        self,
        *,
        refresh: bool = False,
        reserved_names: set[str] | None = None,
    ) -> list[BaseTool]:
        if not self.api_key_configs:
            self._cached_api_key_tools = []
            self._cached_reserved_names = frozenset()
            self._api_key_summary = []
            self._warnings = []
            return []
        reserved = set(reserved_names or ())
        if self.oauth is not None:
            reserved.update(self.oauth.connectors.keys())
        reserved_key = frozenset(reserved)
        if (
            self._cached_api_key_tools is not None
            and not refresh
            and not self._warnings
            and self._cached_reserved_names == reserved_key
        ):
            return list(self._cached_api_key_tools)
        tools, summary, warnings = await discover_api_key_mcp_tools(
            self.api_key_configs,
            seen_names=reserved,
            timeout=self.timeout,
            **self._hooks,
        )
        # Only lock in process-wide cache when all configured servers succeeded;
        # partial failures stay retryable on the next turn so transient outages self-heal.
        if warnings:
            self._cached_api_key_tools = None
            self._cached_reserved_names = None
        else:
            self._cached_api_key_tools = tools
            self._cached_reserved_names = reserved_key
        self._api_key_summary = summary
        self._warnings = warnings
        return list(tools)

    async def get_tools(self, state: Any = None, *, tools: Sequence[BaseTool] = ()) -> list[BaseTool]:
        """Return replay-safe tools combining user tools, API Key MCPs, and OAuth MCPs."""
        user_tools = list(tools)
        reserved = {t.name for t in user_tools}
        api_key_tools = await self.discover_api_key_tools(reserved_names=reserved)
        combined = [*user_tools, *api_key_tools]
        if self.oauth is not None:
            return await self.oauth.get_tools(state, tools=combined)
        if state is not None and combined:
            from ksadk.mcp_runtime.oauth._durable_tools import durable_tools

            return durable_tools(combined, state)
        return combined

    def inventory_prompt(self) -> str:
        """Build a concise ``Bound MCP servers (N total)`` system prompt section."""
        lines: list[str] = []
        if self._api_key_summary:
            for item in self._api_key_summary:
                label = item["label"]
                sid = item["id"]
                display = f"{label} ({sid})" if sid and label != sid else (label or sid)
                auth_label = "API Key" if item["auth_mode"] == "api_key" else "No Auth"
                if item.get("unavailable"):
                    tools_text = "currently unavailable"
                elif item.get("tool_names"):
                    tools_text = "tools: " + ", ".join(item["tool_names"])
                else:
                    tools_text = "no tools exposed"
                lines.append(f"- {display} [{auth_label}]: {tools_text}")
        else:
            for cfg in self.api_key_configs:
                display = _display_label(cfg)
                auth_label = "API Key" if cfg.headers else "No Auth"
                lines.append(f"- {display} [{auth_label}]: lazy-discovered")

        if self.oauth is not None:
            connector_by_server = {conn: alias for alias, conn in self.oauth.connectors.items()}
            for conn_name, desc in self.oauth.servers.items():
                label = self.oauth_display_names.get(conn_name) or desc or conn_name
                display = f"{label} ({conn_name})" if label != conn_name else conn_name
                connector = connector_by_server.get(conn_name)
                tools_text = f"connector tool: {connector}" if connector else "OAuth MCP connection"
                lines.append(f"- {display} [OAuth]: {tools_text}")

        if not lines:
            return ""
        parts = [
            f"Bound MCP servers ({len(lines)} total):",
            *lines,
            "All tools listed above belong to their respective MCP servers "
            "(API Key MCP tools are exposed directly with a [MCP: ...] tag; "
            "OAuth MCP servers are discovered on demand via their connector tools).",
        ]
        if self._warnings:
            parts.extend(["", *self._warnings])
        return "\n".join(parts)

    def reset(self, state: Any) -> dict[str, Any]:
        if self.oauth is not None:
            return self.oauth.reset(state)
        return {"mcp_catalogs": {}, "mcp_stop": False}

    def stop(self, state: Any) -> dict[str, Any]:
        if self.oauth is not None:
            return self.oauth.stop(state)
        return {"messages": []}

    def owns(self, call: Any, state: Any) -> bool:
        return bool(self.oauth is not None and self.oauth.owns(call, state))


def load_langgraph_mcp_tools_from_env(
    raw_value: str | None = None,
    *,
    extra_oauth_servers: Mapping[str, Any] | Sequence[str] | None = None,
    read_only_tools: Mapping[str, Sequence[str]] | None = None,
    execution_policies: Mapping[str, Mapping[str, Any]] | None = None,
    discovery_tools: bool = True,
    timeout: float = 30.0,
    request_metadata=None,
    on_mcp_response=None,
    on_mcp_body_chunk=None,
) -> PlatformMcpTools:
    """Load platform-injected ``KSADK_MCP_SERVERS`` for LangGraph."""
    return PlatformMcpTools.from_env(
        raw_value,
        request_metadata=request_metadata,
        on_mcp_response=on_mcp_response,
        on_mcp_body_chunk=on_mcp_body_chunk,
        extra_oauth_servers=extra_oauth_servers,
        read_only_tools=read_only_tools,
        execution_policies=execution_policies,
        discovery_tools=discovery_tools,
        timeout=timeout,
    )


__all__ = [
    "PlatformMcpTools",
    "disambiguate_mcp_tool_name",
    "discover_api_key_mcp_tools",
    "load_langgraph_mcp_tools_from_env",
    "tag_mcp_description",
]
