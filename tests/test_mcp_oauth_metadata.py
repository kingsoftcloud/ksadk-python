"""IAM endpoint upgrades must not weaken resource or origin binding."""

from dataclasses import replace
from hashlib import sha256
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest

from ksadk.mcp_runtime.oauth.local.protocol import MCPConnection, OAuthError, OAuthProtocol

IAM = "https://iam.api.ksyun.com"
AUTHORITY = IAM + "/id/fixture-mcp"


def connection():
    return MCPConnection(
        id="cloud",
        resource="https://mcp.example.test/mcp",
        issuer=AUTHORITY,
        authorization_server=AUTHORITY,
        redirect_uri="https://gateway.example.test/callback",
        scopes=("ksc/mcpserver",),
    )


def metadata():
    return {
        "issuer": AUTHORITY,
        "authorization_endpoint": IAM + "/oauth/authorize/id/fixture-mcp",
        "token_endpoint": IAM + "/oauth/token",
        "registration_endpoint": IAM + "/oauth/register/id/fixture-mcp",
        "revocation_endpoint": IAM + "/oauth/revoke",
        "code_challenge_methods_supported": ["S256"],
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("issuer", [IAM, AUTHORITY])
@pytest.mark.parametrize("suffix", ["", "/id/fixture-mcp", "/v3/consent"])
@pytest.mark.parametrize("local", [False, True])
async def test_discovery_accepts_both_iam_authorize_paths(issuer, suffix, local):
    config = replace(connection(), issuer=issuer)
    if local:
        config = replace(
            config, redirect_uri="http://127.0.0.1:19992/callback", allow_loopback=True
        )
    data = {
        **metadata(),
        "issuer": issuer,
        "authorization_endpoint": IAM + "/oauth/authorize" + suffix,
    }
    resource_metadata_url = (
        "https://mcp.example.test/.well-known/oauth-protected-resource/id/fixture-mcp"
    )
    calls = []

    def provider(request):
        url = str(request.url)
        calls.append(url)
        if url == config.resource:
            return httpx.Response(
                401,
                headers={"WWW-Authenticate": f'Bearer resource_metadata="{resource_metadata_url}"'},
            )
        if url == resource_metadata_url:
            return httpx.Response(
                200, json={"resource": config.resource, "authorization_servers": [AUTHORITY]}
            )
        assert url == IAM + "/.well-known/oauth-authorization-server/id/fixture-mcp"
        return httpx.Response(200, json=data)

    async with httpx.AsyncClient(transport=httpx.MockTransport(provider)) as http:
        protocol = OAuthProtocol(http)
        found = await protocol.metadata(config)
        url = urlsplit(
            protocol.authorization_url(
                config, found, {"client_id": "fixture-client"}, "fixture-state", "v" * 43
            )
        )
    assert url.path == "/oauth/authorize" + suffix
    query = parse_qs(url.query)
    assert query["state"] == ["fixture-state"]
    assert query["redirect_uri"] == [config.redirect_uri]
    assert query["resource"] == [config.resource]
    assert query["scope"] == ["ksc/mcpserver"]
    assert query["code_challenge_method"] == ["S256"]
    assert len(query["code_challenge"][0]) == 43
    assert len(calls) == 3


@pytest.mark.parametrize("issuer", [IAM, AUTHORITY])
@pytest.mark.parametrize(
    "field,value",
    [
        ("authorization_endpoint", IAM + "/oauth/authorize/id/fixture-mcp#fragment"),
        ("authorization_endpoint", "http://iam.api.ksyun.com/oauth/authorize/id/fixture-mcp"),
        (
            "authorization_endpoint",
            "https://iam.api.ksyun.com.evil.example/oauth/authorize/id/fixture-mcp",
        ),
        ("authorization_endpoint", "https://user@iam.api.ksyun.com/oauth/authorize/id/fixture-mcp"),
        ("token_endpoint", "https://other.example.test/changed"),
        ("registration_endpoint", "https://other.example.test/changed"),
        ("revocation_endpoint", "https://other.example.test/changed"),
    ],
)
def test_iam_endpoint_upgrade_does_not_allow_other_endpoints(issuer, field, value):
    config = replace(connection(), issuer=issuer)
    with pytest.raises(OAuthError, match="OAUTH_UNTRUSTED_ENDPOINT"):
        OAuthProtocol.validate_metadata(config, {**metadata(), "issuer": issuer, field: value})


def test_iam_metadata_cannot_claim_another_resource_issuer():
    with pytest.raises(OAuthError, match="OAUTH_CLIENT_INCOMPATIBLE"):
        OAuthProtocol.validate_metadata(
            connection(), {**metadata(), "issuer": IAM + "/id/other-mcp"}
        )


def test_generic_provider_keeps_metadata_defined_paths():
    issuer = "https://iam.example.test"
    config = replace(connection(), issuer=issuer, authorization_server=issuer)
    data = {
        **metadata(),
        "issuer": issuer,
        **{
            key: issuer + "/custom/" + key
            for key in (
                "authorization_endpoint",
                "token_endpoint",
                "registration_endpoint",
                "revocation_endpoint",
            )
        },
    }
    assert OAuthProtocol.validate_metadata(config, data) == data


@pytest.mark.parametrize("field", ["authorization_endpoint", "token_endpoint", "registration_endpoint", "revocation_endpoint"])
def test_provider_controls_endpoint_paths(field):
    data = {**metadata(), field: IAM + "/future/v9/endpoint?tenant=fixture"}
    assert OAuthProtocol.validate_metadata(connection(), data) == data


def test_dynamic_authorize_url_cannot_override_oauth_parameters():
    data = {**metadata(), "authorization_endpoint": IAM + "/future?state=attacker"}
    OAuthProtocol.validate_metadata(connection(), data)
    with pytest.raises(OAuthError, match="OAUTH_CLIENT_INCOMPATIBLE"):
        OAuthProtocol(None).authorization_url(connection(), data, {"client_id": "fixture"}, "state", "verifier")


# Hosted platform callback policy for Ksyun IAM (DCR / official / aipro catalog clients)
# preserves custom customer clients and local loopback callbacks.
@pytest.mark.parametrize(
    "authority,client_id,resource,redirect_uri,shared_callback",
    [
        (AUTHORITY, "", "https://mcp.example.test/mcp", "https://gateway.example.test/agentengine/oauth/mcp/callback/cloud", True),
        (AUTHORITY, "ksc_official_mcp_server", "https://mcp.example.test/mcp", "https://gateway.example.test/agentengine/oauth/mcp/callback/cloud", True),
        (AUTHORITY, "ksc_app_demo", "https://api-1.aipro.ksyun.com/mcp", "https://gateway.example.test/agentengine/oauth/mcp/callback/cloud", True),
        (AUTHORITY, "ksc_app_demo", "https://mcp.example.test/mcp", "https://gateway.example.test/agentengine/oauth/mcp/callback/cloud", False),
        (AUTHORITY, "customer-client", "https://mcp.example.test/mcp", "https://gateway.example.test/agentengine/oauth/mcp/callback/cloud", False),
        (IAM, "", "https://mcp.example.test/mcp", "https://gateway.example.test/agentengine/oauth/mcp/callback/cloud", True),
        ("https://iam.example.test", "", "https://mcp.example.test/mcp", "https://gateway.example.test/agentengine/oauth/mcp/callback/cloud", False),
        (AUTHORITY, "", "https://mcp.example.test/mcp", "http://127.0.0.1:19992/callback", False),
    ],
)
def test_sdk_callback_preserves_explicit_client_and_local_redirect(
    authority, client_id, resource, redirect_uri, shared_callback,
):
    config = replace(
        connection(), authorization_server=authority, client_id=client_id,
        resource=resource, redirect_uri=redirect_uri, allow_loopback=True,
    )
    expected = (
        "https://gateway.example.test/agentengine/oauth/mcp/callback/"
        + sha256(IAM.encode()).hexdigest()
        if shared_callback else redirect_uri
    )
    assert config.registration_redirect_uri() == expected


@pytest.mark.parametrize(
    "scope",
    [
        "ksc/mcpserver",
        "ksc/mcpserver ksc/openid",
        "ksc/mcpserver ksc/openid ksc/uid ksc/profile ksc/openapi",
    ],
)
def test_sdk_accepts_requested_scope_and_identity_scope(scope):
    token = {"access_token": "fixture-token", "token_type": "Bearer", "scope": scope}
    assert OAuthProtocol.validate_token(connection(), token) == token


@pytest.mark.parametrize("extra_scope", ["ksc/other", "ksc/admin", "other:read"])
def test_sdk_rejects_unrequested_privileged_scope(extra_scope):
    token = {
        "access_token": "fixture-token", "token_type": "Bearer",
        "scope": f"ksc/mcpserver {extra_scope}",
    }
    with pytest.raises(OAuthError, match="^OAUTH_UNEXPECTED_SCOPE$"):
        OAuthProtocol.validate_token(connection(), token)
