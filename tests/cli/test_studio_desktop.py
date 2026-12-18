import base64
import hashlib
import io
import json
import os
import subprocess
import sys
from pathlib import Path

import click
import pytest
from click.testing import CliRunner

from ksadk.cli import studio_desktop as desktop
from ksadk.cli import studio_install as install
from ksadk.cli.cmd_studio import studio


@pytest.mark.parametrize(
    "arg",
    [
        "--no-open",
        "-p",
        "--port=8000",
        "--env-file",
        "--codex-proxy",
        "--background-connection-ref",
        "--background-e2b-domain",
    ],
)
def test_retired_arguments_fail_before_discovery(arg, monkeypatch):
    monkeypatch.setattr(desktop, "detect", lambda target: pytest.fail("application discovery"))
    result = CliRunner().invoke(studio, [arg, "private-fixture"])
    assert result.exit_code == 2
    assert "0.8.10" in result.output and "private-fixture" not in result.output


def test_offline_doctor_never_loads_project(tmp_path):
    (tmp_path / ".agentkit").mkdir()
    (tmp_path / ".agentkit/settings.yaml").write_text("[invalid")
    (tmp_path / ".env").write_text("TEST_SECRET=private-fixture")
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            "import sys; from ksadk.cli import main; sys.argv=['ksadk','studio','--doctor']; "
            "exec('try: main()\\nfinally: assert not any(k in sys.modules for k in "
            '["ksadk.studio.api", "ksadk.project.configuration", "ksadk.cli.cmd_web"])\')',
        ],
        cwd=tmp_path,
        env={**os.environ, "PYTHONPATH": str(Path(__file__).resolve().parents[2])},
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stderr
    assert "AgentKit Studio" in result.stdout and "private-fixture" not in result.stdout
    assert not (tmp_path / ".agentkit/config.yaml").exists()


@pytest.mark.parametrize(
    "status", ["opened", "rejected", "unsupported", "failed", "accepted", "wrong-id"]
)
def test_correlated_handoff(tmp_path, monkeypatch, status):
    monkeypatch.setattr(Path, "home", lambda: tmp_path.resolve())
    activated = []

    def activate(app):
        activated.append(app)
        [request] = desktop.inbox().glob("*.request")
        payload = json.loads(request.read_bytes())
        assert payload == dict(
            protocolVersion=1,
            requestId=request.stem,
            action="openWorkspace",
            workspacePath=str(tmp_path),
        )
        request.with_suffix(".reply").write_text(
            json.dumps(
                {
                    "protocolVersion": 1,
                    "requestId": "invalid" if status == "wrong-id" else request.stem,
                    "status": status if status != "wrong-id" else "opened",
                }
            )
        )

    monkeypatch.setattr(desktop, "activate", activate)
    if status == "opened":
        desktop.launch("product", tmp_path)
    else:
        with pytest.raises(click.ClickException):
            desktop.launch("product", tmp_path, timeout=0.1)
    assert activated == ["product"]
    assert list(desktop.inbox().iterdir()) == []


def test_installer_uses_independent_digest_and_stable_channel(tmp_path):
    data = b"fixture"
    digest = base64.b64encode(hashlib.sha512(data).digest()).decode()
    manifest = {
        "schemaVersion": 1,
        "channel": "stable",
        "mac": {"version": "1.0.0", "sha512": digest},
    }
    with pytest.raises(KeyError):
        install._asset(manifest, "mac-arm64")
    manifest["mac"]["dmgAsset"] = {
        "bytes": len(data),
        "sha512": digest,
        "platform": "mac-arm64",
        "signature": "apple-developer-id",
        "url": install.BASE + "AgentKit-Studio-mac-arm64.dmg",
    }
    asset, _ = install._asset(manifest, "mac-arm64")

    class Opener:
        def open(self, *args, **kwargs):
            return io.BytesIO(data)

    install._download(Opener(), asset, tmp_path / "fixture")
    with pytest.raises(ValueError):
        install._download(Opener(), {**asset, "bytes": 1}, tmp_path / "other")
    with pytest.raises(ValueError):
        install._asset({**manifest, "channel": "develop"}, "mac-arm64")
    asset["url"] = "https://example.invalid/AgentKit-Studio-mac-arm64.dmg"
    with pytest.raises(ValueError):
        install._asset(manifest, "mac-arm64")


@pytest.mark.parametrize("options", [["--dry-run", "studio"], ["studio", "--dry-run"]])
def test_studio_dry_run_never_launches_or_reads_the_workspace(tmp_path, options):
    (tmp_path / ".agentkit").mkdir()
    (tmp_path / ".agentkit/settings.yaml").write_text("[invalid")
    result = subprocess.run(
        [sys.executable, "-m", "ksadk.cli", *options],
        cwd=tmp_path,
        env={**os.environ, "PYTHONPATH": str(Path(__file__).resolve().parents[2])},
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0 and "Dry run" in result.stdout, result.stderr
    assert not (tmp_path / ".agentkit/config.yaml").exists()


@pytest.mark.parametrize("target", ["mac-arm64", "win-x64"])
@pytest.mark.parametrize("failure", ["missing", "interrupted", "cancel"])
def test_unavailable_installation_keeps_manual_route(monkeypatch, tmp_path, target, failure):
    from http.client import IncompleteRead

    win = target == "win-x64"
    payload = b"fixture"
    asset = {
        "bytes": len(payload),
        "sha512": base64.b64encode(hashlib.sha512(payload).digest()).decode(),
        "platform": target,
        "signature": "authenticode" if win else "apple-developer-id",
        "url": install.BASE + "AgentKit-Studio-fixture." + ("exe" if win else "dmg"),
    }
    manifest = {"schemaVersion": 1, "channel": "stable"}
    platform = manifest["win" if win else "mac"] = {"version": "1.2.3"}
    if failure != "missing":
        if win:
            platform.update(asset)
        else:
            platform["dmgAsset"] = asset

    class Opener:
        def open(self, url, **kwargs):
            if url.endswith("latest.json"):
                return io.BytesIO(json.dumps(manifest).encode())
            assert failure == "interrupted"
            raise IncompleteRead(b"private-fixture")

    monkeypatch.setattr(install.urllib.request, "build_opener", lambda *_: Opener())
    monkeypatch.setattr(desktop, "inbox", lambda **kwargs: tmp_path)
    monkeypatch.setattr(desktop, "detect", lambda *_: None)
    monkeypatch.setattr(desktop, "checked", lambda *_: pytest.fail("executed"))
    monkeypatch.setattr(click, "confirm", lambda *_a, **_kw: failure != "cancel")
    if failure == "cancel":
        assert install.install_stable(target) is False
    else:
        with pytest.raises(click.ClickException) as error:
            install.install_stable(target)
        assert desktop.SITE in str(error.value)
        assert "private-fixture" not in str(error.value)
    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize("value", [[], None, {"protocolVersion": True}])
def test_malformed_workspace_receipt_is_never_success(tmp_path, monkeypatch, value):
    monkeypatch.setattr(Path, "home", lambda: tmp_path.resolve())

    def activate(_):
        [request] = desktop.inbox().glob("*.request")
        ack = (
            dict(value, requestId=request.stem, status="opened")
            if isinstance(value, dict)
            else value
        )
        request.with_suffix(".reply").write_text(json.dumps(ack))

    monkeypatch.setattr(desktop, "activate", activate)
    with pytest.raises(click.ClickException, match="回执无效"):
        desktop.launch("product", tmp_path, timeout=1)
    assert not list(desktop.inbox().iterdir())
