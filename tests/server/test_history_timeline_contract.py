"""Timeline negotiation must preserve SQLite and legacy history clients."""

import httpx
import pytest

from ksadk.server.composition import configure_runtime_app
from ksadk.server.factory import RuntimeAppConfig, create_runtime_app
from ksadk.sessions.base import SessionEvent
from ksadk.sessions.local_service import LocalSessionService


@pytest.mark.asyncio
async def test_sqlite_timeline_request_falls_back_without_losing_history(tmp_path):
    service = LocalSessionService(db_path=tmp_path / "history.sqlite")
    app = create_runtime_app(RuntimeAppConfig(
        route_groups={"sessions"}, session_service_provider=lambda: service,
    ), configure_runtime_app)
    try:
        await service.create_session("agent", "user", "session")
        await service.append_event("session", SessionEvent(
            id="original", author="user", event_type="user_message",
            content={"text": "retained history"},
        ))
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test",
        ) as client:
            request = {"AgentId": "agent", "SessionId": "session"}
            fallback = await client.post("/agentengine/api/v1/ListSessionMessages", json={
                **request, "HistoryView": "timeline-v1",
            })
            assert fallback.status_code == 200
            data = fallback.json()["Data"]
            assert data["HistoryView"] == "items-v1"
            assert [item["ItemId"] for item in data["Items"]] == ["original"]
            assert data["Items"][0]["Event"]["Content"]["text"] == "retained history"
            probe = await client.post("/agentengine/api/v1/ListSessionEvents", json=request)
            assert probe.status_code == 200
            assert probe.json()["Data"]["HistoryViews"] == ["items-v1"]
            stale = await client.post("/agentengine/api/v1/ListSessionMessages", json={
                **request, "HistoryView": "timeline-v1", "ContentPart": "reasoning",
                "ContentSeqId": 1, "HistoryEpoch": data["HistoryEpoch"],
                "SnapshotSeqId": data["SnapshotSeqId"],
            })
            assert stale.status_code == 409
            assert stale.json()["ReasonCode"] == "HISTORY_RELOAD_REQUIRED"
            legacy = await client.post("/agentengine/api/v1/ListSessionMessages", json=request)
            assert legacy.status_code == 200
            assert "retained history" in legacy.text
    finally:
        await service.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize("parameters", [
    {"HistoryView": "timeline-v1", "AfterSeqId": 1},
    {"HistoryView": "items-v1", "ContentPart": "reasoning", "ContentSeqId": 1,
     "HistoryEpoch": "epoch", "SnapshotSeqId": 1},
    {"HistoryView": "timeline-v1", "ItemCursor": "cursor", "BeforeSeqId": 2},
    {"HistoryView": "timeline-v1", "ContentPart": "reasoning"},
])
async def test_invalid_timeline_requests_are_rejected_before_storage(parameters):
    app = create_runtime_app(RuntimeAppConfig(route_groups={"sessions"}), configure_runtime_app)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test",
    ) as client:
        result = await client.post("/agentengine/api/v1/ListSessionMessages", json={
            "SessionId": "session", **parameters,
        })
        assert result.status_code == 422
