"""Regression coverage for local custom Agent sessions."""
from __future__ import annotations

from pathlib import Path

from fastapi.testclient import TestClient

from ksadk.kernel import ingress
from ksadk.kernel.bootstrap import clear_agent_kernel_runtime
from ksadk.server.composition import configure_runtime_app
from ksadk.server.factory import RuntimeAppConfig, create_runtime_app
from ksadk.sessions.local_service import LocalSessionService


def test_local_runtime_starts_and_manages_sessions_without_kernel_or_postgres(
    monkeypatch, tmp_path: Path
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
    app = create_runtime_app(RuntimeAppConfig(), configure_runtime_app)
    try:
        with TestClient(app) as client:
            assert client.get("/health").status_code == 200
            assert app.state.agent_kernel_runtime is None
            assert isinstance(app.state.runtime.resolve_session_service(), LocalSessionService)
            assert app.state.runtime.describe_session_backend()["Backend"] == "local"

            created = client.post(
                "/agentengine/api/v1/CreateSession",
                json={
                    "AgentId": "legacy-082-agent",
                    "UserId": "local-user",
                    "SessionId": "legacy-session",
                },
            )
            assert created.status_code == 200
            listed = client.post(
                "/agentengine/api/v1/ListSessions",
                json={"AgentId": "legacy-082-agent", "UserId": "local-user"},
            )
            assert listed.status_code == 200
            assert listed.json()["Data"]["Total"] == 1
    finally:
        clear_agent_kernel_runtime()
        ingress.clear_agent_kernel()
