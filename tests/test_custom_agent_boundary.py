"""Keep the SDK independent from desktop products and their toolchains."""

from pathlib import Path

import pytest
import yaml
from click.testing import CliRunner

from ksadk.cli.cmd_create import create
from ksadk.detection import FrameworkDetector
from ksadk.runtime.factory import build_default_runtime_registry
from ksadk.runtime.launch import RuntimeLaunchContext


def test_default_registry_exposes_custom_framework_adapters_only():
    assert build_default_runtime_registry().registered_types() == ["adk", "langgraph"]


@pytest.mark.parametrize("framework", ["adk", "langgraph", "langchain", "deepagents"])
def test_init_detect_and_construct_custom_adapter(tmp_path, monkeypatch, framework):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("HOME", str(tmp_path))
    result = CliRunner().invoke(create, ["demo", "-f", framework])
    assert result.exit_code == 0, result.output
    project = tmp_path / "demo"
    detection = FrameworkDetector(str(project)).detect()
    assert detection.type.value == framework
    context = RuntimeLaunchContext(runtime_type=framework, project_dir=project, detection=detection)
    adapter = build_default_runtime_registry().create(context)
    assert adapter.runtime.runtime_type == ("adk" if framework == "adk" else "langgraph")


@pytest.mark.parametrize("framework", ["hermes", "openclaw"])
def test_deployment_templates_remain_available(tmp_path, monkeypatch, framework):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("HOME", str(tmp_path))
    result = CliRunner().invoke(create, ["demo", "-f", framework])
    assert result.exit_code == 0, result.output
    project = tmp_path / "demo"
    assert (project / ".env").is_file()
    assert f"agentengine {framework} deploy" in result.output
    if framework == "hermes":
        config = yaml.safe_load((project / "agentengine.yaml").read_text(encoding="utf-8-sig"))
        assert config["framework"] == framework


@pytest.mark.parametrize("framework", ["codex", "harness", "dsh", "plugin"])
def test_retired_framework_cannot_be_scaffolded(tmp_path, monkeypatch, framework):
    monkeypatch.chdir(tmp_path)
    result = CliRunner().invoke(create, ["demo", "-f", framework])
    assert result.exit_code == 2
    assert not (tmp_path / "demo").exists()


def test_retired_project_markers_do_not_activate_a_runtime(tmp_path):
    (tmp_path / "codex.yaml").write_text("model: legacy\n")
    assert not FrameworkDetector(str(tmp_path)).detect().is_valid


def test_no_desktop_command_mappers():
    from ksadk.kernel import ingress

    assert not hasattr(ingress, "map_studio_request")
    assert not hasattr(ingress, "map_scheduler_request")


def test_no_workbench_implementation_in_source():
    root = Path(__file__).resolve().parents[1] / "ksadk"
    for directory in ("studio", "plugins", "codex", "harness", "project", "resource_runtime",
                 "model_gateway", "scheduler"):
        assert not list((root / directory).rglob("*.py"))
    assert not (root / "cli/cmd_plugin.py").exists()
    assert not (root / "cli/cmd_managed_runtime.py").exists()
