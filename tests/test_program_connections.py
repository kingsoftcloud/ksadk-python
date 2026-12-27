"""Signed CLI and Studio connections do not redeem a browser credential."""

import json
import threading
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
import requests
import websockets
from click.testing import CliRunner

from ksadk.cli import ui
from ksadk.cli.cmd_dashboard import dashboard_open
from ksadk.cli.cmd_openclaw import channel_doctor, gateway_doctor, gateway_open, gateway_ws_url
from ksadk.openclaw_gateway import OpenClawGatewayClient, OpenClawGatewayError
from ksadk.studio.cloud import AccountCloudAgentReference, DirectAgentEngineCloudDeploymentGateway
from ksadk.studio.errors import StudioError

AGENT = "ar-example"
HOST = AGENT + ".example.test"
LINK = f"http://{HOST}/s/p2_example"
WS_URL = f"wss://{HOST}/s/program/openclaw"


@pytest.fixture
def control(monkeypatch, tmp_path, request):
    status = getattr(request, "param", "RUNNING")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("AGENTENGINE_SERVER_URL", "https://aicp.example.test")
    monkeypatch.setenv("KSYUN_ACCESS_KEY", "example-access")
    monkeypatch.setenv("KSYUN_SECRET_KEY", "example-secret")
    monkeypatch.setattr("ksadk.identity.resolve_identity", lambda **_: None)
    monkeypatch.setattr("webbrowser.open", lambda url: pytest.fail("unexpected browser launch"))
    requests_seen = []
    caller_thread = threading.current_thread()

    def send(session, request, **kwargs):
        assert request.method == "POST"
        assert request.headers["Authorization"].startswith("AWS4-HMAC-SHA256 ")
        action = parse_qs(urlsplit(request.url).query)["Action"][0]
        body = json.loads(request.body)
        if action == "GetAgent":
            data = {
                "AgentId": AGENT,
                "Name": "example",
                "Status": status,
                "Framework": "openclaw",
                "Endpoint": f"http://{HOST}",
            }
        elif action == "CheckIamRole":
            data = {"HasPermission": True}
        else:
            assert action == "CreateDashboardAccessLink"
            requests_seen.append(body)
            if body["LinkType"] == "openclaw-wss":
                if status == "UPDATING":
                    pytest.fail("Browser commands must not request a WSS ticket during updates")
                data = {
                    "AgentId": AGENT,
                    "Ticket": f"fixture-{len(requests_seen)}",
                    "WsUrl": WS_URL,
                    "ExpiresAt": 2000000000,
                }
            elif body["LinkType"] == "studio-mcp":
                assert threading.current_thread() is not caller_thread
                data = {
                    "AgentId": AGENT,
                    "Ticket": f"fixture-{len(requests_seen)}",
                    "Origin": f"https://{HOST}",
                    "ExpiresAt": 2000000000,
                }
            else:
                data = {"AccessUrl": LINK, "LinkId": "p2_example", "ExpiresAt": "2030-01-01"}
        response = requests.Response()
        response.status_code = 200
        response._content = json.dumps({"Code": 0, "Data": data}).encode()
        return response

    monkeypatch.setattr(requests.Session, "send", send)
    return requests_seen


def _invoke_json(command, *args):
    mode = ui.current_output_mode()
    no_color = ui.is_color_disabled()
    tty = ui.is_stdout_tty()
    try:
        return CliRunner().invoke(command, [AGENT, "--output", "json", *args])
    finally:
        ui.configure_ui_runtime(output_mode=mode, no_color=no_color, stdout_is_tty=tty)


@pytest.mark.parametrize("control", ["RUNNING", "UPDATING"], indirect=True)
@pytest.mark.parametrize("command", [dashboard_open, gateway_open, gateway_ws_url])
def test_web_commands_only_issue_links_for_the_browser(control, command):
    args = [] if command is gateway_ws_url else ["--no-open"]
    if command is dashboard_open:
        args.extend(["--path", "/workspace", "--expires-seconds", "900", "--force-new"])
    result = _invoke_json(command, *args)
    assert result.exit_code == 0, (result.exception, result.output)
    assert len(control) == 1
    assert control[0]["LinkType"] == "private"
    assert LINK in result.output
    payload = json.loads(result.stdout)
    if command is dashboard_open:
        assert control[0]["Path"] == "/workspace"
        assert control[0]["ExpiresSeconds"] == 900
        assert control[0]["ForceNew"] is True
    else:
        assert payload["ws_url"] == WS_URL
        assert payload["auth_mode"] == "openclaw-wss"


@pytest.mark.parametrize("control", ["STOPPED", "DELETING"], indirect=True)
@pytest.mark.parametrize("command", [gateway_open, gateway_ws_url])
def test_gateway_urls_reject_blocked_instances_before_issuing_links(control, command):
    result = _invoke_json(command)
    assert result.exit_code != 0
    assert not control
    assert json.loads(result.stdout)["error"]["details"]["status"] in {"STOPPED", "DELETING"}


@pytest.fixture
def gateway_socket(monkeypatch, request):
    methods = getattr(request, "param", ["web.login.start", "web.login.wait"])
    handshakes = []
    frames = []

    class Socket:
        reply = {"type": "event", "event": "connect.challenge", "payload": {"nonce": "example"}}

        async def recv(self):
            return json.dumps(self.reply)

        async def send(self, data):
            frame = json.loads(data)
            frames.append(frame)
            payload = {"method": frame["method"]}
            if frame["method"] == "connect":
                payload = {"features": {"methods": methods}}
            elif frame["method"] == "channels.status":
                payload = {"weixin": {"configured": True}}
            self.reply = {
                "type": "res",
                "id": frame["id"],
                "ok": True,
                "payload": payload,
            }

        async def close(self):
            pass

    async def connect(url, *, extra_headers, **kwargs):
        assert url == WS_URL
        supplied = extra_headers
        headers = dict(supplied)
        # websockets constructs the next request from the same headers on a 3xx.
        assert "X-AgentEngine-Connection-Ticket" not in dict(supplied)
        assert headers["Origin"] == f"https://{HOST}"
        assert "Cookie" not in headers
        handshakes.append(headers["X-AgentEngine-Connection-Ticket"])
        return Socket()

    monkeypatch.setattr(websockets, "connect", connect)
    return handshakes, frames


@pytest.mark.parametrize("command", [gateway_doctor, channel_doctor])
def test_doctors_report_ticket_handshake_in_json(control, gateway_socket, command):
    args = ["--channel", "weixin"] if command is channel_doctor else []
    result = _invoke_json(command, *args)
    assert result.exit_code == 0, (result.exception, result.output)
    payload = json.loads(result.stdout)
    assert payload["ok"] is True
    assert [item["LinkType"] for item in control] == ["private", "openclaw-wss"]
    assert [check for check in payload["checks"] if check["name"].endswith("_ws_handshake")] == [
        {"name": "ticket_ws_handshake", "ok": True, "methods": 2}
    ]


@pytest.mark.parametrize("gateway_socket", [["status", "sessions.list"]], indirect=True)
@pytest.mark.parametrize("command", [gateway_doctor, channel_doctor])
def test_private_doctor_distinguishes_permissions_from_connectivity(
    control, gateway_socket, command
):
    _, frames = gateway_socket
    result = _invoke_json(command)
    payload = json.loads(result.stdout)
    checks = {item["name"]: item for item in payload["checks"]}
    assert checks["ticket_ws_handshake"]["ok"]
    assert "gateway_connectivity" not in checks
    if command is gateway_doctor:
        assert payload["ok"] and checks["gateway_rpc"]["ok"]
        assert [frame["method"] for frame in frames] == ["connect", "status"]
    else:
        assert not payload["ok"] and not checks["channel_access"]["ok"]
        assert [frame["method"] for frame in frames] == ["connect"]


async def test_reconnect_uses_fresh_handshake_credentials_and_preserves_gateway_rpc(
    control, gateway_socket
):
    handshakes, frames = gateway_socket
    async with OpenClawGatewayClient(region="example", agent_id=AGENT) as gateway:
        await gateway.connect()
        assert await gateway.channels_status() == {"weixin": {"configured": True}}
        assert await gateway.config_get() == {"method": "config.get"}
        assert await gateway.config_apply(config={}, base_hash="example") == {
            "method": "config.apply"
        }
        await gateway.close()
        await gateway.connect()
        assert handshakes == ["fixture-1", "fixture-2"]
        assert all(x["LinkType"] == "openclaw-wss" and x["AgentId"] == AGENT for x in control)
        assert "fixture-" not in json.dumps(frames)
        assert "fixture-" not in repr(gateway.connection_info)


async def test_studio_preserves_mcp_wait_fields_errors_and_extensions_without_browser_session(
    control,
    monkeypatch,
):
    actions = [
        "GetMcpAuthorizationWait",
        "OpenMcpAuthorization",
        "RetryMcpAuthorization",
        "RetryMcpConnection",
        "CancelMcpAuthorizationWait",
    ]
    payload = {
        "SessionId": "session",
        "WaitId": "wait",
        "ExpectedRevision": 2,
        "IdempotencyKey": "resume",
    }
    result = {"Revision": 3, "Extensions": {"customValue": True}}
    requests_seen = []

    async def respond(transport, request):
        assert request.method == "POST"
        assert "cookie" not in request.headers
        assert (
            request.headers["X-AgentEngine-Connection-Ticket"]
            == f"fixture-{len(requests_seen) + 1}"
        )
        assert json.loads(request.content) == {**payload, "AgentId": AGENT}
        requests_seen.append(str(request.url))
        if len(requests_seen) > len(actions):
            status = 404 if len(requests_seen) == 6 else 409
            reason = "WAIT_NOT_FOUND" if status == 404 else "REVISION_CONFLICT"
            return httpx.Response(status, json={"Code": status, "ReasonCode": reason})
        return httpx.Response(200, json={"Code": 0, "Data": result})

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", respond)
    studio = DirectAgentEngineCloudDeploymentGateway(region="example")
    deployment = AccountCloudAgentReference(agent_id=AGENT)
    for action in actions:
        assert (
            await studio.shared_web_action(deployment, action, {**payload, "AgentId": "other"})
            == result
        )
    for status in (404, 409):
        with pytest.raises(StudioError) as error:
            await studio.shared_web_action(deployment, actions[-1], payload)
        assert error.value.status_code == status
    assert requests_seen == [
        f"https://{HOST}/s/program/mcp/{action}" for action in [*actions, actions[-1], actions[-1]]
    ]
    assert len(control) == len(requests_seen)
    assert all(x["LinkType"] == "studio-mcp" and x["AgentId"] == AGENT for x in control)


async def test_studio_retries_with_a_fresh_ticket_after_timeout(control, monkeypatch):
    tickets = []

    async def respond(transport, request):
        tickets.append(request.headers["X-AgentEngine-Connection-Ticket"])
        return httpx.Response(200, json={"Code": 0, "Data": {"Revision": len(tickets)}})

    def timeout(*args, **kwargs):
        raise requests.Timeout("private transport detail")

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", respond)
    studio = DirectAgentEngineCloudDeploymentGateway(region="example")
    deployment = AccountCloudAgentReference(agent_id=AGENT)
    args = (deployment, "GetMcpAuthorizationWait", {"WaitId": "wait"})
    assert await studio.shared_web_action(*args) == {"Revision": 1}

    with monkeypatch.context() as failed_request:
        failed_request.setattr(requests.Session, "send", timeout)
        with pytest.raises(StudioError) as error:
            await studio.shared_web_action(*args)
    assert error.value.status_code == 502
    assert error.value.code == "CLOUD_GATEWAY_UNAVAILABLE"
    assert "private transport detail" not in str(error.value)
    assert tickets == ["fixture-1"]

    assert await studio.shared_web_action(*args) == {"Revision": 2}
    assert tickets == ["fixture-1", "fixture-2"]


@pytest.fixture
def failed_issuance(control, monkeypatch):
    send = requests.Session.send

    def fail_with(content, status=200):
        def respond(session, request, **kwargs):
            response = send(session, request, **kwargs)
            if json.loads(request.body).get("LinkType") in ("openclaw-wss", "studio-mcp"):
                response.status_code = status
                response._content = content
            return response

        monkeypatch.setattr(requests.Session, "send", respond)

    return fail_with


@pytest.mark.parametrize("command", [gateway_doctor, channel_doctor])
@pytest.mark.parametrize("status", [200, 502])
def test_doctor_does_not_print_a_truncated_ticket(failed_issuance, command, status):
    failed_issuance(b'{"Data":{"Ticket":"partial-ticket"', status)
    args = ["--channel", "weixin"] if command is channel_doctor else []
    result = _invoke_json(command, *args)
    assert "partial-ticket" not in result.output
    checks = json.loads(result.stdout)["checks"]
    assert any(check["name"] == "gateway_connectivity" and not check["ok"] for check in checks)


def _studio_issuance(*, ticket="fixture", origin=f"https://{HOST}", agent_id=AGENT):
    data = {"AgentId": agent_id, "Ticket": ticket, "Origin": origin}
    return json.dumps({"Code": 0, "Data": data}).encode()


@pytest.mark.parametrize(
    "body",
    [
        b'{"Data":{"Ticket":"partial-ticket"',
        b'{"Error":{"Message":"denied"}}',
        b"[]",
        _studio_issuance(agent_id="ar-other"),
        _studio_issuance(ticket=123),
        _studio_issuance(origin=f"https://{HOST}:bad"),
        _studio_issuance(origin=f"https://{HOST}:65536"),
        _studio_issuance(origin=f"https://{HOST}:0"),
    ],
)
async def test_studio_maps_ticket_issuance_errors_to_502(failed_issuance, monkeypatch, body):
    async def unexpected_request(*args, **kwargs):
        pytest.fail("Invalid connection details must not reach the Gateway")

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", unexpected_request)
    failed_issuance(body)
    studio = DirectAgentEngineCloudDeploymentGateway(region="example")
    with pytest.raises(StudioError) as error:
        await studio.shared_web_action(
            AccountCloudAgentReference(agent_id=AGENT),
            "GetMcpAuthorizationWait",
            {"WaitId": "wait"},
        )
    assert error.value.status_code == 502
    assert error.value.code == "CLOUD_GATEWAY_UNAVAILABLE"
    assert "partial-ticket" not in str(error.value)


@pytest.mark.parametrize(
    "ticket, authority", [(123, HOST), ("valid", f"{HOST}:bad"), ("valid", f"{HOST}:0")]
)
async def test_openclaw_rejects_malformed_ticket_before_connecting(
    failed_issuance, monkeypatch, ticket, authority
):
    async def unexpected(*args, **kwargs):
        pytest.fail("Invalid connection details reached the socket")

    monkeypatch.setattr(websockets, "connect", unexpected)
    data = {"AgentId": AGENT, "Ticket": ticket, "WsUrl": f"wss://{authority}/s/program/openclaw"}
    failed_issuance(json.dumps({"Code": 0, "Data": data}).encode())
    async with OpenClawGatewayClient(region="example", agent_id=AGENT) as gateway:
        with pytest.raises(OpenClawGatewayError, match="Invalid OpenClaw"):
            await gateway.connect()


async def test_handshake_type_error_does_not_retry_ticket(monkeypatch, control):
    attempts = []

    async def connect(url, *, additional_headers, **kwargs):
        attempts.append(dict(additional_headers))
        raise TypeError("handshake failed")

    monkeypatch.setattr(websockets, "connect", connect)
    async with OpenClawGatewayClient(region="example", agent_id=AGENT) as gateway:
        with pytest.raises(TypeError, match="handshake failed"):
            await gateway.connect()
    assert len(attempts) == 1
