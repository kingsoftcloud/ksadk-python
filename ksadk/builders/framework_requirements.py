"""Validated dependency windows for supported Python agent frameworks."""

from __future__ import annotations

from typing import Iterable

FASTAPI_REQUIREMENT = "fastapi>=0.136.0,<0.137.0"
STARLETTE_REQUIREMENT = "starlette>=1.0,<1.4"
LANGGRAPH_REQUIREMENT = "langgraph==1.2.15"

ADK_REQUIREMENTS = (
    # 与 ksadk 自身 adk extra 对齐，支持 1.x 与 2.x。
    "google-adk>=1.34.0,<3.0.0",
    "greenlet>=1.0.0",
    "litellm>=1.0.0",
)

LANGCHAIN_ECOSYSTEM_REQUIREMENTS = (
    "langchain>=1.3.14,<2.0.0",
    "langchain-openai>=1.4.0,<2.0.0",
    "langchain-core>=1.5.0,<2.0.0",
    LANGGRAPH_REQUIREMENT,
    # Opt-in auto checkpoint uses SQLite when no PostgreSQL is configured.
    "langgraph-checkpoint-sqlite>=2.0.0",
)

DEEPAGENTS_REQUIREMENTS = ("deepagents>=0.6.8,<1.0.0",)

def code_requirements_for_framework(framework: str) -> list[str]:
    return requirements_for_framework(framework)


def requirements_for_framework(framework: str) -> list[str]:
    normalized = (framework or "").strip().lower()
    if normalized == "adk":
        return list(ADK_REQUIREMENTS)
    if normalized in {"langchain", "langgraph", "deepagents"}:
        requirements = list(LANGCHAIN_ECOSYSTEM_REQUIREMENTS)
        if normalized == "deepagents":
            requirements.extend(DEEPAGENTS_REQUIREMENTS)
        return requirements
    return []


def minimal_requirements_for_framework(framework: str) -> list[str]:
    """Return deploy-manager requirements without optional MCP adapter packages."""
    normalized = (framework or "").strip().lower()
    if normalized == "adk":
        return list(ADK_REQUIREMENTS)
    if normalized in {"langchain", "langgraph", "deepagents"}:
        requirements = [
            "langchain>=1.3.14,<2.0.0",
            "langchain-openai>=1.4.0,<2.0.0",
            "langchain-core>=1.5.0,<2.0.0",
        ]
        if normalized in {"langgraph", "deepagents"}:
            requirements.append(LANGGRAPH_REQUIREMENT)
        if normalized == "deepagents":
            requirements.extend(DEEPAGENTS_REQUIREMENTS)
        return requirements
    return []


def as_lines(requirements: Iterable[str]) -> str:
    return "\n".join(requirements)
