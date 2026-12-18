"""Shared RuntimeAdapter-first application composition for CLI entrypoints."""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from fastapi import FastAPI

from ksadk.agui.config import agui_config_for_detection
from ksadk.runtime import RuntimeExecutor, RuntimeLaunchContext
from ksadk.runtime.factory import build_default_runtime_registry
from ksadk.server.composition import configure_runtime_app
from ksadk.server.factory import RuntimeAppConfig, create_runtime_app


def _managed_a2a_card() -> Any:
    """Build discovery first, then the full composition after platform readiness.

    ``KSADK_A2A_RUNTIME_ID`` is available before registration so the control
    plane can fetch the discovery card.  Operator sets the separate bootstrap
    marker only after the complete managed projection and Secret mounts exist.
    """
    if not os.getenv("KSADK_A2A_RUNTIME_ID", "").strip():
        return None
    if os.getenv("KSADK_A2A_MANAGED_BOOTSTRAP_ENABLED", "").strip().lower() == "true":
        from ksadk.a2a.platform import build_managed_a2a_bootstrap_from_env

        return build_managed_a2a_bootstrap_from_env()
    from ksadk.managed_a2a_card import build_managed_a2a_card_if_configured

    return build_managed_a2a_card_if_configured()


@dataclass
class LocalRuntimeComposition:
    """Framework-neutral Runtime objects shared by local CLI frontends."""

    launch_context: RuntimeLaunchContext
    executor: RuntimeExecutor
    managed_a2a: Any = None
    managed_a2a_adapter: Any = None


def create_local_runtime_composition(
    detection: Any, agent_path: Path,
) -> LocalRuntimeComposition:
    """Build the canonical Runtime boundary without creating an HTTP app."""

    config = dict(getattr(detection, "raw_config", None) or {})
    context = RuntimeLaunchContext(
        runtime_type=str(detection.type.value),
        project_dir=agent_path,
        detection=detection,
        config=config,
    )
    managed_a2a = _managed_a2a_card()
    executor = RuntimeExecutor(build_default_runtime_registry())
    adapter = None
    if (
        managed_a2a is not None
        and os.getenv("KSADK_A2A_MANAGED_BOOTSTRAP_ENABLED", "").strip().lower() == "true"
    ):
        executor.configure_managed_a2a(managed_a2a)
        adapter = executor.create_adapter(context)
    return LocalRuntimeComposition(
        launch_context=context,
        executor=executor,
        managed_a2a=managed_a2a,
        managed_a2a_adapter=adapter,
    )


def create_runtime_web_app(
    detection: Any, agent_path: Path, *, auto_tracing: bool = True,
) -> FastAPI:
    """Compose one detected project around the canonical RuntimeExecutor."""

    composition = create_local_runtime_composition(detection, agent_path)
    managed_runtime = os.getenv("AGENTENGINE_MANAGED_RUNTIME") == "1"
    return create_runtime_app(
        RuntimeAppConfig(
            runtime_executor=composition.executor,
            launch_context=composition.launch_context,
            agui=agui_config_for_detection(detection),
            a2a=composition.managed_a2a,
            a2a_runtime_adapter=composition.managed_a2a_adapter,
            local_mcp_oauth=not managed_runtime,
            auto_tracing=auto_tracing,
        ),
        configure_runtime_app,
    )


__all__ = [
    "LocalRuntimeComposition",
    "create_local_runtime_composition",
    "create_runtime_web_app",
]
