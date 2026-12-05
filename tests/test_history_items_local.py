"""Storage compatibility of item pages over existing SQLite session events."""

import json

import pytest

from ksadk.sessions.base import SessionEvent, SessionEventQuery
from ksadk.sessions.local_service import LocalSessionService


@pytest.mark.asyncio
async def test_sqlite_deferred_unicode_event_does_not_hide_neighbors(tmp_path):
    service = LocalSessionService(db_path=tmp_path / "sessions.sqlite")
    session_id = "session"
    await service.create_session("agent", "user", session_id)
    value = {"text": "工具答复 😀" * 4096}
    for seq, content in enumerate(({"text": "a"}, value, {"text": "z"}), 1):
        await service.append_event(session_id, SessionEvent(
            id=f"e-{seq}", event_type="assistant_message", content=content,
        ))
    query = SessionEventQuery(session_ids=[session_id], limit=3, before_seq_id=4, order_by_seq=True)
    rows = await service.get_history_item_manifest_window(query, byte_limit=8192)
    assert [(e.seq_id, deferred) for e, deferred in rows] == [(1, False), (2, True), (3, False)]
    assert rows[1][0].content == {}
    assert await service.get_max_seq_id(session_id) == 3
    pieces, offset = [], 0
    while offset is not None:
        piece, offset = await service.get_history_item_content(session_id, 2, offset, 1024)
        pieces.append(piece)
    assert json.loads("".join(pieces)) == [value, {}]
