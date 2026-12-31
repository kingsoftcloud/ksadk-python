"""The v1 Broker remains usable without either optional extension."""

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest

import ksadk
from ksadk.deployment.mcp import (
    component_mcp_payload,
    exclude_mcp_client_secrets,
    project_mcp_declarations,
)
from ksadk.mcp_runtime import load_mcp_server_configs
from ksadk.mcp_runtime.oauth.client import BrokerClient, BrokerError
from ksadk.mcp_runtime.oauth.code_config import tool_server_declarations
from ksadk.mcp_runtime.oauth.contract import CAPABILITY
from ksadk.mcp_runtime.oauth.declarations import normalize_mcp_servers
from ksadk.mcp_runtime.oauth.local.broker import LocalBroker
from ksadk.mcp_runtime.oauth.local.protocol import MCPConnection, OAuthError
from ksadk.mcp_runtime.oauth.resource_headers import canonical_headers, resolve_resource_headers
from ksadk.mcp_runtime.oauth.security import digest

URL = "https://resource.example/mcp"
EXTENSIONS = "X-MCP-Extensions"
RESOURCE = "resource-headers-v1"
DIAGNOSTICS = "diagnostics-v1"
STATIC = {
    "resource_headers": {"X-App-Client": "reports"},
    "resource_headers_env": {"X-App-Service-Key": "SERVICE_KEY"},
}
DECLARATION = {"name": "cloud", "url": URL, "auth_mode": "oauth", "oauth": {"scopes": ["read"]}}
DIAGNOSTIC = {
    "phase": "token_exchange",
    "reason": "HTTP_STATUS",
    "http_status": 400,
    "oauth_error": "invalid_grant",
}


def test_static_declarations_have_one_canonical_digest(monkeypatch):
    from ksadk.mcp_runtime.langgraph_mcp import PlatformMcpTools

    (old,) = normalize_mcp_servers([DECLARATION])
    (empty,) = normalize_mcp_servers(
        [dict(DECLARATION, resource_headers={}, resource_headers_env={})]
    )
    assert old == empty and not old.keys() & STATIC.keys()
    configured = {**DECLARATION, **STATIC}
    (declaration,) = normalize_mcp_servers([configured])
    assert declaration["resource_headers"] == {"x-app-client": "reports"}
    assert declaration["resource_headers_env"] == {"x-app-service-key": "SERVICE_KEY"}
    assert digest(old) != digest(declaration)
    (updated,) = normalize_mcp_servers(
        [dict(configured, resource_headers_env={"X-App-Service-Key": "OTHER_KEY"})]
    )
    assert digest(updated) != digest(declaration)
    monkeypatch.setenv("SERVICE_KEY", "never-serialize-this")
    payload = project_mcp_declarations({"mcp_servers": [configured]})
    env = {
        "SERVICE_KEY": "never-serialize-this",
        "KSADK_MCP_RESOURCE_HEADER_BINDINGS": "untrusted",
        "KEEP": "yes",
    }
    assert exclude_mcp_client_secrets(env, payload) == {"KEEP": "yes"}
    _, code = tool_server_declarations({"cloud": {"url": URL, "scopes": ["read"], **STATIC}})
    platform = PlatformMcpTools.from_env(json.dumps([dict(configured, declaration_name="cloud")]))
    assert component_mcp_payload(payload) == code == platform.oauth.declarations == [declaration]
    assert "never-serialize-this" not in str(payload)
    # Generic legacy headers remain inactive on OAuth.
    legacy = dict(DECLARATION, declaration_name="cloud", headers={"X-Debug": "ignored"})
    assert PlatformMcpTools.from_env(json.dumps([legacy])).oauth.declarations == [old]


@pytest.mark.parametrize(
    "literals,refs",
    [
        ({"X-A": "1", "x-A": "2"}, {}),
        ({"X-A": "1"}, {"x-a": "ENV"}),
        ({"AUTHORIZATION": "abc"}, {}),
        ({"X-App-Key": "fixture"}, {}),
        ({"X-App": "Bearer fixture"}, {}),
        ({"X-A": "bad\nvalue"}, {}),
        ({}, {"X-App-Key": "bad-ref"}),
        ({}, {"cookie": "REF"}),
        ({}, {"X-A": "KSADK_MCP_RESOURCE_HEADER_BINDINGS"}),
        ({f"X-{i}": "a" for i in range(16)}, {"X-B": "ENV"}),
        ({f"X-{i}": "a" * 1024 for i in range(8)}, {}),
    ],
)
def test_static_descriptors_reject_invalid_inputs(literals, refs):
    with pytest.raises(ValueError):
        canonical_headers(literals, refs)
    with pytest.raises(ValueError):
        load_mcp_server_configs(
            json.dumps([dict(DECLARATION, resource_headers=literals, resource_headers_env=refs)])
        )


def test_runtime_attestation_cannot_be_supplied_by_declaration_or_late_dotenv(monkeypatch):
    credential = {"resource": URL, **STATIC}
    expected = json.dumps({URL: {"x-app-service-key": "SERVICE_KEY"}})
    monkeypatch.setattr(ksadk, "_MCP_RESOURCE_HEADER_BINDINGS", "{}")
    monkeypatch.setenv("KSADK_MCP_RESOURCE_HEADER_BINDINGS", expected)
    monkeypatch.setenv("SERVICE_KEY", "private-value")
    with pytest.raises(BrokerError, match="MCP_HEADER_NOT_ALLOWED"):
        resolve_resource_headers({**credential, "bindings": expected})
    monkeypatch.setattr(ksadk, "_MCP_RESOURCE_HEADER_BINDINGS", expected)
    for changes in [
        {"resource": URL + "/other"},
        {"resource_headers_env": {"x-app-service-key": "OTHER"}},
        {"resource_headers_env": {"x-wrong": "SERVICE_KEY"}},
    ]:
        with pytest.raises(BrokerError, match="MCP_HEADER_NOT_ALLOWED"):
            resolve_resource_headers({**credential, **changes})
    assert resolve_resource_headers(credential) == {
        "x-app-service-key": "private-value",
        "x-app-client": "reports",
    }
    assert "private-value" not in str(credential)
    monkeypatch.setenv("SERVICE_KEY", "private-value\n")
    with pytest.raises(BrokerError, match="MCP_REQUEST_METADATA_INVALID") as caught:
        resolve_resource_headers(credential)
    assert "private-value" not in str(caught.value)
    monkeypatch.delenv("SERVICE_KEY")
    with pytest.raises(BrokerError, match="MCP_HEADER_ENV_MISSING"):
        resolve_resource_headers(credential)


async def test_local_broker_freezes_descriptors_separately_from_provider_config():
    data = {k: {} for k in ("waits", "grants", "configs", "clients", "transactions")}
    runtime = SimpleNamespace(
        config=SimpleNamespace(agent_instance_id="a"),
        kernel_store=SimpleNamespace(
            load_run=AsyncMock(
                return_value=SimpleNamespace(agent_instance_id="a", session_id="s", metadata={})
            )
        ),
    )
    vault = SimpleNamespace(data=data, save=lambda: None)
    broker = LocalBroker(
        vault, runtime, [dict(DECLARATION, **STATIC)], http=SimpleNamespace(), clock=lambda: 10
    )

    async def resolve(config_id, declaration, redirect_uri, **kwargs):
        assert not declaration.keys() & STATIC.keys()
        return MCPConnection(
            id=config_id,
            resource=URL,
            issuer="https://example.invalid",
            redirect_uri="https://example.invalid/oauth",
        )

    broker.protocol.resolve_connection = resolve
    wait = await broker.ensure("r", "cloud", "key")
    assert "resource_headers" not in str(wait)
    data["grants"][wait["config_id"]] = dict(
        status="active", tokens={"access_token": "fixture"}, expires=1000, version=1
    )
    direct = await broker.ensure("r", "cloud", "new", lookup=True)
    first = direct["credential"]
    assert first["resource_headers"] == {"x-app-client": "reports"}
    first["resource_headers"]["x-app-client"] = "mutated"
    data["waits"][wait["wait_id"]]["status"] = "credential_ready"
    replacement = LocalBroker(
        vault,
        runtime,
        [dict(DECLARATION, resource_headers={"X-App": "next"})],
        http=SimpleNamespace(),
        clock=lambda: 11,
    )
    replacement.protocol.resolve_connection = resolve
    resumed = await replacement.credential(wait["wait_id"])
    assert resumed["resource_headers"] == {"x-app-client": "reports"}
    assert resumed["resource_headers_env"] == {"x-app-service-key": "SERVICE_KEY"}
    assert (await replacement.ensure("r", "cloud", "key", lookup=True))["credential"] == resumed
    assert (await replacement.ensure("r", "cloud", "new", lookup=True))[
        "status"
    ] == "authorization_required"


@pytest.mark.parametrize(
    "extensions", ["", "unknown", DIAGNOSTICS, RESOURCE, f"{RESOURCE}, other, {DIAGNOSTICS}"]
)
async def test_optional_extensions_are_negotiated_independently(extensions):
    seen = []

    async def broker(req):
        if req.url.path.endswith("GetMcpAuthorizationCapabilities"):
            assert EXTENSIONS not in req.headers
            return httpx.Response(200, json=CAPABILITY, headers={EXTENSIONS: extensions})
        seen.append(json.loads(req.content))
        assert set(filter(None, req.headers.get(EXTENSIONS, "").split(", "))) == {
            v for v in (DIAGNOSTICS, RESOURCE) if v in extensions
        }
        return httpx.Response(200, json={"status": "ready"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(broker)) as http:
        c = BrokerClient("https://broker.example", lambda: "fixture", http=http)
        assert await c.capabilities() == CAPABILITY
        await c.confirm(
            "wait",
            phase="connection_failed",
            error="CONNECTION_FAILED",
            diagnostic={**DIAGNOSTIC, "body": "private", "rpc_code": True},
            rejected_grant_version=8,
        )
        assert seen[-1].get("diagnostic") == (DIAGNOSTIC if DIAGNOSTICS in extensions else None)
        assert seen[-1]["phase"] == "connection_failed" and seen[-1]["rejected_grant_version"] == 8
        await c.confirm("wait", phase="resumed", diagnostic=DIAGNOSTIC)
        assert "diagnostic" not in seen[-1]
        await c.call("LookupMcpCredential", config_id="cloud", declaration=DECLARATION)
        if RESOURCE not in extensions:
            with pytest.raises(BrokerError, match="MCP_REQUEST_METADATA_UNSUPPORTED"):
                await c.call(
                    "LookupMcpCredential", config_id="cloud", declaration={**DECLARATION, **STATIC}
                )
            assert len(seen) == 3
        else:
            await c.call(
                "LookupMcpCredential", config_id="cloud", declaration={**DECLARATION, **STATIC}
            )
            assert seen[-1]["declaration"] == {**DECLARATION, **STATIC}


@pytest.mark.parametrize("extensions", ["", DIAGNOSTICS])
async def test_unsolicited_or_invalid_broker_detail_never_reaches_model(extensions):
    async def broker(req):
        if req.url.path.endswith("GetMcpAuthorizationCapabilities"):
            return httpx.Response(200, json=CAPABILITY, headers={EXTENSIONS: extensions})
        return httpx.Response(
            409,
            json={
                "ReasonCode": "TOKEN_EXCHANGE_FAILED",
                "Diagnostic": {
                    **DIAGNOSTIC,
                    "http_status": True,
                    "rpc_code": 2**35,
                    "reason": ["private"],
                    "content": "private",
                },
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(broker)) as http:
        c = BrokerClient("https://broker.example", lambda: "fixture", http=http)
        await c.capabilities()
        with pytest.raises(BrokerError) as raised:
            await c.credential("wait")
        error = raised.value
        assert error.broker_http_status == 409 and error.http_status is None
        assert error.phase == ("token_exchange" if extensions else None)
        assert error.oauth_error == ("invalid_grant" if extensions else None)
        assert error.rpc_code is None and error.reason is None
        assert error.public_error() == {"error": "TOKEN_EXCHANGE_FAILED"}


@pytest.mark.parametrize("mode", ["v1", "negotiated", "lost_reply", "filtered", "rejected"])
async def test_exchange_failure_never_reexecutes_provider_and_keeps_primary_error(
    mode, monkeypatch
):
    sent = []

    async def broker(req):
        if req.url.path.endswith("GetMcpAuthorizationCapabilities"):
            return httpx.Response(
                200,
                json=CAPABILITY,
                headers={
                    "X-MCP-Provider-IO": "runtime/v1",
                    EXTENSIONS: "" if mode == "v1" else DIAGNOSTICS,
                },
            )
        body = json.loads(req.content)
        if body["io_action"] == "claim":
            return httpx.Response(
                200,
                json={
                    "schema": "mcp.runtime-io/v1",
                    "status": "execute",
                    "task_id": "r",
                    "operation_id": "op",
                    "kind": "exchange",
                    "claim": "claim",
                },
            )
        sent.append(body)
        if mode == "lost_reply" and len(sent) == 1:
            raise httpx.ReadTimeout("lost")
        if mode == "filtered" and "diagnostic" in body:
            return httpx.Response(422)
        if mode == "rejected":
            return httpx.Response(403)
        return httpx.Response(200, json={"status": "completed"})

    monkeypatch.setattr("ksadk.mcp_runtime.oauth.client.asyncio.sleep", AsyncMock())
    async with httpx.AsyncClient(transport=httpx.MockTransport(broker)) as http:
        c = BrokerClient("https://broker.example", lambda: "fixture", http=http)
        error = OAuthError("TOKEN_EXCHANGE_FAILED", **DIAGNOSTIC)
        execute = AsyncMock(side_effect=error)
        c._runtime_executor = SimpleNamespace(execute=execute)
        with pytest.raises(BrokerError, match="TOKEN_EXCHANGE_FAILED") as failed:
            await c.get("wait")
        assert failed.value.oauth_error == "invalid_grant" and failed.value.http_status == 400
        execute.assert_awaited_once()
        assert len(sent) == (2 if mode in {"lost_reply", "filtered"} else 1)
        for i, body in enumerate(sent):
            assert body.pop("diagnostic", None) == (
                None if mode == "v1" or mode == "filtered" and i else DIAGNOSTIC
            )
            assert body == {
                "io_action": "complete",
                "task_id": "r",
                "operation_id": "op",
                "claim": "claim",
                "result": None,
                "error": "TOKEN_EXCHANGE_FAILED",
            }


@pytest.mark.parametrize(
    "reason,expected",
    [
        ("ACCOUNT_LOGIN_REQUIRED", "ACCOUNT_LOGIN_REQUIRED"),
        ("WAIT_EXPIRED", "WAIT_EXPIRED"),
        ("OAUTH_UNEXPECTED_SCOPE", "OAUTH_UNEXPECTED_SCOPE"),
        ("MCP_OAUTH_KERNEL_REQUIRED: private details", "MCP_OAUTH_KERNEL_REQUIRED"),
        ("MCP_CONFIGURATION_NOT_FOUND: private details", "BROKER_REJECTED"),
        ("MCP_UNKNOWN_PRIVATE_VALUE", "BROKER_REJECTED"),
        ("private details", "BROKER_REJECTED"),
        ({"body": "private details"}, "BROKER_REJECTED"),
    ],
)
async def test_workload_reason_and_wait_error_use_known_codes_only(reason, expected):
    async def broker(req):
        if req.url.path.endswith("GetMcpAuthorizationWait"):
            return httpx.Response(200, json={"wait_id": "fixture", "error": reason})
        return httpx.Response(403, json={"ReasonCode": reason})

    async with httpx.AsyncClient(transport=httpx.MockTransport(broker)) as http:
        c = BrokerClient("https://broker.example", lambda: "fixture", http=http)
        with pytest.raises(BrokerError) as raised:
            await c.call("ResolveMcpCredential", wait_id="fixture")
        error = raised.value
        assert error.public_error() == {"error": expected}
        assert str(error) == error.code == expected
        assert error.broker_http_status == 403
        assert (await c.call("GetMcpAuthorizationWait", wait_id="fixture"))["error"] == expected


def test_configuration_errors_retain_local_hint_without_exposing_it_to_model():
    message = "MCP_OAUTH_CHECKPOINT_REQUIRED: configure a durable checkpointer"
    error = BrokerError(message)
    assert str(error) == message
    assert error.public_error() == {"error": "MCP_OAUTH_CHECKPOINT_REQUIRED"}
