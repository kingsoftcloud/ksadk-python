"""Hermes deploy 的模型 base_url 归一化测试。

覆盖线上事故：``hermes deploy`` 把公网 ``kspmas.ksyun.com`` 写进
``OPENAI_BASE_URL`` 后，镜像 entrypoint 用它生成 ``config.yaml`` 的
``model.base_url``，集群内出网命中 KSPMAS 源 IP 白名单并稳定 403。
"""

from __future__ import annotations

import importlib

import pytest

from ksadk.cli import cmd_hermes
from ksadk.cli import hermes_env

# `ksadk.configs.settings` 这个名字在包 `__init__` 里被 settings 实例遮蔽，
# 直接 `import ... as` 拿到的是实例而不是模块，必须走 importlib。
settings_module = importlib.import_module("ksadk.configs.settings")

PUBLIC_BASE_URL = "https://kspmas.ksyun.com/v1"
INTERNAL_BASE_URL = "http://kspmas-internal.sdns.ksyun.com/v1"


@pytest.fixture(autouse=True)
def _clear_caches(monkeypatch):
    monkeypatch.setattr(cmd_hermes, "_HERMES_GLOBAL_ENV_CACHE", None)
    monkeypatch.setattr(settings_module, "_endpoint_cache", {})


def _env_map(env_list: list[dict]) -> dict[str, str]:
    return {item["Key"]: item["Value"] for item in env_list}


def _force_internal(monkeypatch) -> None:
    monkeypatch.setattr(settings_module, "_is_internal_runtime_env", lambda: True)


def _force_external(monkeypatch) -> None:
    monkeypatch.setattr(settings_module, "_is_internal_runtime_env", lambda: False)
    monkeypatch.setattr(settings_module, "check_endpoint_reachable", lambda *a, **kw: False)


def test_normalize_rewrites_public_kspmas_when_running_in_cluster(monkeypatch):
    _force_internal(monkeypatch)

    assert hermes_env._normalize_hermes_runtime_base_url(PUBLIC_BASE_URL) == INTERNAL_BASE_URL


def test_normalize_keeps_public_kspmas_outside_cluster(monkeypatch):
    _force_external(monkeypatch)

    assert hermes_env._normalize_hermes_runtime_base_url(PUBLIC_BASE_URL) == PUBLIC_BASE_URL


def test_normalize_keeps_non_kspmas_endpoint_untouched(monkeypatch):
    _force_internal(monkeypatch)
    custom = "https://llm.example.com/v1"

    assert hermes_env._normalize_hermes_runtime_base_url(custom) == custom


def test_normalize_handles_empty_value(monkeypatch):
    _force_internal(monkeypatch)

    assert hermes_env._normalize_hermes_runtime_base_url(None) == ""
    assert hermes_env._normalize_hermes_runtime_base_url("   ") == ""


def test_build_env_vars_normalizes_public_kspmas_in_cluster(monkeypatch):
    _force_internal(monkeypatch)
    monkeypatch.setenv("OPENAI_BASE_URL", PUBLIC_BASE_URL)

    env = _env_map(cmd_hermes._build_hermes_env_vars(shell_keys=set()))

    assert env["OPENAI_BASE_URL"] == INTERNAL_BASE_URL


def test_build_env_vars_normalizes_default_base_url_in_cluster(monkeypatch):
    """未配置 OPENAI_BASE_URL 时用的默认值同样是公网地址，必须一起归一化。"""
    _force_internal(monkeypatch)
    monkeypatch.delenv("OPENAI_BASE_URL", raising=False)

    env = _env_map(cmd_hermes._build_hermes_env_vars(shell_keys=set()))

    assert env["OPENAI_BASE_URL"] == INTERNAL_BASE_URL


def test_build_env_vars_normalizes_fallback_base_url(monkeypatch):
    _force_internal(monkeypatch)
    monkeypatch.setenv("OPENAI_BASE_URL", PUBLIC_BASE_URL)
    monkeypatch.setenv("HERMES_FALLBACK_MODEL", "glm-5.3-flash")
    monkeypatch.setenv("HERMES_FALLBACK_BASE_URL", PUBLIC_BASE_URL)

    env = _env_map(cmd_hermes._build_hermes_env_vars(shell_keys=set()))

    assert env["HERMES_FALLBACK_BASE_URL"] == INTERNAL_BASE_URL


def test_build_env_vars_normalizes_explicit_cli_env(monkeypatch):
    """`ksadk init` 生成的 .env 默认就是公网地址，显式 env 也要收口。"""
    _force_internal(monkeypatch)

    env = _env_map(
        cmd_hermes._build_hermes_env_vars(
            cli_env={"OPENAI_BASE_URL": PUBLIC_BASE_URL},
            shell_keys=set(),
        )
    )

    assert env["OPENAI_BASE_URL"] == INTERNAL_BASE_URL


def test_build_env_vars_preserves_public_kspmas_outside_cluster(monkeypatch):
    """集群外执行 deploy（本地开发）时不能改写用户给定的地址。"""
    _force_external(monkeypatch)
    monkeypatch.setenv("OPENAI_BASE_URL", PUBLIC_BASE_URL)

    env = _env_map(cmd_hermes._build_hermes_env_vars(shell_keys=set()))

    assert env["OPENAI_BASE_URL"] == PUBLIC_BASE_URL


def test_build_env_vars_preserves_custom_endpoint(monkeypatch):
    _force_internal(monkeypatch)
    monkeypatch.setenv("OPENAI_BASE_URL", "https://llm.example.com/v1")

    env = _env_map(cmd_hermes._build_hermes_env_vars(shell_keys=set()))

    assert env["OPENAI_BASE_URL"] == "https://llm.example.com/v1"
