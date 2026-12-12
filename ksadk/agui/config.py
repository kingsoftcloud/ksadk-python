"""Configuration and dependency gates for the optional AG-UI transport."""

from __future__ import annotations

import os
from dataclasses import dataclass
from importlib.metadata import PackageNotFoundError, version
from typing import Any

AGUI_PROTOCOL_VERSION = "1.0"
AGUI_PACKAGE_VERSION = "1.0.0"
AGUI_LANGGRAPH_VERSION = "0.0.47"
COPILOTKIT_VERSION = "0.1.96"
AGUI_TEXT_MESSAGE_SNAPSHOT_NAME = "ksadk.text_message_snapshot"
AGUI_REASONING_MESSAGE_SNAPSHOT_NAME = "ksadk.reasoning_message_snapshot"

_REQUIRED_DISTRIBUTIONS = {
    "ag-ui-protocol": AGUI_PACKAGE_VERSION,
    "ag-ui-langgraph": AGUI_LANGGRAPH_VERSION,
    "copilotkit": COPILOTKIT_VERSION,
}


@dataclass(frozen=True)
class AGUIConfig:
    """Optional per-app AG-UI endpoint configuration."""

    enabled: bool = False
    path: str = "/agentengine/agui"
    agent_name: str = "ksadk"
    runtime_type: str = "langgraph"
    preferred: bool = True
    auto_local_interactions: bool = True


def agui_dependency_errors() -> list[str]:
    """Return exact-version dependency mismatches without importing AG-UI eagerly."""
    errors: list[str] = []
    for distribution, expected in _REQUIRED_DISTRIBUTIONS.items():
        try:
            actual = version(distribution)
        except PackageNotFoundError:
            errors.append(f"{distribution}=={expected} is not installed")
            continue
        if actual != expected:
            errors.append(f"{distribution}=={expected} required, found {actual}")
    return errors


def agui_dependencies_available() -> bool:
    return not agui_dependency_errors()


def hosted_agui_requested(runtime_type: str) -> bool:
    if runtime_type != "langgraph" or not os.getenv("AGENT_RUNTIME_ID"):
        return True
    enabled = {"1", "true", "yes", "on"}
    return all(os.getenv(key, "").strip().lower() in enabled
               for key in ("KSADK_ENABLE_KERNEL", "AGENT_KERNEL_ENABLED"))


def agui_config_for_detection(detection: Any) -> AGUIConfig:
    """Build the production AG-UI config from a detected framework.

    Goal 24's first production vertical is LangGraph.  An optional AG-UI install
    therefore enables the endpoint automatically only for a detected LangGraph
    runtime; explicit ``RuntimeAppConfig.agui`` remains available to harnesses and
    future framework adapters.  CLI bootstraps have a detection result before a
    runner is constructed, so they use this same policy directly.
    """
    framework_type = getattr(detection, "type", None)
    runtime_type = str(getattr(framework_type, "value", framework_type) or "").lower()
    agent_name = str(getattr(detection, "name", None) or "ksadk")
    return AGUIConfig(
        enabled=runtime_type in ("langgraph", "codex") and hosted_agui_requested(runtime_type) and agui_dependencies_available(),
        agent_name=agent_name,
        runtime_type=runtime_type or "unknown",
    )


def default_agui_config(runner: Any) -> AGUIConfig:
    """Build the production AG-UI config without loading the user's agent."""
    return agui_config_for_detection(getattr(runner, "detection_result", None))


def require_agui_dependencies() -> None:
    errors = agui_dependency_errors()
    if errors:
        detail = "; ".join(errors)
        raise RuntimeError(
            f"AG-UI transport is enabled but unavailable: {detail}. Install ksadk[agui]."
        )


__all__ = [
    "AGUIConfig",
    "AGUI_LANGGRAPH_VERSION",
    "AGUI_PACKAGE_VERSION",
    "AGUI_PROTOCOL_VERSION",
    "AGUI_TEXT_MESSAGE_SNAPSHOT_NAME",
    "AGUI_REASONING_MESSAGE_SNAPSHOT_NAME",
    "COPILOTKIT_VERSION",
    "agui_dependencies_available",
    "agui_dependency_errors",
    "agui_config_for_detection",
    "default_agui_config",
    "require_agui_dependencies",
]
