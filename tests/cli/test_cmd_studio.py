"""Studio is a link to the desktop download, independent of local projects."""

import os
import subprocess
import sys
import webbrowser
from pathlib import Path
from unittest.mock import Mock

import pytest
from click.testing import CliRunner

from ksadk.cli.cmd_studio import studio

SITE = "https://kingsoftcloud.github.io/agentkit-studio/"


@pytest.fixture
def browser(monkeypatch):
    for key in ("CI", "SSH_CONNECTION", "SSH_TTY", "SSH_CLIENT"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("DISPLAY", ":0")
    monkeypatch.setattr("ksadk.cli.cmd_studio.sys", Mock(platform="darwin"))
    opener = Mock(return_value=True)
    monkeypatch.setattr(webbrowser, "open", opener)
    return opener


def test_headless_linux_prints_only_the_url(browser, monkeypatch):
    monkeypatch.setattr("ksadk.cli.cmd_studio.sys.platform", "linux")
    monkeypatch.delenv("DISPLAY")
    monkeypatch.delenv("WAYLAND_DISPLAY", raising=False)
    result = CliRunner().invoke(studio)
    assert result.exit_code == 0 and SITE in result.output
    browser.assert_not_called()


def test_opens_only_the_download_page(browser):
    result = CliRunner().invoke(studio)
    assert result.exit_code == 0
    assert SITE in result.output
    browser.assert_called_once_with(SITE)


@pytest.mark.parametrize("failure", [False, webbrowser.Error(), OSError()])
def test_browser_failure_still_provides_url(browser, failure):
    if failure is False:
        browser.return_value = False
    else:
        browser.side_effect = failure
    result = CliRunner().invoke(studio)
    assert result.exit_code == 0 and SITE in result.output
    browser.assert_called_once_with(SITE)


@pytest.mark.parametrize("key", ["CI", "SSH_CONNECTION", "SSH_TTY", "SSH_CLIENT"])
def test_unattended_only_prints_link(browser, key, monkeypatch):
    monkeypatch.setenv(key, "1")
    result = CliRunner().invoke(studio)
    assert result.exit_code == 0 and SITE in result.output
    browser.assert_not_called()


@pytest.mark.parametrize(
    "args",
    [
        ["--install"],
        ["--version"],
        ["--doctor"],
        ["--no-open"],
        ["-p", "1234"],
        ["--port=1234"],
        ["--env-file", "private-fixture"],
        ["--codex-proxy", "private-fixture"],
        ["--background-connection-ref", "private-fixture"],
        ["--background-e2b-domain", "private-fixture"],
        ["private-fixture"],
    ],
)
def test_unsupported_args_are_not_echoed_or_opened(browser, args):
    result = CliRunner().invoke(studio, args)
    assert result.exit_code == 2
    assert "ksadk web" in result.output and "private-fixture" not in result.output
    browser.assert_not_called()


@pytest.mark.parametrize(
    "args", [["studio"], ["--no-color", "studio"], ["studio", "--help"], ["--dry-run", "studio"]]
)
def test_no_project_load_or_browser_in_pipe(tmp_path, args):
    (tmp_path / ".agentkit").mkdir()
    (tmp_path / ".agentkit/settings.yaml").write_text("[invalid")
    (tmp_path / ".env").write_text("STUDIO_PROJECT_MARKER=private-fixture")
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            """
import os, sys, webbrowser
from ksadk.cli import main
webbrowser.open = lambda *_: sys.exit(99)
try:
    main()
finally:
    assert 'STUDIO_PROJECT_MARKER' not in os.environ
    blocked = {'ksadk.studio.api', 'ksadk.project.configuration', 'ksadk.cli.cmd_web'}
    assert not blocked.intersection(sys.modules)
""",
            *args,
        ],
        cwd=tmp_path,
        stdin=subprocess.DEVNULL,
        env={**os.environ, "PYTHONPATH": str(Path(__file__).resolve().parents[2])},
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stderr
    assert "private-fixture" not in result.stdout
    assert ("Dry run" if "--dry-run" in args else SITE) in result.stdout
    assert not (tmp_path / ".agentkit/config.yaml").exists()
