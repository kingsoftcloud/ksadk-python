from __future__ import annotations

from pathlib import Path

import pytest


from ksadk.plugins.bridges.dsh import DshProfilePluginBridge, validate_dsh_registry_source
from ksadk.plugins.bridges.dsh import validate_dsh_registry_request


@pytest.mark.parametrize(
    "source",
    [
        "@deepseek-ai/dsh-tool-web@1.2.3",
        "tool-package@0.1.0-rc.1",
    ],
)
def test_exact_registry_sources_are_accepted(source: str) -> None:
    assert validate_dsh_registry_source(source) == source
    assert validate_dsh_registry_request(source) == source


@pytest.mark.parametrize(
    "source",
    [
        "@deepseek-ai/dsh-tool-web@latest",
        "@deepseek-ai/dsh-tool-web@^1.0.0",
        "https://github.com/example/plugin.git",
        "git+ssh://git@example.com/plugin.git",
        "github:example/plugin#main",
    ],
)
def test_mutable_or_git_sources_are_rejected(source: str) -> None:
    with pytest.raises(ValueError, match="exact-semver|Git URLs"):
        validate_dsh_registry_source(source)
    with pytest.raises(ValueError, match="exact-semver|Git URLs"):
        validate_dsh_registry_request(source)


def test_local_source_is_cli_only_and_must_exist(tmp_path: Path) -> None:
    source = tmp_path / "plugin"
    source.mkdir()
    DshProfilePluginBridge._validate_source(str(source))

    with pytest.raises(ValueError):
        validate_dsh_registry_request(str(source))
    with pytest.raises(ValueError, match="does not exist"):
        DshProfilePluginBridge._validate_source(str(tmp_path / "missing"))


def test_bare_package_is_a_request_but_not_an_immutable_install_source():
    source = "@deepseek-ai/dsh-tool-web"
    assert validate_dsh_registry_request(source) == source
    with pytest.raises(ValueError, match="exact-semver"):
        validate_dsh_registry_source(source)
