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
    # 2026-09-20 AgentCore/Harness convergence baseline. The reviewed change
    # adds model-gateway configuration, context policy, managed execution and
    # unified Studio activity seams. Freeze the exact integrated sizes here;
    # the global 1,000-line limit remains unchanged and any further growth is
    # still rejected until the touched responsibility is extracted.
    "ksadk/configs/env_registry.py": 1182,
    "ksadk/conversations/message_projection.py": 1050,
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
    # Complete DSH Core installation and process supervision baselines. The
    # browser mini-runtime was removed; keep further growth red until these
    # orchestration seams are split into their own maintenance change.
    "ksadk/toolsets/workspace.py": 1062,
    "ksadk/tui/loop.py": 1925,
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
    "ksadk/deployment/providers/serverless.py": 1424,
    "ksadk/kernel/bootstrap.py": 1182,
    "ksadk/kernel/execution_host_ingress.py": 1074,
    "ksadk/kernel/postgres_store.py": 1818,
    "ksadk/runners/langgraph_runner.py": 1429,
    "ksadk/sandbox/e2b_background.py": 1768,
    "ksadk/server/routes/projection.py": 1203,
    "ksadk/sessions/_local_service_sync.py": 1092,
    "ksadk/sessions/in_memory.py": 1030,
    "ksadk/sessions/postgres_service.py": 2193,
    "ksadk/sessions/resilient.py": 1483,
    "ksadk/toolsets/sandbox.py": 1043,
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
