from __future__ import annotations

import re
from pathlib import Path

from ksadk.configs.env_registry import ENV_VAR_REGISTRY


def _source_ksadk_env_names() -> set[str]:
    names: set[str] = set()
    pattern = re.compile(r"KSADK_[A-Z0-9_]+")
    for source_path in Path("ksadk").rglob("*.py"):
        text = source_path.read_text(encoding="utf-8")
        names.update(pattern.findall(text))
    return names


def test_env_registry_has_unique_sorted_names():
    names = [item.name for item in ENV_VAR_REGISTRY]

    assert len(names) == len(set(names))
    assert names == sorted(names)


def test_env_registry_covers_ksadk_env_vars_in_source():
    registry_names = {item.name for item in ENV_VAR_REGISTRY}

    # These are protocol/provider identifiers, not environment-variable inputs.
    # The broad source scan intentionally finds their constant names too, so keep
    # the exception explicit rather than documenting fictional configuration.
    non_environment_symbols = {
        # SQL table name constant; not read from the process environment.
        "KSADK_PG_ITEM_CHUNKS",
        "KSADK_DB_",  # Database phase environment-name prefix.
        "KSADK_SANDBOX_",  # Environment-name prefix, not a configurable key.
        "KSADK_LOCAL_PROCESS_",  # Local-process environment-name prefix.
        # Per-dataset keys append the dataset ID; the bare trailing-underscore
        # prefix is not read. The family is registered as KSADK_KB_INSTRUCTION.
        "KSADK_KB_INSTRUCTION_",
        "KSADK_WEB_SEARCH",  # Documented environment-name prefix.
        # Historical settings remain blocked by the deployment denylist.
        "KSADK_STUDIO_AGENT_ID",
        # Retired settings are only matched by the deployment denylist.
        "KSADK_STUDIO_NATIVE_DEFAULT",
        "KSADK_STUDIO_NATIVE_AGENT_IDS",
        "KSADK_STUDIO_NATIVE_DURABLE",
    }
    assert _source_ksadk_env_names() - non_environment_symbols <= registry_names


def test_env_registry_docs_cover_registered_names():
    # The public reference must cover every documented variable on its own:
    # internal design documents are not included in clean public exports.
    doc_text = Path("docs/reference/ksadk环境变量参考.md").read_text(encoding="utf-8")

    missing = [
        item.name for item in ENV_VAR_REGISTRY if item.documented and item.name not in doc_text
    ]
    assert not missing, f"Public environment reference is missing: {', '.join(missing)}"


def test_internal_env_registry_items_do_not_expand_the_public_reference():
    specs = {item.name: item for item in ENV_VAR_REGISTRY}

    assert specs["KSADK_AGENT_EVAL"].documented is False
    assert specs["KSADK_BASELINE_COLLECT"].documented is False
    assert specs["KSADK_DEPLOYMENT_MODE"].documented is False
    assert specs["KSADK_EVAL_COMMIT"].documented is False
    assert specs["KSADK_PROMPT_COMPILER_ENABLED"].documented is False
    assert specs["KSADK_CONTEXT_ENGINE_V2_ENABLED"].documented is False
    assert specs["KSADK_MEMORY_ENABLED"].documented is False
    assert specs["KSADK_RUNTIME_IMAGE_SOURCE_COMMIT"].documented is False
    assert specs["KSADK_RUNTIME_IMAGE_WHEEL_SHA256"].documented is False
    assert specs["KSADK_RUNTIME_STATE_DIR"].documented is False


def test_env_registry_web_version_is_an_optional_source_assertion():
    specs = {item.name: item for item in ENV_VAR_REGISTRY}

    assert specs["KSADK_WEB_VERSION"].default == ""
    assert specs["KSADK_WEB_PACKAGE"].default == "@kingsoftcloud/ksadk-web"
    assert specs["KSADK_WEB_RELEASE_URL"].default == ""


def test_env_reference_documents_operational_metadata_and_common_runtime_vars():
    doc_text = Path("docs/reference/ksadk环境变量参考.md").read_text(encoding="utf-8")

    for heading in ("是否必传", "别名/兼容", "配置方/来源", "是否业务自定义"):
        assert heading in doc_text

    for name in (
        "E2B_API_URL",
        "E2B_API_KEY",
        "SKILL_SPACE_ID",
        "AGENTENGINE_MODEL_ALLOWLIST",
        "AGENTENGINE_UI_DIR",
        "AGENT_BROWSER_EXECUTABLE_PATH",
        "AGENT_BROWSER_HOME",
        "FIRECRAWL_API_KEY",
        "HERMES_DASHBOARD_HOST",
        "HERMES_HOSTED_RUNTIME",
        "KSADK_KB_AMBIENT_POLICY",
        "KSADK_KB_SESSION_TOKEN",
        "KSADK_KB_SCHEME",
        "KSADK_LTM_AMBIENT_POLICY",
        "KSADK_LTM_SESSION_TOKEN",
        "KSADK_MEMORY_BACKEND",
        "KDOCS_OPEN_BROWSER",
        "KS_ACCESS_KEY_ID",
        "KSYUN_ACCESS_KEY",
        "KSYUN_SECRET_KEY",
        "KSYUN_ACCOUNT_ID",
        "KSYUN_REGION",
        "MEM0_API_KEY",
        "OPENCLAW_ALLOWED_ORIGINS",
        "OPENCLAW_BROWSER_ENABLED",
        "OPENCLAW_DEFAULT_EXTENSIONS_DIR",
        "OPENCLAW_GATEWAY_INTERNAL_PORT",
        "OPENCLAW_GATEWAY_LOCAL_RESTART_MAX",
        "OPENCLAW_MODEL_CATALOG_JSON",
        "OPENCLAW_MODEL_API_KEY_SECRET_ID",
        "OPENCLAW_PRESET_SKILLS_DIR",
        "OPENCLAW_RUNTIME_PLAYWRIGHT_DOWNLOAD_HOST",
        "OPENCLAW_WEB_SAFE_SEARCH_MODE",
        "OPENCLAW_WEB_SEARCH_API_KEY_SECRET_ID",
        "OPENCLAW_WEB_FETCH_ENABLED",
        "COZE_WORKLOAD_IDENTITY_API_KEY",
        "OPENAI_API_KEY",
        "OPENAI_BASE_URL",
        "OPENAI_MODEL_NAME",
        "PLAYWRIGHT_DOWNLOAD_HOST",
    ):
        assert name in doc_text


def test_sandbox_timeout_defaults_and_registry_ttl_fallback(monkeypatch) -> None:
    from ksadk.sandbox.factory import sandbox_spec_from_env
    from ksadk.toolsets.sandbox import _sandbox_ttl_seconds, sandbox_status

    for name in (
        "KSADK_SANDBOX_TIMEOUT",
        "KSADK_SANDBOX_TTL_SECONDS",
        "KSADK_SKILL_RUNTIME_TIMEOUT",
    ):
        monkeypatch.delenv(name, raising=False)

    assert sandbox_spec_from_env().timeout == 900
    assert sandbox_status()["timeout_seconds"] == 900
    assert _sandbox_ttl_seconds() == 600

    monkeypatch.setenv("KSADK_SANDBOX_TIMEOUT", "1200")

    assert sandbox_spec_from_env().timeout == 1200
    assert sandbox_status()["timeout_seconds"] == 1200
    assert _sandbox_ttl_seconds() == 1200

    monkeypatch.setenv("KSADK_SANDBOX_TTL_SECONDS", "300")

    assert sandbox_spec_from_env().timeout == 1200
    assert sandbox_status()["timeout_seconds"] == 1200
    assert _sandbox_ttl_seconds() == 300


def test_sandbox_environment_registry_matches_runtime_defaults() -> None:
    specs = {item.name: item for item in ENV_VAR_REGISTRY}

    assert specs["KSADK_SANDBOX_TIMEOUT"].default == "900"
    assert specs["KSADK_SANDBOX_TTL_SECONDS"].default == "600"
    assert specs["KSADK_SANDBOX_SYNC_MAX_FILES"].default == "2000"
    assert specs["KSADK_SANDBOX_SYNC_MAX_FILE_BYTES"].default == "2097152"
    assert specs["KSADK_SANDBOX_SYNC_MAX_TOTAL_BYTES"].default == "26214400"


def test_sandbox_reference_defaults_match_runtime_registry() -> None:
    doc_text = Path("docs/reference/ksadk环境变量参考.md").read_text(encoding="utf-8")
    expected_defaults = {
        "KSADK_SANDBOX_TIMEOUT": "`900`",
        "KSADK_SANDBOX_TTL_SECONDS": "`600`",
        "KSADK_SANDBOX_SYNC_MAX_FILES": "`2000`",
        "KSADK_SANDBOX_SYNC_MAX_FILE_BYTES": "`2097152`（2 MiB）",
        "KSADK_SANDBOX_SYNC_MAX_TOTAL_BYTES": "`26214400`（25 MiB）",
    }

    for name, expected_default in expected_defaults.items():
        rows = [line for line in doc_text.splitlines() if line.startswith(f"| `{name}` | Sandbox ")]
        assert len(rows) == 1
        cells = [cell.strip() for cell in rows[0].strip("|").split("|")]
        assert cells[3] == expected_default
