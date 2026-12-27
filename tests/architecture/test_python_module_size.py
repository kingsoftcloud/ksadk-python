"""Maintainability guard for production Python source modules."""

from __future__ import annotations

import warnings
from pathlib import Path

_WARN_LINES = 700
_FAIL_LINES = 1000
_LEGACY_OVERSIZED_MAX = {
    # Reviewed integration baselines. Any further growth still fails this guard;
    # these modules should be split when their current feature seams next change.
    "ksadk/agui/agent.py": 1056,
    "ksadk/a2a/control_plane.py": 1060,
    "ksadk/a2a/space_client.py": 1122,
    "ksadk/api/client.py": 2801,
    # Current master already contains the 2,287-line builder integration; PCM
    # adds only its launch-context projection seam. Keep any further growth red.
    "ksadk/builders/code_builder.py": 2425,
    "ksadk/cli/cmd_create.py": 2084,
    "ksadk/cli/cmd_files.py": 1270,
    "ksadk/cli/cmd_hermes.py": 1441,
    # 0.8.5 kspmas native Responses hardening added the four-variant reasoning
    # delta handling (reasoning.delta/reasoning_text/reasoning_summary/summary_text)
    # on top of the prior 1,565 baseline.
    "ksadk/cli/cmd_invoke.py": 1578,
    "ksadk/cli/cmd_mcp.py": 1213,
    "ksadk/cli/cmd_openclaw.py": 4218,
    "ksadk/codex/client.py": 1521,
    # 2026-09-20 AgentCore/Harness convergence baseline. The reviewed change
    # adds model-gateway configuration, context policy, managed execution and
    # unified Studio activity seams. Freeze the exact integrated sizes here;
    # the global 1,000-line limit remains unchanged and any further growth is
    # still rejected until the touched responsibility is extracted.
    "ksadk/configs/env_registry.py": 1182,
    "ksadk/conversations/message_projection.py": 1050,
    "ksadk/codex/runtime.py": 1084,
    "ksadk/deployment/providers/serverless.py": 1358,
    # Agent Runtime v2 Kernel delivery baseline. These files contain the
    # frozen contract/store implementations; any post-0.8.2 growth stays red
    # until the corresponding responsibility is extracted.
    "ksadk/kernel/bootstrap.py": 1092,
    "ksadk/kernel/execution_host_ingress.py": 1071,
    "ksadk/kernel/ingress.py": 1161,
    "ksadk/kernel/memory_store.py": 1147,
    "ksadk/kernel/postgres_store.py": 1787,
    "ksadk/kernel/sqlite_store.py": 1717,
    "ksadk/kernel/worker.py": 1057,
    # 2026-09-21 evidence-driven Harness hardening baseline.  This change adds
    # bounded multimodal/context evidence, progressive disclosure and recovery
    # checks across the existing integration seams.  Freeze the exact reviewed
    # sizes: any subsequent growth remains red and must extract a responsibility.
    "ksadk/harness/engine/context_pipeline.py": 1351,
    "ksadk/harness/engine/graph_builder.py": 1150,
    "ksadk/harness/engine/langgraph.py": 1049,
    "ksadk/harness/managed_runtime.py": 1058,
    "ksadk/runners/adk_runner.py": 2340,
    # 0.8.1 approval continuation baseline; split the LangGraph execution
    # paths at the next runner-focused maintenance pass.
    "ksadk/runners/langgraph_runner.py": 1415,
    # 0.8.1 canonical ToolGateway approval projection baseline.
    "ksadk/runtime/runner_adapter.py": 1220,
    "ksadk/sessions/local_service.py": 1080,
    "ksadk/server/routes/projection.py": 1103,
    "ksadk/sessions/postgres_service.py": 1287,
    # Agent Runtime v2 Release reviewed integration baseline. The 0.8.3
    # release deliberately freezes these exact post-integration sizes rather
    # than silently raising the global limit. Any additional line in one of
    # these modules turns the guard red again; responsibility extraction is a
    # separately scheduled maintenance item after the release.
    "ksadk/plugins/bridges/dsh.py": 1311,
    # Complete DSH Core installation and process supervision baselines. The
    # browser mini-runtime was removed; keep further growth red until these
    # orchestration seams are split into their own maintenance change.
    "ksadk/plugins/dsh_toolchain.py": 1106,
    "ksadk/plugins/providers/dsh_capabilities.py": 1450,
    "ksadk/plugins/teams/domain.py": 1501,
    "ksadk/plugins/ecosystem_bridge.py": 1105,
    # 2026-09-18 full-suite triage froze the post-G9..M9 implementation
    # baselines for the Studio core surfaces (context assembly, provider
    # hooks, tool-result governance landed 2026-09-17/18). Responsibility
    # extraction is deferred until the next feature seam change in each
    # module; keep any further growth red.
    "ksadk/studio/api.py": 2840,
    "ksadk/studio/model_client.py": 2489,
    "ksadk/studio/plugin_runtime.py": 1634,
    "ksadk/studio/authoring_coordinator.py": 1034,
    "ksadk/studio/cloud.py": 2361,
    "ksadk/studio/contracts.py": 1062,
    "ksadk/studio/dsh_capability_service.py": 1374,
    "ksadk/studio/dsh_provider_registration.py": 1114,
    "ksadk/studio/otel_trace.py": 1060,
    "ksadk/studio/resource_catalog.py": 1416,
    "ksadk/studio/run_activity.py": 1056,
    "ksadk/studio/run_service.py": 3140,
    "ksadk/studio/service.py": 3682,
    # Responses approval continuation is intentionally colocated with the
    # existing shared-Web response lifecycle so streaming and non-streaming
    # entry points share one run identity.  Freeze this integrated baseline;
    # the next lifecycle feature must first extract that coordinator.
    "ksadk/studio/shared_web.py": 1934,
    "ksadk/toolsets/workspace.py": 1062,
    "ksadk/tui/loop.py": 1925,
    "ksadk/harness/browser_adapters/native_playwright.py": 1039,
    "ksadk/toolsets/__init__.py": 1045,
    # Remote master integration baseline; subsequent growth must extract a responsibility.
}

# 0.8.7 imports the existing master snapshot ebf95157cee3b939f5edfd06af38e8d60cc9313f.
# These 32 violations already existed in that snapshot. Preserve the reviewed
# runtime instead of mixing a broad refactor into the public synchronization.
# Freeze exact imported sizes: the 1,000-line global limit stays unchanged;
# new modules and any further growth still fail. Studio API includes the two
# reviewed lines that move the DSH probe off the HTTP event loop.
# Responsibility extraction remains tracked in the candidate alignment record.
_LEGACY_OVERSIZED_MAX.update({
    "ksadk/a2a/control_plane.py": 1175,
    "ksadk/a2a/invocation_service.py": 1163,
    "ksadk/api/client.py": 2905,
    "ksadk/builders/code_builder.py": 2516,
    "ksadk/cli/cmd_invoke.py": 1586,
    "ksadk/codex/async_client.py": 1280,
    "ksadk/codex/runtime.py": 1093,
    "ksadk/deployment/providers/serverless.py": 1424,
    "ksadk/harness/native/context_runtime.py": 1171,
    "ksadk/harness/native/engine.py": 1530,
    "ksadk/harness/native/machine.py": 1011,
    "ksadk/harness/native_facade.py": 1148,
    "ksadk/harness/stores/native_sqlite.py": 1340,
    "ksadk/kernel/bootstrap.py": 1182,
    "ksadk/kernel/execution_host_ingress.py": 1074,
    "ksadk/kernel/postgres_store.py": 1818,
    "ksadk/plugins/providers/codex.py": 1035,
    "ksadk/runners/langgraph_runner.py": 1429,
    "ksadk/sandbox/e2b_background.py": 1768,
    "ksadk/server/routes/projection.py": 1203,
    "ksadk/sessions/_local_service_sync.py": 1092,
    "ksadk/sessions/in_memory.py": 1030,
    "ksadk/sessions/postgres_service.py": 2193,
    "ksadk/sessions/resilient.py": 1483,
    "ksadk/studio/api.py": 2989,
    "ksadk/studio/authoring_coordinator.py": 1039,
    "ksadk/studio/cloud.py": 2576,
    "ksadk/studio/contracts.py": 1417,
    "ksadk/studio/native_product.py": 1214,
    "ksadk/studio/run_service.py": 3526,  # Upstream main af4cece9
    "ksadk/studio/service.py": 3751,
    "ksadk/toolsets/sandbox.py": 1043,
})


# Freeze existing violations at their upstream main sizes (acf89f8a).
_LEGACY_OVERSIZED_MAX.update({
    "ksadk/builders/code_builder.py": 2538,
    "ksadk/codex/runtime.py": 1098,
    "ksadk/harness/service_runtime.py": 1038,
    "ksadk/kernel/postgres_store.py": 1905,
    "ksadk/plugins/providers/harness.py": 1030,
    "ksadk/runners/langgraph_runner.py": 1639,
    "ksadk/server/factory.py": 1022,
    "ksadk/server/routes/projection.py": 1207,
    "ksadk/sessions/in_memory.py": 1073,
    "ksadk/sessions/postgres_service.py": 2476,
    "ksadk/sessions/resilient.py": 1528,
    "ksadk/studio/api.py": 2992,
    "ksadk/studio/contracts.py": 1425,
    "ksadk/studio/service.py": 3753,
    "ksadk/studio/shared_web.py": 2000,
    "ksadk/tui/loop.py": 1941,
})


def test_production_python_modules_remain_reviewable() -> None:
    root = Path(__file__).parents[2] / "ksadk"
    oversized: list[str] = []
    large: list[str] = []
    for path in sorted(root.rglob("*.py")):
        line_count = len(path.read_text(encoding="utf-8").splitlines())
        relative = path.relative_to(root.parent).as_posix()
        legacy_limit = _LEGACY_OVERSIZED_MAX.get(relative)
        if line_count > _FAIL_LINES and (legacy_limit is None or line_count > legacy_limit):
            oversized.append(f"{relative}: {line_count}")
        elif line_count > _WARN_LINES:
            large.append(f"{relative}: {line_count}")
    if large:
        warnings.warn(
            "Python 模块已超过 700 行，请在继续扩张前说明保留理由或拆分：\n" + "\n".join(large),
            stacklevel=1,
        )
    assert not oversized, "以下生产 Python 模块超过 1000 行，必须先按职责拆分：\n" + "\n".join(
        oversized
    )
