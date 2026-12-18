"""Pinned DSH CLI -> full Cordis Profile -> standard MCP tools E2E."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path
from urllib.parse import urlsplit

import httpx
import pytest
from mcp import ClientSession
from ksadk._mcp_compat import field, httpx_module, streamable_http

from ksadk.plugins.bridges.dsh import DshProfilePluginBridge, dsh_subprocess_environment
from ksadk.plugins.dsh_toolchain import DshToolchainManager
from ksadk.plugins.providers.dsh_capabilities import DshProfileCapabilityHost

PLUGIN_NAME = "@ksadk-test/dsh-node-tool-plugin"

pytestmark = pytest.mark.skipif(
    os.environ.get("KSADK_DSH_TOOLCHAIN_E2E") != "1",
    reason="set KSADK_DSH_TOOLCHAIN_E2E=1 to install the pinned public npm toolchain",
)


def _fixture_bundle() -> Path:
    return Path(__file__).parents[1] / "fixtures" / "dsh-node-tool-plugin"


@pytest.mark.asyncio
async def test_ordinary_cordis_tool_bundle_runs_through_profile_mcp(
    tmp_path: Path,
) -> None:
    toolchain = DshToolchainManager(base_dir=tmp_path / "toolchains")
    toolchain.install()
    dsh_home = tmp_path / "dsh-home"
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    command = toolchain.require_command()
    subprocess.run(
        [*command, "--profile", "web", "--dump-config"],
        cwd=workspace,
        env=dsh_subprocess_environment(dsh_home=dsh_home),
        check=True,
        capture_output=True,
        text=True,
        timeout=30,
    )
    bridge = DshProfilePluginBridge(
        dsh_home=dsh_home,
        profile="web",
        dsh_command=command,
        cwd=workspace,
    )
    host: DshProfileCapabilityHost | None = None
    try:
        bridge.start()
        installed = bridge.install_plugin(
            str(_fixture_bundle()),
            accept_host_permissions=True,
        )
        assert installed.name == PLUGIN_NAME
        assert installed.enabled is False
        bridge.set_enabled(PLUGIN_NAME, enabled=True)
        projection = bridge.project_profile()
        assert PLUGIN_NAME in projection.bundles
        installed_manifest = (
            dsh_home
            / "profiles"
            / "web"
            / "node_modules"
            / "@ksadk-test"
            / "dsh-node-tool-plugin"
            / "package.json"
        )
        assert installed_manifest.is_file()
        assert "./provider-host" not in installed_manifest.read_text()

        host = DshProfileCapabilityHost(
            toolchain.require_command(),
            projection=projection,
            dsh_home=dsh_home,
            cwd=workspace,
        )
        lease = await host.start()
        # An independently running DSH (or another Studio workspace) may own
        # the default port. The supervised Core must use an OS-assigned port.
        assert urlsplit(lease.endpoint).port != 3080
        assert lease.web_route_count == 2
        assert any(tool.name == "fixture_echo" for tool in host.descriptor.tools)
        async with httpx.AsyncClient(
            follow_redirects=False, timeout=10, trust_env=False
        ) as browser:
            handoff = await browser.get(lease.browser_url())
            assert handoff.status_code == 303
            redirect = handoff.url.join(handoff.headers["location"])
            assert redirect == httpx.URL(f"http://127.0.0.1:{handoff.url.port}/")
            assert "HttpOnly" in handoff.headers["set-cookie"]
            core = await browser.get(f"http://127.0.0.1:{handoff.url.port}/")
            assert core.status_code == 200
            assert "<!doctype html" in core.text.lower()
        async with httpx_module().AsyncClient(
            headers=lease.headers(), timeout=10, trust_env=False
        ) as mcp_client:
            async with streamable_http(
                lease.endpoint,
                http_client=mcp_client,
            ) as (read_stream, write_stream):
                async with ClientSession(read_stream, write_stream) as session:
                    await session.initialize()
                    tools = await session.list_tools()
                    assert "fixture_echo" in {tool.name for tool in tools.tools}
                    result = await session.call_tool("fixture_echo", {"message": "real-cordis"})
                    assert field(result, "is_error", "isError") is False
                    assert result.content[0].text == "real-cordis"
    finally:
        if host is not None:
            await host.dispose()
        try:
            bridge.uninstall_plugin(PLUGIN_NAME)
        except Exception:
            pass


@pytest.mark.asyncio
async def test_shipped_resource_tools_boot_with_supported_core(tmp_path):
    from ksadk.plugins.dsh_toolchain import DSH_VERSION
    from ksadk.resource_runtime.supervisor import ResourceSupervisor
    from ksadk.plugins.providers import dsh_capabilities

    toolchain = DshToolchainManager(base_dir=tmp_path / "toolchains")
    toolchain.install()
    command = toolchain.require_command()
    home = tmp_path / "dsh-home"
    subprocess.run(
        [*command, "--profile", "web", "--dump-config"], cwd=tmp_path,
        env=dsh_subprocess_environment(dsh_home=home), check=True, capture_output=True, timeout=30,
    )
    with DshProfilePluginBridge(
        dsh_home=home, profile="web", dsh_command=command, cwd=tmp_path
    ) as bridge:
        for name in ("dsh-platform-resources", "dsh-knowledge", "dsh-memory", "dsh-skill-center"):
            path = Path(dsh_capabilities.__file__).parent / "bundles" / name
            plugin = bridge.install_plugin(str(path), accept_host_permissions=True)
            bridge.set_enabled(plugin.name, enabled=True)
        host = DshProfileCapabilityHost(
            command, projection=bridge.project_profile(), dsh_home=home, cwd=tmp_path
        )
        supervisor = ResourceSupervisor("resource-test")
        try:
            await host.configure_resource_socket(await supervisor.start_broker())
            await host.start()
            assert host.descriptor.dsh_version == DSH_VERSION
            inventory = await host.inventory()
            assert inventory.state == "ready"
            assert {"load_memory", "save_memory", "execute_skills", "search_knowledge_base"} <= {
                tool.name for tool in host.descriptor.tools
            }
        finally:
            await host.dispose()
            await supervisor.aclose()
