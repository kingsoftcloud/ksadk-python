from urllib.parse import parse_qs, urlsplit

import pytest
from requests import Request

from ksadk.api.client import AgentEngineAPIError, AgentEngineClient, DryRunExit
from ksadk.api.mcp_console import API_VERSION, ConsoleMCPClient, validate_console_mcp_create
from ksadk.common.aicp_env import INNER_AICP_ENDPOINT, PUBLIC_AICP_ENDPOINT


def _server(mcp_id, *, name="code-mcp", mcp_type="ProxyRuntime", **fields):
    return {
        "McpServerId": mcp_id,
        "McpServerName": name,
        "McpType": mcp_type,
        "McpStatus": "CREATE_SUCCESS",
        **fields,
    }


@pytest.fixture
def transport(monkeypatch):
    monkeypatch.delenv("KSADK_AICP_ENDPOINT_MODE", raising=False)
    monkeypatch.delenv("AGENTENGINE_PRE_CONTROL_REGION", raising=False)
    monkeypatch.delenv("AGENTENGINE_PRE_CUSTOM_SOURCE", raising=False)
    monkeypatch.delenv("AGENTENGINE_GLOBAL_DRY_RUN", raising=False)
    monkeypatch.setenv("KSYUN_ACCESS_KEY", "test-access-key")
    monkeypatch.setenv("KSYUN_SECRET_KEY", "test-secret-key")
    calls, responses = [], {}

    def request(method, url, **kwargs):
        parsed_url = urlsplit(url)
        query = {key: values[0] for key, values in parse_qs(parsed_url.query).items()}
        calls.append((method, parsed_url, query, kwargs))
        status, data = responses[query["Action"]]

        class Response:
            status_code = status

            def json(self):
                if isinstance(data, ValueError):
                    raise data
                return data

        return Response()

    monkeypatch.setattr("ksadk.api.mcp_console.requests.request", request)
    return calls, responses


@pytest.mark.asyncio
async def test_create_maps_runtime_fields_and_preprod_route(transport):
    calls, responses = transport
    responses["CreateMcpServer"] = (200, {"McpServer": _server("service-created")})
    async with ConsoleMCPClient(region="pre-online") as client:
        result = await client.create_mcp(
            {
                "name": "代码测试",
                "name_en": "code-test",
                "description": "测试",
                "artifact_type": "Code",
                "artifact_path": "ks3://test-bucket/path.zip",
                "resources": {"cpu": "2", "memory": "4Gi"},
                "environment_variables": {"EMPTY": "", "SETTING": "value"},
                "network": {
                    "enable_public_access": False,
                    "enable_vpc_access": True,
                    "vpc_id": "vpc-test",
                    "subnet_id": "subnet-test",
                    "security_group_id": "group-test",
                    "availability_zone": "az-test",
                },
                "ks3": {
                    "access_key": "must-not-be-forwarded",
                    "secret_key": "must-not-be-forwarded",
                },
            }
        )

    assert result["mcp_id"] == "service-created"
    method, url, query, request = calls[0]
    assert method == "POST"
    assert url.hostname == INNER_AICP_ENDPOINT
    assert query == {"Action": "CreateMcpServer", "Version": API_VERSION}
    assert request["headers"]["X-KSC-CUSTOM-SOURCE"] == "pre"
    assert request["auth"].region == "cn-beijing-6"
    assert request["allow_redirects"] is False
    assert request["json"] == {
        "Region": "cn-beijing-6",
        "McpServerName": "代码测试",
        "McpServerNameEn": "code-test",
        "McpType": "ProxyRuntime",
        "ServiceProtocol": "StreamableHTTP",
        "Description": "测试",
        "AccessType": "Internal",
        "McpRuntimeConfig": {
            "CodeFrom": "Ks3",
            "LocalUpload": False,
            "Ks3Config": {"Path": "ks3://test-bucket/path.zip"},
            "Resource": {"Cpu": 2, "Memory": 4},
            "Advanced": {
                "EnvironmentVariables": [
                    {"Key": "EMPTY", "Value": ""},
                    {"Key": "SETTING", "Value": "value"},
                ]
            },
        },
        "NetworkConfig": {
            "VpcId": "vpc-test",
            "SubnetId": "subnet-test",
            "SecurityGroupId": "group-test",
            "AvailabilityZone": "az-test",
        },
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("management_endpoint", [None, " \t "])
async def test_list_filters_before_pagination_and_detail_keeps_full_mcp_url(
    transport, monkeypatch, management_endpoint
):
    monkeypatch.setenv("KSADK_AICP_ENDPOINT_MODE", "public")
    calls, responses = transport
    endpoint = "https://sample.example/mcp"
    second = _server("second", BaseUrl=endpoint, CreateTime="2026-01-01 00:00:00")
    responses["DescribeMcpServers"] = (
        200,
        {
            "McpServers": [
                _server("http", mcp_type="HttpToMcp"),
                _server("first"),
                second,
            ]
        },
    )
    responses["GetMcpServerDetail"] = (200, {"McpServer": second})

    async with ConsoleMCPClient(
        region="cn-shanghai-2", management_endpoint=management_endpoint
    ) as client:
        result = await client.list_mcps(page=2, page_size=1)
        detail = await client.get_mcp("second")

    assert result == {"mcps": [detail], "total": 2}
    assert detail["mcp_endpoint"] == endpoint
    assert detail["endpoint"] == "https://sample.example"
    assert detail["enable_auth"] is None
    assert detail["tools"] == []
    assert detail["updated_at"] is None
    assert detail["created_at"] == "2026-01-01 00:00:00"
    method, url, query, request = calls[1]
    assert (method, url.scheme, url.hostname) == ("GET", "https", PUBLIC_AICP_ENDPOINT)
    assert query == {
        "Action": "GetMcpServerDetail",
        "Version": API_VERSION,
        "McpServerId": "second",
        "Region": "cn-shanghai-2",
    }
    assert request["json"] is None
    assert "X-KSC-CUSTOM-SOURCE" not in request["headers"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("region", "mode", "scheme", "control_region", "custom_source"),
    [
        ("pre-online", "public", "https", "cn-beijing-6", "pre"),
        ("cn-shanghai-2", None, "http", "cn-shanghai-2", None),
    ],
)
async def test_management_endpoint_overrides_routing_and_keeps_mcp_url(
    transport, monkeypatch, region, mode, scheme, control_region, custom_source
):
    if mode:
        monkeypatch.setenv("KSADK_AICP_ENDPOINT_MODE", mode)

    def unexpected_probe(*args, **kwargs):
        pytest.fail("an explicit management endpoint should never probe for a default endpoint")

    monkeypatch.setattr(AgentEngineClient, "_is_connectable", unexpected_probe)
    calls, responses = transport
    mcp_url = "https://tools.example/mcp"
    responses["GetMcpServerDetail"] = (200, {"McpServer": _server("code", BaseUrl=mcp_url)})

    async with ConsoleMCPClient(
        region=region, management_endpoint=f"{scheme}://control.example:8443/aicp/v1"
    ) as client:
        detail = await client.get_mcp("code")

    assert detail["mcp_endpoint"] == mcp_url
    ((method, url, query, request),) = calls
    assert (method, url.scheme, url.hostname, url.port, url.path) == (
        "GET",
        scheme,
        "control.example",
        8443,
        "/aicp/v1",
    )
    assert query == {
        "Action": "GetMcpServerDetail",
        "Version": API_VERSION,
        "McpServerId": "code",
        "Region": control_region,
    }
    signed = Request(
        method, url.geturl(), headers=request["headers"], auth=request["auth"]
    ).prepare()
    assert signed.headers["Host"] == "control.example:8443"
    assert f"/{control_region}/aicp/aws4_request," in signed.headers["Authorization"]
    assert "SignedHeaders=host;" in signed.headers["Authorization"]
    assert request["headers"].get("X-KSC-CUSTOM-SOURCE") == custom_source
    assert request["allow_redirects"] is False


@pytest.mark.parametrize(
    "management_endpoint",
    [
        "control.example",
        "ftp://control.example",
        "https:///control",
        "http://control.example:bad-port",
        "https://fake-user:fake-password@control.example/api",
        "https://control.example/api?token=fake-token",
        "https://control.example/api#fragment",
    ],
)
def test_invalid_management_endpoint_error_redacts_original_url(management_endpoint):
    with pytest.raises(ValueError) as exc:
        ConsoleMCPClient(management_endpoint=management_endpoint)

    assert management_endpoint not in str(exc.value)
    assert "fake-user" not in str(exc.value)
    assert "fake-password" not in str(exc.value)
    assert "fake-token" not in str(exc.value)


@pytest.mark.asyncio
async def test_delete_checks_code_deployment_type(transport):
    calls, responses = transport
    responses["GetMcpServerDetail"] = (200, {"McpServer": _server("proxy", mcp_type="Proxy")})
    async with ConsoleMCPClient(region="pre-online") as client:
        with pytest.raises(AgentEngineAPIError, match="UnsupportedMcpType"):
            await client.delete_mcp("proxy")

        responses["GetMcpServerDetail"] = (200, {"McpServer": _server("code")})
        responses["DeleteMcpServer"] = (200, {"Result": True})
        assert await client.delete_mcp("code")

    assert [call[2]["Action"] for call in calls] == [
        "GetMcpServerDetail",
        "GetMcpServerDetail",
        "DeleteMcpServer",
    ]
    assert calls[-1][3]["json"] == {"McpServerId": "code", "Region": "cn-beijing-6"}


@pytest.mark.asyncio
async def test_delete_requires_confirmation_in_response(transport):
    _, responses = transport
    responses["GetMcpServerDetail"] = (200, {"McpServer": _server("code")})
    responses["DeleteMcpServer"] = (200, {"Result": False, "RequestId": "request-delete"})

    with pytest.raises(AgentEngineAPIError, match="DeleteUnconfirmed") as exc:
        await ConsoleMCPClient(region="pre-online").delete_mcp("code")

    assert exc.value.details["request_id"] == "request-delete"


@pytest.mark.asyncio
async def test_dry_run_skips_discovery_and_transport_and_hides_environment(monkeypatch, transport):
    calls, _ = transport

    def unexpected_probe(*args, **kwargs):
        pytest.fail("dry-run should never probe an endpoint")

    monkeypatch.setattr(AgentEngineClient, "_is_connectable", unexpected_probe)
    async with ConsoleMCPClient(dry_run=True) as client:
        with pytest.raises(DryRunExit) as exc:
            await client.create_mcp(
                {
                    "name": "sample",
                    "artifact_path": "ks3://<ks3-bucket>/mcps/sample/code_<dry-run>.zip",
                    "environment_variables": {"CONFIG": "test-private-value"},
                }
            )
        with pytest.raises(DryRunExit) as deletion:
            await client.delete_mcp("code")

    preview = exc.value.payload
    assert preview["action"] == "CreateMcpServer"
    assert preview["body"]["McpRuntimeConfig"]["Advanced"]["EnvironmentVariables"] == [
        {"Key": "CONFIG", "Value": "<redacted>"},
    ]
    assert "test-private-value" not in str(preview)
    assert "Authorization" not in preview["headers"]
    assert deletion.value.payload["action"] == "DeleteMcpServer"
    assert not calls


@pytest.mark.asyncio
async def test_signed_error_preserves_request_id_and_redacts_secrets(transport):
    _, responses = transport
    responses["CreateMcpServer"] = (
        403,
        {
            "RequestId": "request-forbidden",
            "Error": {"Code": "AccessDenied", "Message": "Denied test-access-key and test-value"},
        },
    )
    with pytest.raises(AgentEngineAPIError, match="AccessDenied") as exc:
        await ConsoleMCPClient(region="pre-online").create_mcp(
            {
                "name": "sample",
                "artifact_path": "ks3://test-bucket/path.zip",
                "environment_variables": {"CONFIG": "test-value"},
            }
        )

    assert exc.value.details["request_id"] == "request-forbidden"
    assert exc.value.message == "Denied <redacted> and <redacted>"
    assert exc.value.raw_code == "AccessDenied"
    assert exc.value.details["service"] == "mcp_console"
    assert exc.value.details["remote_error_code"] == "AccessDenied"
    assert exc.value.details["http_status"] == 403


@pytest.mark.asyncio
async def test_missing_credentials_has_structured_code_without_transport(transport, monkeypatch):
    calls, _ = transport
    for key in ("KSYUN_ACCESS_KEY", "KSYUN_SECRET_KEY", "KS3_ACCESS_KEY", "KS3_SECRET_KEY"):
        monkeypatch.delenv(key, raising=False)
    with pytest.raises(AgentEngineAPIError) as exc:
        await ConsoleMCPClient(region="pre-online").list_mcps()
    assert exc.value.raw_code == exc.value.details["remote_error_code"] == "MissingCredentials"
    assert exc.value.details["service"] == "mcp_console"
    assert not calls


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("http_status", "payload", "code"),
    [
        (502, {"Error": {"Code": "InternalError"}, "RequestID": "test-id"}, "InternalError"),
        (200, {"Code": "InvalidSignature", "RequestID": "test-id"}, "InvalidSignature"),
        (201, {"RequestID": "test-id"}, "InvalidResponse"),
        (200, ValueError("private response"), "InvalidResponse"),
        (200, [], "InvalidResponse"),
        (503, ValueError("private response"), 503),
    ],
)
async def test_create_errors_keep_http_status_and_request_id(transport, http_status, payload, code):
    _, responses = transport
    responses["CreateMcpServer"] = (http_status, payload)
    with pytest.raises(AgentEngineAPIError) as exc:
        await ConsoleMCPClient(region="pre-online").create_mcp(
            {"name": "sample", "artifact_path": "ks3://test-bucket/path.zip"}
        )
    assert exc.value.raw_code == code
    assert exc.value.details["service"] == "mcp_console"
    assert exc.value.details["http_status"] == http_status
    assert exc.value.details["action"] == "CreateMcpServer"
    if isinstance(payload, dict):
        assert exc.value.details["request_id"] == "test-id"
    assert "private response" not in str(exc.value)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "bad_url",
    [
        "https://[broken",
        "https://tools.example:bad-port",
        "https://example:fake-password@tools.example/mcp",
        "https://tools.example/mcp?Signature=fake-signature",
    ],
)
async def test_invalid_optional_url_does_not_lose_created_id(transport, bad_url):
    _, responses = transport
    server = _server("created", BaseUrl=bad_url, Tools=3)
    responses["CreateMcpServer"] = (200, {"McpServer": server})
    responses["GetMcpServerDetail"] = (
        200,
        {"McpServer": {**server, "InternalBaseUrl": "https://internal.example/mcp"}},
    )
    async with ConsoleMCPClient(region="pre-online") as client:
        result = await client.create_mcp(
            {"name": "sample", "artifact_path": "ks3://test-bucket/path.zip"}
        )
        detail = await client.get_mcp(result["mcp_id"])
    assert result["mcp_id"] == "created"
    assert result["tools"] == []
    assert result["endpoint"] is result["mcp_endpoint"] is None
    assert detail["mcp_endpoint"] == "https://internal.example/mcp"


@pytest.mark.asyncio
async def test_fresh_client_masks_runtime_values_on_list_and_detail(transport):
    _, responses = transport
    server = _server(
        "code",
        McpStatusMsg="Failed fake-runtime-value",
        McpRuntimeConfig={
            "Advanced": {
                "EnvironmentVariables": [{"Key": "SETTING", "Value": "fake-runtime-value"}]
            }
        },
    )
    responses["DescribeMcpServers"] = (200, {"McpServers": [dict(server)]})
    responses["GetMcpServerDetail"] = (200, {"McpServer": dict(server)})
    async with ConsoleMCPClient(region="pre-online") as client:
        listing = await client.list_mcps()
        detail = await client.get_mcp("code")
    assert listing["mcps"][0]["status_message"] == detail["status_message"] == "Failed <redacted>"
    assert "fake-runtime-value" not in str(detail)


@pytest.mark.asyncio
async def test_status_and_error_redact_echoed_values_after_creation(transport):
    _, responses = transport
    server = _server("created", McpStatusMsg="Failed fake-prefix-long-value")
    responses["CreateMcpServer"] = (200, {"McpServer": server})
    responses["GetMcpServerDetail"] = (
        200,
        {"McpServer": {**server, "McpStatus": "CREATE_FAILED"}},
    )
    async with ConsoleMCPClient(region="pre-online") as client:
        result = await client.create_mcp(
            {
                "name": "sample",
                "artifact_path": "ks3://test-bucket/path.zip",
                "environment_variables": {"A": "fake-prefix", "B": "fake-prefix-long-value"},
            }
        )
        detail = await client.get_mcp("created")
        assert result["status_message"] == detail["status_message"] == "Failed <redacted>"
        responses["GetMcpServerDetail"] = (
            403,
            {
                "Error": {"Code": "AccessDenied", "Message": "Denied fake-prefix-long-value"},
                "RequestId": "test-secret-key",
            },
        )
        with pytest.raises(AgentEngineAPIError) as exc:
            await client.get_mcp("created")
        assert exc.value.message == "Denied <redacted>"
        assert "test-secret-key" not in str(exc.value.details)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "message",
    [
        "Signature=fake-private-value",
        "Authorization: Bearer fake-private-value",
        "Failed https://files.example/file?token=fake-private-value",
        "API_KEY=fake-private-value",
    ],
)
async def test_error_and_status_hide_signed_data(transport, message):
    _, responses = transport
    responses["GetMcpServerDetail"] = (200, {"McpServer": _server("code", McpStatusMsg=message)})
    responses["DescribeMcpServers"] = (403, {"Code": "Forbidden", "Message": message})
    async with ConsoleMCPClient(region="pre-online") as client:
        detail = await client.get_mcp("code")
        with pytest.raises(AgentEngineAPIError) as exc:
            await client.list_mcps()
    assert "fake-private-value" not in str(detail)
    assert "fake-private-value" not in str(exc.value)


@pytest.mark.asyncio
async def test_mcp_name_lookup_requires_unambiguous_code_service(transport):
    _, responses = transport
    responses["DescribeMcpServers"] = (
        200,
        {"McpServers": [_server("first"), _server("same-name")], "RequestID": "request-list"},
    )
    client = ConsoleMCPClient(region="pre-online")
    with pytest.raises(AgentEngineAPIError, match="AmbiguousMcpName") as exc:
        await client.get_mcp_by_name("code-mcp")
    assert exc.value.details["request_id"] == "request-list"
    with pytest.raises(AgentEngineAPIError) as missing:
        await client.get_mcp_by_name("missing-name")
    assert missing.value.code == 404
    assert missing.value.details["service"] == "mcp_console"
    assert missing.value.details["request_id"] == "request-list"


@pytest.mark.parametrize(
    ("overrides", "error"),
    [
        ({"name_en": "-bad"}, "英文名称"),
        ({"artifact_path": "https://sample.example/archive.zip"}, "ks3://"),
        ({"enable_auth": True}, "--enable-auth"),
        ({"resources": {"cpu": "1.5"}}, "正整数"),
        ({"environment_variables": {"KEY": None}}, "字符串值"),
        ({"network": {"enable_public_access": False}}, "至少需要一种访问方式"),
    ],
)
def test_invalid_console_options(overrides, error):
    data = {"name": "sample", "artifact_path": "ks3://test-bucket/path.zip"}
    with pytest.raises(ValueError, match=error):
        validate_console_mcp_create({**data, **overrides})


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ('[{"name":"subtotal","inputSchema":{}},{"name":"tax"}]', ["subtotal", "tax"]),
        ([{"Name": "old"}, {"name": "new"}, "string", None, {"name": 3}], ["old", "new", "string"]),
        ('["legacy",{"Name":"mixed"}]', ["legacy", "mixed"]),
        ('{"name":"invalid"}', []),
        ("not JSON", []),
        ("null", []),
    ],
)
async def test_console_tools_from_json_and_legacy_lists(transport, raw, expected):
    _, responses = transport
    server = _server("code", Tools=raw)
    responses["DescribeMcpServers"] = (200, {"McpServers": [server]})
    responses["GetMcpServerDetail"] = (200, {"McpServer": server})
    async with ConsoleMCPClient(region="pre-online") as client:
        assert (await client.list_mcps())["mcps"][0]["tools"] == expected
        assert (await client.get_mcp_by_name("code-mcp"))["tools"] == expected


SDK_ID = "57070af1-08fd-4eb3-ab14-0e9c3141cbd1"
SDK_CODE = {"name": "example", "artifact_path": "ks3://example-bucket/path.zip"}


@pytest.mark.asyncio
async def test_sdk_code_lifecycle_uses_console_and_keeps_sdk_credentials(transport, monkeypatch):
    calls, responses = transport
    record = _server(SDK_ID, name="example", BaseUrl="https://tools.example.com")
    responses.update(
        CreateMcpServer=(200, {"McpServer": record}),
        DescribeMcpServers=(200, {"McpServers": [_server("other", mcp_type="Proxy"), record]}),
        GetMcpServerDetail=(200, {"McpServer": record}),
        DeleteMcpServer=(200, {"Result": True}),
    )
    async with AgentEngineClient(
        region="pre-online",
        base_url="https://engine.example",
        mcp_management_endpoint="https://management.example:8443/api",
        access_key="explicit-example",
        secret_key="example-only",
        timeout=17,
    ) as sdk:
        monkeypatch.setattr(sdk, "_action", lambda *_: pytest.fail("unexpected Engine request"))
        created = await sdk.create_mcp(
            {
                **SDK_CODE,
                "environment_variables": {"EMPTY": ""},
                "ks3": {"secret_key": "not-forwarded"},
            }
        )
        assert created["mcp_id"] == SDK_ID
        assert created["mcp_endpoint"] == "https://tools.example.com/mcp"
        assert (await sdk.get_mcp(SDK_ID))["status"] == "CREATE_SUCCESS"
        assert (await sdk.list_mcps(page_size=1)) == {"mcps": [created], "total": 1}
        assert (await sdk.get_mcp_by_name("example"))["mcp_id"] == SDK_ID
        with pytest.raises(ValueError, match="暂不支持更新"):
            await sdk.update_mcp(SDK_ID, SDK_CODE)
        assert await sdk.delete_mcp(SDK_ID)
    assert [query["Action"] for _, _, query, _ in calls] == [
        "CreateMcpServer",
        "GetMcpServerDetail",
        "DescribeMcpServers",
        "DescribeMcpServers",
        "GetMcpServerDetail",
        "GetMcpServerDetail",
        "DeleteMcpServer",
    ]
    for _, url, _, opts in calls:
        assert url.netloc == "management.example:8443" and url.path == "/api"
        assert opts["auth"].access_id == "explicit-example"
        assert opts["headers"]["X-KSC-CUSTOM-SOURCE"] == "pre"
        assert opts["timeout"] == 17
    assert "not-forwarded" not in str(calls[0][3]["json"])
    assert calls[0][3]["json"]["McpRuntimeConfig"]["Advanced"]["EnvironmentVariables"] == [
        {"Key": "EMPTY", "Value": ""}
    ]


@pytest.mark.asyncio
async def test_sdk_nested_payload_and_region_override(transport):
    calls, responses = transport
    responses["CreateMcpServer"] = (200, {"McpServer": _server(SDK_ID)})
    responses["GetMcpServerDetail"] = (200, {"McpServer": _server(SDK_ID)})
    responses["DeleteMcpServer"] = (200, {"Result": True})
    async with AgentEngineClient(base_url="https://example.com") as sdk:
        await sdk.create_mcp(
            {
                "Region": "pre-online",
                "DeploymentType": "Code",
                "Name": "nested",
                "CodeConfig": {"Path": SDK_CODE["artifact_path"], "SecretKey": "not-forwarded"},
                "Advanced": {"EnvironmentVariables": [{"Key": "MODE", "Value": "demo"}]},
                "Access": {"AuthType": "None"},
                "Resource": {"Cpu": 2, "Memory": 4},
                "Network": {
                    "EnableVpcAccess": True,
                    "EnablePublicAccess": False,
                    "SubnetId": "s",
                    "VpcId": "v",
                    "SecurityGroupId": "g",
                },
            }
        )
        await sdk.get_mcp(SDK_ID)
        await sdk.delete_mcp(SDK_ID)
    assert all(c[3]["headers"]["X-KSC-CUSTOM-SOURCE"] == "pre" for c in calls)
    body = calls[0][3]["json"]
    assert body["McpServerName"] == "nested" and body["AccessType"] == "Internal"
    assert body["NetworkConfig"] == {"SubnetId": "s", "VpcId": "v", "SecurityGroupId": "g"}
    assert body["McpRuntimeConfig"]["Resource"] == {"Cpu": 2, "Memory": 4}
    assert body["McpRuntimeConfig"]["Ks3Config"] == {"Path": SDK_CODE["artifact_path"]}
    assert body["McpRuntimeConfig"]["Advanced"]["EnvironmentVariables"] == [
        {"Key": "MODE", "Value": "demo"}
    ]


@pytest.mark.asyncio
async def test_sdk_explicit_engine_and_legacy_ids(transport, monkeypatch):
    sdk = AgentEngineClient(base_url="https://example.com")
    actions = []

    def action(name, params):
        actions.append(name)
        return {"mcps": [{"name": "demo"}], "deleted": True}

    monkeypatch.setattr(sdk, "_action", action)
    await sdk.create_mcp(SDK_CODE, source="engine")
    await sdk.get_mcp("mcp-123")
    await sdk.update_mcp("mcp-123", SDK_CODE)
    await sdk.delete_mcp("mcp-123")
    assert (await sdk.get_mcp_by_name("demo", source="engine"))["name"] == "demo"
    await sdk.get_mcp(SDK_ID, source="engine")
    assert actions == ["CreateMCP", "GetMCP", "UpdateMCP", "DeleteMCP", "ListMCPs", "GetMCP"]
    assert not transport[0]


@pytest.mark.asyncio
async def test_sdk_console_errors_never_retry_engine(transport, monkeypatch):
    calls, responses = transport
    responses["CreateMcpServer"] = (502, {"Code": "InternalError"})
    responses["DescribeMcpServers"] = (200, {"McpServers": []})
    sdk = AgentEngineClient(base_url="https://example.com")
    monkeypatch.setattr(sdk, "_action", lambda *_: pytest.fail("no fallback"))
    with pytest.raises(AgentEngineAPIError):
        await sdk.create_mcp(SDK_CODE)
    assert await sdk.get_mcp_by_name("absent") is None
    responses["DescribeMcpServers"] = (404, {"Code": "NotFound"})
    with pytest.raises(AgentEngineAPIError):
        await sdk.get_mcp_by_name("absent")
    assert len(calls) == 3


@pytest.mark.asyncio
async def test_sdk_dry_run_redacts_and_no_io(transport):
    sdk = AgentEngineClient(base_url="https://example.com", dry_run=True)
    with pytest.raises(DryRunExit) as exc:
        await sdk.create_mcp({**SDK_CODE, "env_vars": {"MODE": "hidden-example"}})
    assert exc.value.payload["action"] == "CreateMcpServer"
    assert "hidden-example" not in str(exc.value.payload)
    assert not transport[0]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "option",
    [
        {"enable_auth": True},
        {"scaling": {"min_replicas": 2}},
        {"env_vars": {"ENV": None}},
        {"Access": {"AuthType": "ApiKey"}},
        {"Scaling": {"MinReplicas": 2}},
    ],
)
async def test_sdk_rejects_unrepresentable_options_before_requests(transport, option):
    sdk = AgentEngineClient(base_url="https://example.com")
    with pytest.raises(ValueError):
        await sdk.create_mcp({**SDK_CODE, **option})
    assert not transport[0]


@pytest.mark.asyncio
async def test_sdk_isolated_control_client_never_changes_destination(transport, monkeypatch):
    sdk = AgentEngineClient(
        base_url="https://isolated.example",
        access_key="example",
        secret_key="example",
        allow_env_fallback=False,
    )
    monkeypatch.setattr(sdk, "_action", lambda action, _: {"action": action})
    assert (await sdk.create_mcp(SDK_CODE))["action"] == "CreateMCP"
    with pytest.raises(ValueError, match="隔离"):
        await sdk.list_mcps(source="console")
    assert not transport[0]


@pytest.mark.asyncio
async def test_sdk_route_and_page_validation(transport):
    sdk = AgentEngineClient(base_url="https://engine.example")
    with pytest.raises(ValueError, match="source"):
        await sdk.delete_mcp(SDK_ID, source="unexpected")
    with pytest.raises(ValueError, match="目标地域"):
        await sdk.delete_mcp("mcp-legacy", region="cn-shanghai-2")
    with pytest.raises(ValueError, match="page"):
        await sdk.list_mcps(page=0)
    with pytest.raises(ValueError, match="Code"):
        await sdk.create_mcp({"DeploymentType": "Container"}, source="console")
    assert not transport[0]


@pytest.mark.asyncio
async def test_sdk_fresh_client_detects_console_id_and_checks_type_before_delete(transport):
    calls, responses = transport
    responses["GetMcpServerDetail"] = (200, {"McpServer": _server(SDK_ID, mcp_type="Proxy")})
    async with AgentEngineClient(base_url="https://example.com") as sdk:
        with pytest.raises(AgentEngineAPIError) as exc:
            await sdk.delete_mcp(SDK_ID.upper(), region="pre-online")
        assert exc.value.raw_code == "UnsupportedMcpType"
    assert [c[2]["Action"] for c in calls] == ["GetMcpServerDetail"]
    assert calls[0][3]["headers"]["X-KSC-CUSTOM-SOURCE"] == "pre"
