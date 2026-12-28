import pytest

from ksadk.mcp_runtime.oauth.local.protocol import MCPConnection, OAuthError, OAuthProtocol


def _ksyun_connection() -> MCPConnection:
    return MCPConnection(
        id="config",
        resource="https://ksc-mcp.example/mcp",
        issuer="https://iam.api.ksyun.com",
        redirect_uri="https://gateway.example/agentengine/oauth/mcp/callback/config",
        scopes=("ksc/mcpserver",),
        authorization_server="https://iam.api.ksyun.com/id/resource-1",
    )


def test_ksyun_accepts_provider_added_ksc_scopes():
    config = _ksyun_connection()
    token = {
        "access_token": "token",
        "token_type": "Bearer",
        "expires_in": 300,
        "scope": "ksc/mcpserver ksc/openid ksc/uid ksc/profile ksc/openapi",
    }
    assert OAuthProtocol.validate_token(config, token) == token


@pytest.mark.parametrize("bad_scope", ["other/scope", "ksc/other", "ksc/admin"])
def test_ksyun_still_rejects_unexpected_scope(bad_scope):
    config = _ksyun_connection()
    token = {
        "access_token": "token",
        "token_type": "Bearer",
        "expires_in": 300,
        "scope": f"ksc/mcpserver {bad_scope}",
    }
    with pytest.raises(OAuthError, match="OAUTH_UNEXPECTED_SCOPE"):
        OAuthProtocol.validate_token(config, token)


@pytest.mark.asyncio
async def test_token_exchange_non_object_json_raises_oauth_error():
    import httpx

    config = _ksyun_connection()
    metadata = {"token_endpoint": "https://iam.api.ksyun.com/oauth/token"}

    def handler(_request):
        return httpx.Response(200, json=["not", "a", "dict"])

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        protocol = OAuthProtocol(http)
        with pytest.raises(OAuthError, match="^TOKEN_EXCHANGE_FAILED$"):
            await protocol.token(config, metadata, {"client_id": "cid"}, {"grant_type": "authorization_code"})


@pytest.mark.asyncio
async def test_token_error_description_redacts_secrets(caplog):
    import httpx
    import logging

    config = _ksyun_connection()
    metadata = {"token_endpoint": "https://iam.api.ksyun.com/oauth/token"}

    def handler(_request):
        return httpx.Response(
            400,
            json={
                "error": 'invalid_grant code="errsecret1"',
                "error_description": 'bad Bearer eyJsecret123 and code="abc999" client_secret: "shhh"',
            },
        )

    with caplog.at_level(logging.WARNING):
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
            protocol = OAuthProtocol(http)
            with pytest.raises(OAuthError, match="^TOKEN_EXCHANGE_FAILED$"):
                await protocol.token(config, metadata, {"client_id": "cid"}, {"grant_type": "authorization_code"})
    joined = "\n".join(rec.getMessage() for rec in caplog.records)
    assert "eyJsecret123" not in joined
    assert "abc999" not in joined
    assert "shhh" not in joined
    assert "errsecret1" not in joined
    assert "[REDACTED]" in joined

    from ksadk.mcp_runtime.oauth.local.protocol import _redact_error_description

    redacted_json = _redact_error_description(
        '{"access_token": "abc123", "refresh_token": "def456", "msg": "ok"}'
    )
    assert redacted_json is not None
    assert "abc123" not in redacted_json
    assert "def456" not in redacted_json
    assert "[REDACTED]" in redacted_json
    assert "ok" in redacted_json


def test_ksyun_accepts_issuer_qualified_authorization_endpoint():
    config = _ksyun_connection()
    metadata = {
        "issuer": "https://iam.api.ksyun.com/id/resource-1",
        "authorization_endpoint": "https://iam.api.ksyun.com/oauth/authorize/id/resource-1",
        "token_endpoint": "https://iam.api.ksyun.com/oauth/token",
        "registration_endpoint": "https://iam.api.ksyun.com/oauth/register/id/resource-1",
        "revocation_endpoint": "https://iam.api.ksyun.com/oauth/revoke",
        "code_challenge_methods_supported": ["S256"],
    }
    assert OAuthProtocol.validate_metadata(config, metadata) == metadata

    bad = {**metadata, "authorization_endpoint": "https://evil.example/oauth/authorize"}
    with pytest.raises(OAuthError):
        OAuthProtocol.validate_metadata(config, bad)


def test_ksyun_bare_authority_and_official_client_use_shared_callback():
    bare = MCPConnection(
        id="config",
        resource="https://ksc-mcp.example/mcp",
        issuer="https://iam.api.ksyun.com",
        redirect_uri="https://gateway.example/agentengine/oauth/mcp/callback/config",
        scopes=("ksc/mcpserver",),
        authorization_server="https://iam.api.ksyun.com",
        client_id="ksc_official_mcp_server",
    )
    shared = bare.registration_redirect_uri()
    assert shared != bare.redirect_uri
    assert shared.endswith("/agentengine/oauth/mcp/callback/6ef04afd747be4823ae64a0f3e6630a50161c1b70d95de08fa9502f78634be10")
