"""PostgreSQL graph snapshot storage and timeline replay."""

# ruff: noqa: F811
import json
import time

import pytest

from ksadk.events.canonical import ItemCompleted, SourceRef
from ksadk.events.canonical_store import RuntimeEventStore
from ksadk.events.content import ContentSnapshot, DataContent
from ksadk.kernel.contracts import ActivationWriteGuard
from ksadk.kernel.postgres_store import PostgresFencedSessionEventStore
from ksadk.sessions._postgres_tables import KSADK_PG_EVENTS_TABLE, KSADK_PG_ITEM_CHUNKS
from ksadk.sessions.base import SessionEventQuery
from ksadk.sessions.postgres_service import PostgresSessionService
from tests.kernel.store_conformance import SESSION, lease_request
from tests.kernel.test_postgres_store import (  # noqa: F401
    kernel_postgres_server_dsn,
    pg_dsn,
    pg_store,
)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "channel,visibility,protocol,compact",
    [
        ("values", "internal", None, True),
        ("updates", "hidden", None, True),
        ("updates", "public", None, False),
        ("values", "internal", "a2ui", False),
    ],
)
async def test_graph_snapshot_storage_and_replay(
    pg_store, pg_dsn, channel, visibility, protocol, compact
):
    lease = await pg_store.acquire_activation(lease_request("state-owner"))
    guard = ActivationWriteGuard(
        activation_id=lease.activation_id, fencing_token=lease.fencing_token
    )
    view = RuntimeEventStore(PostgresFencedSessionEventStore(pg_store), session_id=SESSION)
    value = "业务记录" * 130_000
    fact = ItemCompleted(
        schema_version=2,
        event_id="state-write",
        seq=0,
        timestamp=time.time(),
        run_id="run",
        scope_id="scope",
        item_id="state",
        item_kind="data",
        source=SourceRef(
            framework="langgraph",
            protocol=protocol,
            metadata={
                "channel": channel,
                "conversation_visibility": visibility,
            },
        ),
        snapshot=ContentSnapshot(parts=(DataContent(part_id="state", data={"value": value}),)),
    )
    stored = await view.append(fact, guard=guard)
    row = await pg_store._pool.fetchrow(
        f"""SELECT id, octet_length(content_json::text) AS bytes,
                (SELECT count(*) FROM {KSADK_PG_ITEM_CHUNKS} c WHERE c.namespace=e.namespace
                 AND c.session_id=e.session_id AND c.seq_id=e.seq_id) AS chunks
            FROM {KSADK_PG_EVENTS_TABLE} e WHERE session_id=$1 AND seq_id=$2""",
        SESSION,
        stored.seq,
    )
    assert (row["bytes"] < len(value.encode()) + 8192) is compact
    assert (row["chunks"] == 0) is compact
    assert stored.snapshot == fact.snapshot
    assert await view.event_by_id(SESSION, fact.event_id) == stored
    assert await view.append(fact, guard=guard) == stored
    service = PostgresSessionService(dsn=pg_dsn)
    try:
        raw = await service.get_event_by_id(SESSION, row["id"])
        runtime = raw.content["runtime_event"]
        payload = raw.content["session_event"]["payload"]
        assert runtime["seq"] == stored.seq and payload["seq"] == fact.seq
        assert runtime["snapshot"] == payload["snapshot"] == fact.snapshot.model_dump(mode="json")
        query = SessionEventQuery(
            session_ids=[SESSION], before_seq_id=stored.seq + 1, limit=1, order_by_seq=True
        )
        [(item, deferred)] = await service.get_history_item_manifest_window(
            query, byte_limit=524288
        )
        assert item.seq_id == stored.seq and deferred is not compact
        if compact:
            assert len(json.dumps(item.content)) < 1024
            pieces, offset = [], 0
            while offset is not None:
                piece, offset = await service.get_history_item_content(
                    SESSION, stored.seq, offset, 256 * 1024
                )
                pieces.append(piece)
            assert json.loads("".join(pieces))[0] == raw.content
        else:
            chunk, offset = await service.get_history_item_content(SESSION, stored.seq, 0, 256)
            assert chunk and offset == 256
    finally:
        await service.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize("suffix", ["", "!"], ids=["merged", "exactly-128-KiB"])
async def test_timeline_page_preserves_partial_oldest_group(pg_store, pg_dsn, suffix):
    # A 3,200-row probe sees exactly 100 groups, but only part of the oldest.
    # The full 4,096 appends occupy either 31 or 32 bytes each, not characters.
    chunks = [f"{n:04d}" + "文" * 9 + suffix for n in range(4096)]
    reasoning = {"item_kind": "reasoning", "item_id": "reason"}
    frames = [{"event_type": "item.started", **reasoning}]
    frames.extend(
        {
            "event_type": "item.updated",
            "item_kind": "message",
            "item_id": "answer",
            "op": "append",
            "update": {"part_id": "text", "content_type": "text", "text": text},
        }
        for text in chunks
    )
    for n in range(99):
        part = (
            {"content_type": "tool_result", "call_id": str(n), "result": {"count": n}}
            if n % 2 == 0
            else {"content_type": "data", "data": {"surfaceId": str(n)}}
        )
        frames.append(
            {
                "event_type": "item.completed",
                "item_kind": part["content_type"],
                "item_id": str(n),
                "source": {"framework": "langgraph", **({"protocol": "a2ui"} if n % 2 else {})},
                "snapshot": {"parts": [part]},
            }
        )
    snapshot = len(frames)
    frames.append({"event_type": "item.completed", **reasoning, "snapshot": {"parts": []}})
    bodies = [{"runtime_event": {"run_id": "run", "scope_id": "root", **frame}} for frame in frames]
    await pg_store._pool.executemany(
        f"""INSERT INTO {KSADK_PG_EVENTS_TABLE}
            (namespace, session_id, id, seq_id, author, timestamp, invocation_id,
             event_type, content_json, history_body_bytes)
            VALUES ('default', $1, $2, $3, 'agent', 0, 'run', $4, $5::jsonb, -1)""",
        [
            (SESSION, f"row-{i}", i, body["runtime_event"]["event_type"], json.dumps(body))
            for i, body in enumerate(bodies, 1)
        ],
    )
    await pg_store._pool.execute(f"ANALYZE {KSADK_PG_EVENTS_TABLE}")
    service = PostgresSessionService(dsn=pg_dsn)

    async def page(before, watermark=snapshot):
        query = SessionEventQuery(
            session_ids=[SESSION],
            before_seq_id=before,
            limit=100,
            order_by_seq=True,
            history_timeline=True,
            history_snapshot_seq_id=watermark,
        )
        rows = await service.get_history_item_manifest_window(query, byte_limit=524288)
        assert not any(deferred for _, deferred in rows)
        return [(item.seq_id, item.content) for item, _ in rows]

    try:
        head = await page(snapshot + 1)
        last_append = 1 + len(chunks)
        assert head[1:] == list(enumerate(bodies[last_append:snapshot], last_append + 1))
        # At the byte threshold the full span cannot be folded. The last
        # fragment occupies the remaining slot and the rest fit the older page.
        assert head[0][0] == (last_append if suffix else 2)
        older = await page(head[0][0])
        assert older[0] == (1, {"runtime_event": {"item_kind": "reasoning"}})
        assert [seq for seq, _ in older[1:]] == ([2] if suffix else [])
        text = [body["runtime_event"]["update"]["text"] for _, body in older[1:] + head[:1]]
        assert "".join(text) == "".join(chunks)
        assert await page(2, snapshot + 1) == [(1, {})]
    finally:
        await service.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["upload", "takeover"])
async def test_snapshot_upload_precedes_both_locks_and_rechecks_owner(pg_store, monkeypatch, failure):
    from ksadk.kernel.errors import StaleFenceError
    from ksadk.sessions.db_budget import TimedDatabaseConnection
    from tests.kernel.test_postgres_store import expire_lease

    owner = await pg_store.acquire_activation(lease_request("first"))
    guard = ActivationWriteGuard(activation_id=owner.activation_id, fencing_token=owner.fencing_token)
    view = RuntimeEventStore(PostgresFencedSessionEventStore(pg_store), session_id=SESSION)
    fact = ItemCompleted(
        schema_version=2, event_id="handover", seq=0, timestamp=time.time(),
        run_id="run", scope_id="scope", item_id="state", item_kind="data",
        source=SourceRef(framework="langgraph", metadata={"channel": "values", "visibility": "internal"}),
        snapshot=ContentSnapshot(parts=(DataContent(part_id="state", data={"rows": "图" * 200000}),)),
    )
    fetchval = TimedDatabaseConnection.fetchval
    observed = []

    async def interrupt(connection, query, *args, **kwargs):
        if "ksadk.pending_snapshot" in query and not observed:
            observed.append(True)
            async with pg_store._pool.acquire() as other, other.transaction():
                assert await other.fetchval(
                    "SELECT id FROM ksadk_sessions WHERE id=$1 FOR UPDATE NOWAIT", SESSION
                ) == SESSION
                assert await other.fetchval(
                    "SELECT session_id FROM kernel_activations WHERE session_id=$1 FOR UPDATE NOWAIT",
                    SESSION,
                ) == SESSION
            if failure == "upload":
                raise TimeoutError("upload")
            await expire_lease(pg_store, owner)
            await pg_store.acquire_activation(lease_request("second"))
        return await fetchval(connection, query, *args, **kwargs)

    monkeypatch.setattr(TimedDatabaseConnection, "fetchval", interrupt)
    with pytest.raises(TimeoutError if failure == "upload" else StaleFenceError):
        await view.append(fact, guard=guard)
    assert observed and await view.event_by_id(SESSION, fact.event_id) is None
    current = await pg_store.acquire_activation(lease_request("first" if failure == "upload" else "second"))
    guard = ActivationWriteGuard(activation_id=current.activation_id, fencing_token=current.fencing_token)
    stored = await view.append(fact, guard=guard)
    assert stored.snapshot == fact.snapshot
    assert await view.append(fact, guard=guard) == stored
