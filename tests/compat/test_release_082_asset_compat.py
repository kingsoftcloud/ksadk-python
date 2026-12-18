"""Run the custom LangGraph source from the frozen 0.8.2 fixture."""
from __future__ import annotations

import base64
import hashlib
import io
import json
import zipfile
from pathlib import Path

import pytest

from ksadk.kernel import ingress
from ksadk.kernel.bootstrap import clear_agent_kernel_runtime
from ksadk.runners.langgraph_runner import LangGraphRunner
from types import SimpleNamespace
_FIXTURE_ROOT = Path(__file__).parent / "fixtures"
_ARCHIVE_B64 = _FIXTURE_ROOT / "v0.8.2-agent-bundle.zip.b64"
_PROVENANCE = _FIXTURE_ROOT / "v0.8.2-agent-bundle.provenance.json"


def _fixture() -> tuple[bytes, dict]:
    provenance = json.loads(_PROVENANCE.read_text(encoding="utf-8"))
    archive = base64.b64decode(_ARCHIVE_B64.read_text(encoding="ascii").strip(), validate=True)
    assert hashlib.sha256(archive).hexdigest() == provenance["archiveSha256"]
    assert provenance["sourceTag"] == "v0.8.2"
    assert provenance["sourceCommit"] == "c8c9be629f4cb054ec4d8818cf0596ef42377671"
    return archive, provenance


def test_release_082_asset_is_traceable_and_has_no_plugin_manifest() -> None:
    archive, provenance = _fixture()
    with zipfile.ZipFile(io.BytesIO(archive)) as bundle:
        names = set(bundle.namelist())
        manifest = json.loads(bundle.read("manifest.json"))
        plugin_lock = json.loads(bundle.read("plugin-lock.json"))
        source = bundle.read("runtime/agent.py").decode("utf-8")

    assert manifest["bundleFormat"] == "agentkit.bundle/v2"
    assert manifest["bundleDigest"] == provenance["buildRecord"]["bundleDigest"]
    assert plugin_lock == {"lockFormat": "agentkit.plugin-lock/v1", "plugins": []}
    assert "ksadk-plugin.yaml" not in names
    assert "plugin-manifest.json" not in names
    assert not any(name.endswith("/_bundle_identity.py") for name in names)
    assert source == provenance["sourceAgent"]["sourceFiles"]["agent.py"]


@pytest.mark.asyncio
async def test_current_runtime_opens_and_runs_release_082_code_bundle_without_kernel_or_pg(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    for name in (
        "AGENT_KERNEL_ENABLED",
        "KSADK_AGENT_KERNEL",
        "AGENT_KERNEL_STORE_DSN",
        "KSADK_SESSION_DSN",
        "KSADK_STM_URL",
        "KSADK_STM_DB_URL",
        "AGENTENGINE_SESSION_BACKEND",
        "KSADK_STM_BACKEND",
    ):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("KSADK_SESSION_BACKEND", "local")
    monkeypatch.setenv("KSADK_SESSION_PATH", str(tmp_path / "sessions.sqlite"))
    clear_agent_kernel_runtime()
    ingress.clear_agent_kernel()

    try:
        archive, _ = _fixture()
        root = tmp_path / "legacy"
        with zipfile.ZipFile(io.BytesIO(archive)) as bundle:
            for name in ("runtime/agent.py", "instructions/system.md"):
                bundle.extract(name, root)
        role = (root / "instructions/system.md").read_text().strip()
        assert role == "Preserve the 0.8.2 role."
        runner = LangGraphRunner(
            SimpleNamespace(entry_point="agent.py", agent_variable="graph"), str(root / "runtime")
        )
        try:
            runner.load_agent()
            result = await runner.invoke({
                "input": "hello", "session_id": "release-082-compat-session", "agent_system": role
            })
            assert result["output"] == "hello from release 0.8.2"
        finally:
            await runner.close()
        assert ingress.get_agent_kernel() is None
    finally:
        clear_agent_kernel_runtime()
        ingress.clear_agent_kernel()
