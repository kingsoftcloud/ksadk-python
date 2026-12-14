import json
from types import SimpleNamespace

import pytest
from click.testing import CliRunner

from ksadk.api.client import AgentEngineAPIError
from ksadk.api.mcp_console import ConsoleMCPClient
from ksadk.cli import cmd_mcp
from ksadk.cli.ui import (
    configure_ui_runtime,
    current_output_mode,
    is_color_disabled,
    is_stdout_tty,
)
from ksadk.deployment.state import load_state, save_state

CONSOLE_ID = "a513366a-bcf6-4cbb-ae6d-cbb1b12d52a8"
DEPLOYED_ID = "b513366a-bcf6-4cbb-ae6d-cbb1b12d52a8"
OLD_ID = "mcp-20261109120000-ab12cd"
MCP_URL = "https://tools.example.com/mcp"
MANAGEMENT_URL = "https://control.example.com:8443/aicp/v1"


class _EngineStub(ConsoleMCPClient):
    def __init__(self, *, mcp_source, **kwargs):
        assert mcp_source == "engine"
        super().__init__(**kwargs)


def _service(mcp_id, name, **extra):
    return {
        "mcp_id": mcp_id,
        "name": name,
        "status": "CREATE_SUCCESS",
        "mcp_endpoint": MCP_URL,
        **extra,
    }


@pytest.fixture
def backend(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    backend = SimpleNamespace(
        rows={CONSOLE_ID: _service(CONSOLE_ID, "mcp-from-console")},
        calls=[],
        management_endpoints=[],
        create_status="CREATING",
        status_after_create="CREATE_SUCCESS",
        error_after_create=None,
        create_error=None,
        delete_error=None,
    )

    class FakeConsoleClient:
        def __init__(self, region, dry_run, management_endpoint=None):
            self.region = region
            self.dry_run = dry_run
            backend.management_endpoints.append(management_endpoint)

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_exc):
            return False

        async def create_mcp(self, data):
            backend.calls.append(("create", self.region, data))
            if backend.create_error:
                raise backend.create_error
            backend.rows[DEPLOYED_ID] = _service(
                DEPLOYED_ID, data["name"], status=backend.status_after_create, tools=["remote"]
            )
            return {"mcp_id": DEPLOYED_ID, "status": backend.create_status}

        async def list_mcps(self, region, page, page_size):
            backend.calls.append(("list", region, page, page_size))
            rows = list(backend.rows.values())
            start = (page - 1) * page_size
            return {"mcps": rows[start : start + page_size], "total": len(rows)}

        async def get_mcp(self, mcp_id):
            backend.calls.append(("detail", self.region, mcp_id))
            if mcp_id == DEPLOYED_ID:
                assert load_state(tmp_path)["mcp_id"] == mcp_id
                if backend.error_after_create:
                    raise backend.error_after_create
            return backend.rows[mcp_id]

        async def get_mcp_by_name(self, name, region):
            backend.calls.append(("name", region, name))
            return next(item for item in backend.rows.values() if item["name"] == name)

        async def delete_mcp(self, mcp_id):
            backend.calls.append(("delete", self.region, mcp_id))
            if backend.delete_error:
                raise backend.delete_error
            del backend.rows[mcp_id]
            return True

    monkeypatch.setattr("ksadk.api.mcp_console.ConsoleMCPClient", FakeConsoleClient)

    class Detector:
        def __init__(self, _path):
            pass

        def detect(self):
            return SimpleNamespace(
                is_valid=True, tools=["smoke"], entry_point="server.py", mcp_variable="mcp"
            )

    async def fake_build(**_kwargs):
        backend.calls.append(("build",))
        return SimpleNamespace(success=True), "ks3://example-bucket/smoke.zip"

    monkeypatch.setattr("ksadk.detection.mcp_detector.MCPDetector", Detector)
    monkeypatch.setattr(cmd_mcp, "_build_code_artifact", fake_build)
    return backend


def _invoke(*args, output="json"):
    output_mode = current_output_mode()
    no_color = is_color_disabled()
    stdout_is_tty = is_stdout_tty()
    try:
        return CliRunner().invoke(
            cmd_mcp.mcp,
            [*args, "--output", output],
            env={"AGENTENGINE_GLOBAL_DRY_RUN": None},
        )
    finally:
        configure_ui_runtime(
            output_mode=output_mode, no_color=no_color, stdout_is_tty=stdout_is_tty
        )


def _success(*args):
    result = _invoke(*args)
    assert result.exit_code == 0, result.output
    return json.loads(result.output)


def test_console_record_visible_without_local_state(backend):
    result = _success("list", "--region", "pre-online", "--size", "1")
    assert result["items"] == [
        {
            "id": CONSOLE_ID,
            "name": "mcp-from-console",
            "status": "CREATE_SUCCESS",
            "mcp_url": MCP_URL,
        }
    ]
    assert backend.calls == [("list", "pre-online", 1, 1)]

    result = _success("status", CONSOLE_ID, "--region", "pre-online")
    assert result["item"]["id"] == CONSOLE_ID
    assert result["item"]["auth_enabled"] is None
    assert backend.calls[-1] == ("detail", "pre-online", CONSOLE_ID)
    assert _success("status", "mcp-from-console")["item"]["id"] == CONSOLE_ID


def test_deploy_list_status_and_delete_reuse_console_id(backend, tmp_path, monkeypatch):
    (tmp_path / "agentengine.yaml").write_text(
        'name: my-tools\nname_en: my-tools-en\nenv_vars:\n  EMPTY: ""\n', encoding="utf-8"
    )
    result = _success("deploy", "--region", "pre-online")
    assert result["result"]["mcp_id"] == DEPLOYED_ID
    assert result["result"]["mcp_url"] == MCP_URL
    assert result["result"]["tools"] == ["remote"]
    assert load_state(tmp_path)["tools"] == ["remote"]
    assert backend.calls[1][2]["environment_variables"] == {"EMPTY": ""}
    assert backend.calls[1][2]["name_en"] == "my-tools-en"
    assert load_state(tmp_path)["mcp_source"] == "console"

    fresh_dir = tmp_path / "other"
    fresh_dir.mkdir()
    monkeypatch.chdir(fresh_dir)
    listed = _success("list", "--region", "pre-online", "--page", "2", "--size", "1")
    assert listed["items"][0]["id"] == DEPLOYED_ID
    monkeypatch.chdir(tmp_path)
    assert _success("status")["item"]["id"] == DEPLOYED_ID
    assert backend.calls[-1] == ("detail", "pre-online", DEPLOYED_ID)

    result = _invoke("deploy", "--no-cache")
    assert result.exit_code != 0
    assert "暂不支持更新" in json.loads(result.output)["error"]["message"]
    assert backend.calls.count(("build",)) == 1

    assert _success("delete", DEPLOYED_ID, "--yes")["result"]["deleted"] == [DEPLOYED_ID]
    assert backend.calls[-1] == ("delete", "pre-online", DEPLOYED_ID)
    assert not (tmp_path / ".agentengine.state").exists()
    assert [item["id"] for item in _success("list")["items"]] == [CONSOLE_ID]


@pytest.mark.parametrize(
    "args",
    [
        ("deploy",),
        ("list",),
        ("status", CONSOLE_ID),
        ("delete", CONSOLE_ID, "--yes"),
        ("destroy", CONSOLE_ID, "--yes"),
    ],
    ids=lambda args: args[0],
)
def test_console_commands_forward_management_endpoint(backend, args):
    _success(*args, "--region", "pre-online", "--management-endpoint", MANAGEMENT_URL)

    assert backend.management_endpoints == [MANAGEMENT_URL]


def test_deploy_rejects_invalid_management_endpoint_before_build(backend, tmp_path, monkeypatch):
    def unexpected_request(*args, **kwargs):
        pytest.fail("an invalid management endpoint should never send a request")

    monkeypatch.setattr("ksadk.api.mcp_console.ConsoleMCPClient", ConsoleMCPClient)
    monkeypatch.setattr("ksadk.api.mcp_console.requests.request", unexpected_request)

    result = _invoke(
        "deploy",
        "--management-endpoint",
        "https://fake-user:fake-password@control.example/api?token=fake-token",
    )

    assert result.exit_code != 0
    error = json.loads(result.output)["error"]
    assert error["code"] == "validation_error"
    assert "--management-endpoint" in error["message"]
    assert "fake-user" not in result.output
    assert "fake-password" not in result.output
    assert "fake-token" not in result.output
    assert backend.calls == []
    assert not load_state(tmp_path)


@pytest.mark.parametrize(
    "args", [("list", "--source", "engine"), ("deploy", "--artifact-type", "Container")]
)
def test_engine_routes_reject_management_endpoint(backend, args, monkeypatch):
    def unexpected_operation(*args, **kwargs):
        pytest.fail(
            "an engine route should reject the management endpoint before building or requesting"
        )

    monkeypatch.setattr("ksadk.api.AgentEngineClient", unexpected_operation)
    monkeypatch.setattr(cmd_mcp, "_build_container_artifact", unexpected_operation)

    result = _invoke(*args, "--management-endpoint", MANAGEMENT_URL)

    assert result.exit_code != 0
    assert "--management-endpoint" in json.loads(result.output)["error"]["message"]
    assert backend.calls == []
    assert backend.management_endpoints == []


def test_detail_timeout_after_creation_keeps_state(backend, tmp_path):
    backend.error_after_create = TimeoutError("detail timeout")
    result = _success("deploy", "--region", "pre-online")
    assert result["result"]["status"] == "CREATING"
    assert result["result"]["mcp_id"] == DEPLOYED_ID
    assert load_state(tmp_path)["mcp_id"] == DEPLOYED_ID


def test_create_transport_error_suggests_list_before_retry(backend, tmp_path):
    backend.create_error = AgentEngineAPIError("TransportError", "create timeout")
    result = _invoke("deploy", "--region", "pre-online")
    assert result.exit_code != 0
    assert "ksadk mcp list --region pre-online" in result.output
    assert not load_state(tmp_path)
    assert [call[0] for call in backend.calls] == ["build", "create"]


def test_failed_runtime_deployment_keeps_id_and_returns_error(backend, tmp_path):
    backend.status_after_create = "CREATE_FAILED"
    result = _invoke("deploy")
    assert result.exit_code != 0
    assert json.loads(result.output)["error"]["details"]["mcp_id"] == DEPLOYED_ID
    assert load_state(tmp_path)["mcp_id"] == DEPLOYED_ID


def test_unknown_detail_does_not_hide_creation_failure(backend, tmp_path):
    backend.create_status = "CREATE_FAILED"
    backend.status_after_create = "UNKNOWN"
    result = _invoke("deploy")
    assert result.exit_code != 0
    assert json.loads(result.output)["error"]["details"]["status"] == "CREATE_FAILED"
    assert load_state(tmp_path)["mcp_id"] == DEPLOYED_ID


@pytest.mark.parametrize(
    ("code", "status", "exit_code", "category"),
    [
        ("ServerError", 502, 6, "remote_error"),
        ("InvalidResponse", 200, 6, "remote_error"),
        ("MissingCredentials", None, 4, "auth_error"),
        ("Forbidden", 403, 4, "auth_error"),
        ("InvalidSignature", 200, 4, "auth_error"),
    ],
)
def test_console_create_failure_recovery(backend, code, status, exit_code, category):
    details = {"service": "mcp_console", "remote_error_code": code}
    if status is not None:
        details["http_status"] = status
    backend.create_error = AgentEngineAPIError(code, "request failed", details=details)
    result = _invoke("deploy", "-r", "pre-online", "--management-endpoint", MANAGEMENT_URL)
    assert result.exit_code == exit_code, result.output
    assert json.loads(result.output)["error"]["code"] == category
    assert ("mcp list --region pre-online --management-endpoint" in result.output) == (
        category == "remote_error"
    )
    assert [call[0] for call in backend.calls] == ["build", "create"]


def test_console_not_found_keeps_http_status_with_string_code(backend, monkeypatch):
    async def missing(*args):
        raise AgentEngineAPIError(
            "NotFound", "absent", details={"service": "mcp_console", "http_status": 404}
        )

    monkeypatch.setattr("ksadk.api.mcp_console.ConsoleMCPClient.get_mcp", missing)
    result = _invoke("status", CONSOLE_ID)
    assert result.exit_code == 3
    assert json.loads(result.output)["error"]["code"] == "resolution_error"


def test_create_preserves_remote_id_when_local_save_fails(backend, monkeypatch):
    def fail_save(*args):
        raise PermissionError("cannot write")

    monkeypatch.setattr("ksadk.deployment.state.save_state", fail_save)
    result = _invoke("deploy", "-r", "pre-online", "--management-endpoint", MANAGEMENT_URL)
    assert result.exit_code != 0
    assert json.loads(result.output)["error"]["details"]["mcp_id"] == DEPLOYED_ID
    assert f"mcp status {DEPLOYED_ID} --region pre-online --management-endpoint" in result.output
    assert [call[0] for call in backend.calls] == ["build", "create"]


def test_endpoint_write_failure_does_not_erase_created_id(backend, tmp_path, monkeypatch):
    import yaml

    original = yaml.dump

    def fail_second_write(data, stream, **kwargs):
        if data.get("mcp_endpoint"):
            stream.write("truncated")
            raise OSError("disk full")
        return original(data, stream, **kwargs)

    monkeypatch.setattr(yaml, "dump", fail_second_write)
    result = _success("deploy")
    assert result["result"]["mcp_url"] == MCP_URL
    assert load_state(tmp_path)["mcp_id"] == DEPLOYED_ID
    assert len(list(tmp_path.glob(".agentengine.state*"))) == 1
    assert _invoke("deploy").exit_code != 0
    assert backend.calls.count(("build",)) == 1


@pytest.mark.parametrize(
    "config",
    ["env_vars: [example-value", "env_vars: []", "resources: wrong", "name: 42", "- item"],
)
def test_bad_config_rejected_before_build(backend, tmp_path, config):
    (tmp_path / "ksadk.yaml").write_text(config, encoding="utf-8")
    result = _invoke("deploy")
    assert result.exit_code != 0
    assert json.loads(result.output)["error"]["code"] == "validation_error"
    assert "example-value" not in result.output
    assert backend.calls == []


def test_create_rejects_unsupported_options_before_build(backend):
    result = _invoke("deploy", "--enable-auth")
    assert result.exit_code != 0
    assert "--enable-auth" in json.loads(result.output)["error"]["message"]
    assert backend.calls == []


def test_delete_error_keeps_matched_state(backend, tmp_path):
    save_state(
        tmp_path,
        {"type": "mcp", "mcp_source": "console", "mcp_id": CONSOLE_ID, "region": "pre-online"},
    )
    backend.delete_error = AgentEngineAPIError(
        403, "permission denied", details={"request_id": "test-request"}
    )
    result = _invoke("delete", CONSOLE_ID, "--yes")
    assert result.exit_code != 0
    assert "test-request" in result.output
    assert backend.calls == [("delete", "pre-online", CONSOLE_ID)]
    assert load_state(tmp_path)["mcp_id"] == CONSOLE_ID


@pytest.mark.parametrize("endpoint_args", [(), ("--management-endpoint", " \t ")])
def test_explicit_legacy_id_with_console_state_routes_to_engine(
    backend, tmp_path, monkeypatch, endpoint_args
):
    save_state(
        tmp_path,
        {"type": "mcp", "mcp_source": "console", "mcp_id": CONSOLE_ID, "region": "pre-online"},
    )

    class FakeEngineClient:
        def __init__(self, *, region, dry_run, mcp_source):
            assert mcp_source == "engine"
            backend.calls.append(("engine", region, dry_run))

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_exc):
            return False

        async def get_mcp(self, mcp_id):
            return _service(mcp_id, "legacy")

    monkeypatch.setattr("ksadk.api.AgentEngineClient", FakeEngineClient)
    result = _success("status", OLD_ID, "--region", "cn-beijing-6", *endpoint_args)
    assert result["item"]["id"] == OLD_ID
    assert backend.calls == [("engine", "cn-beijing-6", False)]


@pytest.mark.parametrize("source", ["engine", "console"])
def test_status_by_project_name_uses_saved_id_and_route(backend, tmp_path, monkeypatch, source):
    monkeypatch.setenv("KSYUN_REGION", "cn-shanghai-2")
    state = {"type": "mcp", "name": "demo", "region": "pre-online", "mcp_id": OLD_ID}
    if source == "console":
        state.update(mcp_id=CONSOLE_ID, mcp_source="console")
    save_state(tmp_path, state)

    class EngineClient(_EngineStub):
        async def get_mcp(self, mcp_id):
            backend.calls.append(("engine", self.logical_region, mcp_id))
            return _service(mcp_id, "demo")

    monkeypatch.setattr("ksadk.api.AgentEngineClient", EngineClient)
    backend.rows[CONSOLE_ID] = _service(CONSOLE_ID, "demo")
    result = _success("status", "demo")
    assert result["item"]["id"] == state["mcp_id"]
    operation = "detail" if source == "console" else "engine"
    assert backend.calls == [(operation, "pre-online", state["mcp_id"])]

    # A caller choosing another source or region wants its namesake, not the local ID.
    override = ("--source", "console") if source == "engine" else ("--region", "cn-shanghai-2")
    _success("status", "demo", *override)
    assert backend.calls[-1] == ("name", "cn-shanghai-2", "demo")


def test_status_never_replaces_forbidden_engine_id_with_namesake(backend, monkeypatch):
    class EngineClient(_EngineStub):
        async def get_mcp(self, mcp_id):
            raise AgentEngineAPIError(403, "Forbidden")

        async def get_mcp_by_name(self, name, region):
            pytest.fail("an ID error must not trigger a name lookup")

    monkeypatch.setattr("ksadk.api.AgentEngineClient", EngineClient)
    result = _invoke("status", OLD_ID)
    assert result.exit_code != 0
    assert json.loads(result.output)["error"]["code"] == "auth_error"


@pytest.mark.parametrize("command", ["status", "delete"])
def test_console_uuid_case_preserves_project_route(backend, tmp_path, monkeypatch, command):
    monkeypatch.setenv("KSYUN_REGION", "cn-shanghai-2")
    save_state(
        tmp_path,
        {"type": "mcp", "mcp_id": CONSOLE_ID, "mcp_source": "console", "region": "pre-online"},
    )
    if command == "status":
        _success(command, CONSOLE_ID.upper())
        assert backend.calls == [("detail", "pre-online", CONSOLE_ID)]
    else:
        result = _success(command, CONSOLE_ID.upper(), "--yes")
        assert result["result"]["deleted"] == [CONSOLE_ID.upper()]
        assert backend.calls == [("delete", "pre-online", CONSOLE_ID)]
        assert not load_state(tmp_path)


@pytest.mark.parametrize(
    ("state_fields", "args"),
    [
        ({"mcp_source": "console"}, ("--region", "cn-shanghai-2")),
        ({"mcp_source": "engine"}, ("--source", "console")),
        ({"mcp_source": "console", "mcp_id": DEPLOYED_ID, "name": CONSOLE_ID}, ()),
    ],
)
def test_delete_never_matches_project_by_name_or_other_route(
    backend, tmp_path, monkeypatch, state_fields, args
):
    monkeypatch.setenv("KSYUN_REGION", "cn-shanghai-2")
    state = {"type": "mcp", "region": "pre-online", "mcp_id": CONSOLE_ID, **state_fields}
    save_state(tmp_path, state)
    _success("delete", CONSOLE_ID, "--yes", *args)
    assert backend.calls == [("delete", "cn-shanghai-2", CONSOLE_ID)]
    assert load_state(tmp_path) == state


def test_delete_preserves_case_of_non_uuid_ids(backend, tmp_path):
    state = {"type": "mcp", "mcp_source": "console", "mcp_id": "case-sensitive"}
    save_state(tmp_path, state)
    backend.rows["CASE-SENSITIVE"] = _service("CASE-SENSITIVE", "other")
    _success("delete", "CASE-SENSITIVE", "--yes")
    assert load_state(tmp_path) == state


@pytest.mark.parametrize("targets", [(CONSOLE_ID, OLD_ID), (OLD_ID, CONSOLE_ID)])
@pytest.mark.parametrize("flag", ["--yes", "--dry-run"])
def test_batch_delete_validates_all_routes_before_use(backend, targets, flag):
    result = _invoke("delete", *targets, "--management-endpoint", MANAGEMENT_URL, flag)
    assert result.exit_code != 0
    assert json.loads(result.output)["error"]["code"] == "validation_error"
    assert backend.management_endpoints == []
    assert backend.calls == []


def test_mixed_delete_keeps_partial_remote_failure_details(backend, tmp_path, monkeypatch):
    class EngineClient(_EngineStub):
        async def delete_mcp(self, mcp_id):
            backend.calls.append(("engine", self.logical_region, mcp_id))
            return True

    monkeypatch.setattr("ksadk.api.AgentEngineClient", EngineClient)
    monkeypatch.setenv("KSYUN_REGION", "cn-shanghai-2")
    state = {"type": "mcp", "mcp_source": "console", "mcp_id": CONSOLE_ID, "region": "pre-online"}
    save_state(tmp_path, state)
    backend.delete_error = AgentEngineAPIError(403, "Forbidden")
    result = _invoke("delete", CONSOLE_ID, OLD_ID, "--yes")
    assert result.exit_code != 0
    details = json.loads(result.output)["error"]["details"]
    assert details["deleted"] == [OLD_ID]
    assert details["failed"] == [CONSOLE_ID]
    assert backend.calls == [
        ("delete", "pre-online", CONSOLE_ID),
        ("engine", "cn-shanghai-2", OLD_ID),
    ]
    assert load_state(tmp_path) == state


def test_batch_delete_dry_run_includes_all_redacted_requests(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("AGENTENGINE_SERVER_URL", "https://engine.example.com")
    monkeypatch.setenv("KSADK_AICP_ENDPOINT_MODE", "public")
    monkeypatch.setenv("KSYUN_ACCESS_KEY", "fake-access")
    monkeypatch.setenv("KSYUN_SECRET_KEY", "fake-secret")
    monkeypatch.setenv("KSYUN_REGION", "cn-shanghai-2")
    save_state(
        tmp_path,
        {"type": "mcp", "mcp_id": CONSOLE_ID, "mcp_source": "console", "region": "pre-online"},
    )
    monkeypatch.setattr(
        "requests.Session.request", lambda *args, **kwargs: pytest.fail("unexpected request")
    )
    single = _success("delete", CONSOLE_ID, "--dry-run")
    assert "requests" not in single
    result = _success("destroy", CONSOLE_ID, OLD_ID, "--dry-run")
    assert result["request"] == single["request"] == result["requests"][0]
    first, second = result["requests"]
    assert first["body"]["McpServerId"] == CONSOLE_ID
    assert first["headers"]["X-KSC-CUSTOM-SOURCE"] == "pre"
    assert second["body"]["Id"] == OLD_ID
    assert "X-KSC-CUSTOM-SOURCE" not in second["headers"]
    assert "fake-access" not in json.dumps(result)
    assert "fake-secret" not in json.dumps(result)

    text = _invoke("delete", OLD_ID, CONSOLE_ID, "--dry-run", output="pretty")
    assert text.exit_code == 0, text.output
    assert text.output.index(OLD_ID) < text.output.index(CONSOLE_ID)
    assert "fake-access" not in text.output
    assert load_state(tmp_path)["mcp_id"] == CONSOLE_ID


def test_build_reports_probed_tool_names(backend, monkeypatch):
    async def build(**kwargs):
        return SimpleNamespace(artifact_path=None, metadata={"tools": ["dynamic"]}), "demo.zip"

    monkeypatch.setattr(cmd_mcp, "_build_code_artifact", build)
    assert _success("build")["result"]["tools"] == ["dynamic"]
