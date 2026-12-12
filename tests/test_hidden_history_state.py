"""Existing state snapshots keep their cursor without becoming deferred chat rows."""
import json
import os
from uuid import uuid4

import pytest

from ksadk.events.canonical import ItemCompleted
from ksadk.sessions.base import SessionEvent, SessionEventQuery
from ksadk.sessions.in_memory import InMemorySessionService
from ksadk.sessions.local_service import LocalSessionService
from ksadk.sessions.postgres_service import PostgresSessionService


@pytest.mark.asyncio
@pytest.mark.parametrize("backend", ["memory", "sqlite", "postgres"])
@pytest.mark.parametrize("channel", ["values", "updates"])
async def test_chat_manifest_compacts_only_internal_state(backend, channel, tmp_path):
    if backend == "postgres":
        if not os.getenv("KSADK_TEST_POSTGRES_DSN"):
            pytest.skip("requires PostgreSQL")
        service = PostgresSessionService(dsn=os.environ["KSADK_TEST_POSTGRES_DSN"], namespace=uuid4().hex)
    elif backend == "sqlite":
        service = LocalSessionService(db_path=tmp_path / "sessions.sqlite")
    else:
        service = InMemorySessionService()
    await service.create_session("agent", "user", "session")
    value = "state" * 110_000
    sources = [
        {"framework": "langgraph", "metadata": {"channel": channel, "visibility": "internal"}},
        {"framework": "langgraph", "metadata": {"channel": channel, "conversation_visibility": "hidden"}},
        {"framework": "langgraph", "metadata": {"channel": channel, "visibility": "internal", "conversation_visibility": "public"}},
        {"framework": "langgraph", "protocol": "a2ui", "metadata": {"channel": channel, "visibility": "internal"}},
        {"framework": "langgraph", "metadata": {"channel": channel, "visibility": "internal", "protocol": "a2ui"}},
        {"framework": "langgraph", "metadata": {"channel": "custom", "visibility": "internal"}},
        {"framework": "langgraph", "metadata": {"channel": channel}},
        {"framework": "custom", "metadata": {"channel": channel, "visibility": "internal"}},
    ]
    try:
        for i, source in enumerate(sources):
            frame = {"schema_version": 2, "event_type": "item.completed", "event_id": f"frame-{i}",
                     "seq": i + 1, "timestamp": 1.0, "run_id": "run", "scope_id": "scope",
                     "item_id": f"item-{i}", "item_kind": "data", "source": source,
                     "snapshot": {"parts": [{"content_type": "data", "part_id": "state", "data": value}]}}
            content = {"runtime_event": frame}
            if i == 1:
                content = {"session_event": {"family": "workflow", "payload": {"legacy_history_event":
                    {"EventType": "item.completed", "Content": content, "Metadata": {}}}}}
            await service.append_event("session", SessionEvent(id=f"e-{i}", event_type="item.completed",
                content=content, invocation_id="run"))
        for seq in range(1, len(sources) + 1):
            query = SessionEventQuery(session_ids=["session"], before_seq_id=seq + 1, limit=1, order_by_seq=True)
            for budget in (512 * 1024, 1024 * 1024):
                [(item, deferred)] = await service.get_history_item_manifest_window(query, byte_limit=budget)
                assert item.seq_id == seq
                if seq <= 2:
                    assert not deferred
                    compact = ItemCompleted.model_validate(item.content["runtime_event"])
                    assert compact.snapshot.parts == () and compact.item_id == f"item-{seq - 1}"
                    assert compact.source.metadata["channel"] == channel
                    assert len(json.dumps(item.content)) < 1024
                else:
                    assert deferred is (budget < len(value))
        # Both the source event and its on-demand chunks retain the full state.
        raw = await service.get_events("session", before_seq_id=2, limit=1)
        assert raw[0].content["runtime_event"]["snapshot"]["parts"][0]["data"] == value
        chunk, offset = await service.get_history_item_content("session", 1, 0, 32)
        assert chunk and offset == 32
    finally:
        await service.delete_session("session")
        if backend == "postgres":
            await service.aclose()
