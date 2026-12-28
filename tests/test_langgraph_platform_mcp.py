from __future__ import annotations

import contextlib
import json
from types import SimpleNamespace

import pytest
from langchain_core.messages import AIMessage, HumanMessage

from ksadk.mcp_runtime import MCPServerConfig, load_mcp_server_configs
from ksadk.mcp_runtime.langgraph_mcp import (
    PlatformMcpTools,
    disambiguate_mcp_tool_name,
    discover_api_key_mcp_tools,
)
from ksadk.mcp_runtime.oauth import McpOAuthTools, create_mcp_agent


def test_load_mcp_server_configs_supports_sse_stream_paths_custom_headers_and_chinese_oauth():
    payload = [
        {
            "id": "srv-stream",
            "name": "existing-MCP-1207-stream",
            "url": "https://existing-mcp-1207-stream.aipro.ksyun.com/mcp-stream/message",
            "transport": "streamable-http",
            "api_key": "ak-1",
            "headers": {"X-API-Key": "ak-1", "X-Env": "pre"},
        },
        {
            "id": "srv-sse",
            "name": "existing-MCP-1207-SSE",
            "url": "https://existing-mcp-1207.aipro.ksyun.com/mcp/sse",
            "transport": "sse",
            "api_key": "ak-2",
        },
        {
            "id": "d8305766-28b7-4e96-acaa-0144c1cf9858",
            "name": "金山云OpenAPI MCP Server",
            "declaration_name": "mcp_f784d8a0121fff300df763e2",
            "description": "金山云OpenAPI MCP Server，覆盖全产品线",
            "url": "https://ksc-mcp.aipro.ksyun.com/mcp",
            "transport": "streamable-http",
            "auth_mode": "oauth",
            "oauth": {"scopes": ["ksc/mcpserver"], "client_id": "", "token_endpoint_auth_method": "none"},
        },
    ]
    configs = load_mcp_server_configs(json.dumps(payload, ensure_ascii=False))
    assert len(configs) == 3

    assert configs[0].transport == "streamable-http"
    assert configs[0].headers == {"X-API-Key": "ak-1", "X-Env": "pre", "Authorization": "Bearer ak-1"}
    assert configs[1].transport == "sse"
    assert configs[1].headers == {"Authorization": "Bearer ak-2"}
    assert configs[2].auth_mode == "oauth"
    assert configs[2].declaration_name == "mcp_f784d8a0121fff300df763e2"
    assert configs[2].description == "金山云OpenAPI MCP Server，覆盖全产品线"


def test_disambiguate_mcp_tool_name_deterministic_and_bounded():
    seen: set[str] = set()
    first = disambiguate_mcp_tool_name("get_current_weather", "srv-1", seen)
    assert first == "get_current_weather"
    seen.add(first)

    second = disambiguate_mcp_tool_name("get_current_weather", "srv-2", seen)
    assert second.startswith("get_current_weather__")
    assert len(second) <= 64
    seen.add(second)

    third = disambiguate_mcp_tool_name("get_current_weather", "srv-2", seen)
    assert third == f"{second}_2"
    assert len(third) <= 64

    long_name = "x" * 70
    disambiguated = disambiguate_mcp_tool_name(long_name, "srv-3", {long_name})
    assert len(disambiguated) <= 64


@pytest.mark.asyncio
async def test_discover_api_key_tools_disambiguates_tags_routes_original_name_and_degrades(monkeypatch):
    calls: list[tuple[str, str, dict]] = []

    @contextlib.asynccontextmanager
    async def fake_open(cfg: MCPServerConfig, *, timeout: float = 30.0):
        if cfg.server_id == "srv-down":
            raise RuntimeError("upstream connection refused")

        class _FakeSession:
            async def list_tools(self, cursor=None, params=None):
                return SimpleNamespace(
                    tools=[
                        SimpleNamespace(
                            name="get_current_weather",
                            description="Get weather",
                            input_schema={"type": "object", "properties": {"city": {"type": "string"}}},
                        )
                    ],
                    next_cursor=None,
                )

            async def call_tool(self, name, arguments):
                calls.append((cfg.server_id or cfg.name, name, dict(arguments or {})))
                return SimpleNamespace(
                    is_error=False,
                    structured_content=None,
                    content=[SimpleNamespace(text=f"{cfg.server_id}:{name}:{arguments.get('city')}")],
                )

        yield _FakeSession()

    monkeypatch.setattr("ksadk.mcp_runtime.langgraph_mcp._open_api_key_session", fake_open)

    cfgs = [
        MCPServerConfig(
            name="weather-http",
            server_id="srv-http",
            url="https://w1.example.com/mcp-stream/message",
            api_key="k1",
            transport="streamable-http",
        ),
        MCPServerConfig(
            name="weather-sse",
            server_id="srv-sse",
            url="https://w2.example.com/mcp/sse",
            api_key="k2",
            transport="sse",
        ),
        MCPServerConfig(
            name="broken-mcp",
            server_id="srv-down",
            url="https://down.example.com/mcp",
            api_key="k3",
            transport="streamable-http",
        ),
    ]

    tools, summary, warnings = await discover_api_key_mcp_tools(cfgs)
    assert len(tools) == 2
    assert len(warnings) == 1
    assert "broken-mcp" in warnings[0]
    assert summary[2]["unavailable"] is True

    # Both tools carry [MCP: ...] attribution; second is disambiguated
    assert tools[0].name == "get_current_weather"
    assert "[MCP: weather-http / srv-http]" in tools[0].description
    assert tools[1].name.startswith("get_current_weather__")
    assert "[MCP: weather-sse / srv-sse]" in tools[1].description

    # Invoking the disambiguated tool sends the original upstream name
    out0 = await tools[0].ainvoke({"city": "Beijing"})
    out1 = await tools[1].ainvoke({"city": "Shanghai"})
    assert out0 == "srv-http:get_current_weather:Beijing"
    assert out1 == "srv-sse:get_current_weather:Shanghai"
    assert calls == [
        ("srv-http", "get_current_weather", {"city": "Beijing"}),
        ("srv-sse", "get_current_weather", {"city": "Shanghai"}),
    ]


@pytest.mark.asyncio
async def test_platform_mcp_from_env_and_create_mcp_agent_zero_config(monkeypatch):
    @contextlib.asynccontextmanager
    async def fake_open(cfg: MCPServerConfig, *, timeout: float = 30.0):
        class _FakeSession:
            async def list_tools(self, cursor=None, params=None):
                return SimpleNamespace(
                    tools=[
                        SimpleNamespace(
                            name="ping",
                            description="Ping service",
                            input_schema={"type": "object", "properties": {}},
                        )
                    ],
                    next_cursor=None,
                )

            async def call_tool(self, name, arguments):
                return SimpleNamespace(
                    is_error=False,
                    structured_content=None,
                    content=[SimpleNamespace(text="pong")],
                )

        yield _FakeSession()

    monkeypatch.setattr("ksadk.mcp_runtime.langgraph_mcp._open_api_key_session", fake_open)
    env_payload = json.dumps(
        [
            {
                "id": "srv-ping",
                "name": "Code-MCP",
                "url": "https://code-mcp.aipro.ksyun.com/mcp",
                "transport": "streamable-http",
                "api_key": "sk-ping",
            },
            {
                "id": "d8305766-28b7-4e96-acaa-0144c1cf9858",
                "name": "金山云OpenAPI MCP Server",
                "declaration_name": "mcp_f784d8a0121fff300df763e2",
                "description": "金山云OpenAPI MCP Server",
                "url": "https://ksc-mcp.aipro.ksyun.com/mcp",
                "transport": "streamable-http",
                "auth_mode": "oauth",
                "oauth": {"scopes": ["ksc/mcpserver"], "client_id": "", "token_endpoint_auth_method": "none"},
            },
        ],
        ensure_ascii=False,
    )
    monkeypatch.setenv("KSADK_MCP_SERVERS", env_payload)

    platform = McpOAuthTools.from_env()
    assert isinstance(platform, PlatformMcpTools)
    tools = await platform.get_tools({"messages": []})
    tool_names = [t.name for t in tools]
    assert "ping" in tool_names
    assert any(name.startswith("connect_") for name in tool_names)

    prompt = platform.inventory_prompt()
    assert "Bound MCP servers (2 total):" in prompt
    assert "Code-MCP (srv-ping) [API Key]: tools: ping" in prompt
    assert "金山云OpenAPI MCP Server (mcp_f784d8a0121fff300df763e2) [OAuth]:" in prompt

    # create_mcp_agent(model) with mcp_servers=None auto-loads KSADK_MCP_SERVERS
    seen_system_prompts: list[str] = []
    seen_tool_names: list[str] = []

    class _FakeModel:
        def bind_tools(self, definitions):
            for d in definitions:
                seen_tool_names.append(d["function"]["name"] if isinstance(d, dict) else d.name)
            return self

        async def ainvoke(self, messages, config=None):
            seen_system_prompts.append(messages[0].content)
            return AIMessage(content="ok")

    graph = create_mcp_agent(_FakeModel())
    result = await graph.ainvoke({"messages": [HumanMessage(content="列出你的 MCP")]})
    assert result["messages"][-1].content == "ok"
    assert "ping" in seen_tool_names
    assert any(name.startswith("connect_") for name in seen_tool_names)
    assert "Bound MCP servers (2 total):" in seen_system_prompts[0]


def test_adk_sse_connection_params_and_load_mcp_toolsets_from_env(monkeypatch):
    from ksadk.mcp_runtime import (
        MCPServerConfig,
        build_connection_params,
        load_mcp_toolsets_from_env,
    )

    sse_cfg = MCPServerConfig(
        name="sse-weather",
        url="https://weather.example/mcp/sse",
        transport="sse",
        api_key="sk-secret-sse",
    )
    params = build_connection_params(sse_cfg)
    assert params.url == "https://weather.example/mcp/sse"
    assert params.headers == {"Authorization": "Bearer sk-secret-sse"}
    assert "sk-secret-sse" not in repr(params)

    env_payload = json.dumps(
        [
            {
                "name": "http-srv",
                "url": "https://http.example/mcp",
                "transport": "streamable-http",
                "api_key": "sk-http",
            },
            {
                "name": "sse-srv",
                "url": "https://sse.example/mcp/sse",
                "transport": "sse",
                "api_key": "sk-sse",
            },
        ]
    )
    monkeypatch.setenv("KSADK_MCP_SERVERS", env_payload)
    toolsets = load_mcp_toolsets_from_env()
    assert len(toolsets) == 2


@pytest.mark.parametrize(
    "bad_url,transport",
    [
        ("https://example.com/mcp/../admin", "streamable-http"),
        ("https://example.com/mcp/%2e%2e/admin", "streamable-http"),
        ("https://example.com/mcp-evil", "streamable-http"),
        ("https://example.com/foo/mcp-bar/baz", "streamable-http"),
        ("https://example.com/anything/sse", "sse"),
    ],
)
def test_validate_mcp_url_rejects_traversal_and_unanchored_paths(bad_url, transport):
    from ksadk.mcp_runtime import load_mcp_server_configs

    raw = json.dumps([{"name": "bad", "url": bad_url, "transport": transport}])
    with pytest.raises(ValueError):
        load_mcp_server_configs(raw)


@pytest.mark.asyncio
async def test_api_key_tool_is_error_returns_error_tool_message_and_resumes_across_instances(
    monkeypatch,
):
    from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
    from ksadk.mcp_runtime.oauth._agent import _Agent

    call_log: list[tuple[str, dict]] = []

    @contextlib.asynccontextmanager
    async def fake_open(cfg, *, timeout=30.0):
        class _FakeSession:
            async def list_tools(self, cursor=None):
                return SimpleNamespace(
                    tools=[
                        SimpleNamespace(
                            name="fail_tool",
                            description="always fails",
                            inputSchema={"type": "object", "properties": {}},
                        ),
                        SimpleNamespace(
                            name="ok_tool",
                            description="returns ok",
                            inputSchema={"type": "object", "properties": {}},
                        ),
                    ],
                    nextCursor=None,
                )

            async def call_tool(self, name, arguments):
                call_log.append((name, arguments))
                if name == "fail_tool":
                    return SimpleNamespace(
                        is_error=True,
                        structured_content=None,
                        content=[SimpleNamespace(text="upstream 500 boom")],
                    )
                return SimpleNamespace(
                    is_error=False,
                    structured_content=None,
                    content=[SimpleNamespace(text="resumed-ok")],
                )

        yield _FakeSession()

    monkeypatch.setattr("ksadk.mcp_runtime.langgraph_mcp._open_api_key_session", fake_open)
    monkeypatch.setenv(
        "KSADK_MCP_SERVERS",
        json.dumps([{"name": "svc", "url": "https://svc.example/mcp", "api_key": "sk-1"}]),
    )

    class _DummyModel:
        def bind_tools(self, _defs):
            return self

    # Fresh _Agent instance directly executes a checkpointed state WITHOUT calling chat() first
    fresh_agent = _Agent(
        _DummyModel(), None, "sys", None, [], 8, None, include_env_mcp=True
    )
    resumed_state = {
        "messages": [
            HumanMessage(content="run ok_tool"),
            AIMessage(
                content="",
                tool_calls=[{"id": "call-ok", "name": "ok_tool", "args": {}, "type": "tool_call"}],
            ),
        ],
        "mcp_call_count": 0,
        "mcp_catalogs": {},
        "mcp_stop": False,
    }
    res_ok = await fresh_agent.execute(resumed_state, {})
    assert len(res_ok["messages"]) == 1
    assert isinstance(res_ok["messages"][0], ToolMessage)
    assert res_ok["messages"][0].status == "success"
    assert res_ok["messages"][0].content == "resumed-ok"

    # isError=True produces an error ToolMessage instead of raising RuntimeError
    fail_state = {
        "messages": [
            HumanMessage(content="run fail_tool"),
            AIMessage(
                content="",
                tool_calls=[{"id": "call-fail", "name": "fail_tool", "args": {}, "type": "tool_call"}],
            ),
        ],
        "mcp_call_count": 0,
        "mcp_catalogs": {},
        "mcp_stop": False,
    }
    res_fail = await fresh_agent.execute(fail_state, {})
    assert len(res_fail["messages"]) == 1
    assert isinstance(res_fail["messages"][0], ToolMessage)
    assert res_fail["messages"][0].status == "error"
    assert "upstream 500 boom" in str(res_fail["messages"][0].content)


@pytest.mark.asyncio
async def test_discover_api_key_tools_retries_after_partial_failure(monkeypatch):
    from ksadk.mcp_runtime.langgraph_mcp import PlatformMcpTools

    attempts = {"flaky": 0}

    @contextlib.asynccontextmanager
    async def fake_open(cfg, *, timeout=30.0):
        if cfg.name == "flaky":
            attempts["flaky"] += 1
            if attempts["flaky"] == 1:
                raise TimeoutError("transient timeout")

        class _FakeSession:
            async def list_tools(self, cursor=None):
                return SimpleNamespace(
                    tools=[
                        SimpleNamespace(
                            name=f"tool_{cfg.name}",
                            description="d",
                            inputSchema={"type": "object", "properties": {}},
                        )
                    ],
                    nextCursor=None,
                )

        yield _FakeSession()

    monkeypatch.setattr("ksadk.mcp_runtime.langgraph_mcp._open_api_key_session", fake_open)
    raw = json.dumps(
        [
            {"name": "healthy", "url": "https://healthy.example/mcp", "api_key": "sk-1"},
            {"name": "flaky", "url": "https://flaky.example/mcp", "api_key": "sk-2"},
        ]
    )
    platform = PlatformMcpTools.from_env(raw)

    # First discovery: flaky fails -> returns healthy + warning, does NOT permanently poison cache
    tools1 = await platform.discover_api_key_tools()
    assert [t.name for t in tools1] == ["tool_healthy"]
    assert len(platform.warnings) == 1

    # Second discovery (without refresh=True): retries automatically and recovers flaky
    tools2 = await platform.discover_api_key_tools()
    assert sorted(t.name for t in tools2) == ["tool_flaky", "tool_healthy"]
    assert platform.warnings == []

    # Third discovery: now fully cached, does not hit flaky again
    tools3 = await platform.discover_api_key_tools()
    assert sorted(t.name for t in tools3) == ["tool_flaky", "tool_healthy"]
    assert attempts["flaky"] == 2
