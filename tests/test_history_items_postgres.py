"""Cursor coverage across an invocation larger than the legacy projection budget."""

import os
import uuid

import httpx
import pytest

from ksadk.server.composition import configure_runtime_app
from ksadk.server.factory import RuntimeAppConfig, create_runtime_app
from ksadk.sessions._postgres_tables import KSADK_PG_EVENTS_TABLE
from ksadk.sessions.postgres_service import PostgresSessionService

EVENT_COUNT = 17_328
MESSAGES = "/agentengine/api/v1/ListSessionMessages"


@pytest.mark.asyncio
async def test_existing_long_invocation_snapshot_retry_and_reconnect():
    service = PostgresSessionService(
        dsn=os.environ["KSADK_TEST_POSTGRES_DSN"], namespace=f"items_{uuid.uuid4().hex}",
    )
    app = create_runtime_app(RuntimeAppConfig(
        route_groups={"sessions"}, session_service_provider=lambda: service,
    ), configure_runtime_app)
    session = "historical-session"
    request = {"SessionId": session, "AgentId": "agent", "HistoryView": "items-v1", "Limit": 200}

    async def insert(start, stop):
        # Legacy rows, a single invocation, written before any item-view read.
        async with service._connection(write=True) as connection:
            await connection.execute(f"""
                INSERT INTO {KSADK_PG_EVENTS_TABLE}
                    (namespace, session_id, id, author, event_type, content_json,
                     timestamp, seq_id, invocation_id)
                SELECT $1, $2, 'event-' || n, 'assistant', 'assistant_message',
                       jsonb_build_object('text', 'payload-' || n), n, n, 'long-run'
                FROM generate_series($3::int, $4::int) n
            """, service.namespace, session, start, stop)

    async def read(client, **params):
        response = await client.post(MESSAGES, json={**request, **params})
        assert response.status_code == 200, response.text[:300]
        data = response.json()["Data"]
        assert data.get("HistoryView") == "items-v1"
        for item in data["Items"]:
            n = item["SeqId"]
            assert item["Event"]["EventId"] == f"event-{n}"
            assert item["Event"]["Content"]["text"] == f"payload-{n}"
        return data

    async def walk(client, page, *, forward=False):
        seqs, ids, cursors = [], set(), set()
        previous_edge = None
        while True:
            rows = page["Items"]
            assert 0 < len(rows) <= request["Limit"]
            positions = [row["SeqId"] for row in rows]
            assert positions == sorted(positions)
            if previous_edge is not None:
                if forward:
                    assert positions[0] > previous_edge
                else:
                    assert positions[-1] < previous_edge
            previous_edge = positions[-1] if forward else positions[0]
            for row in rows:
                assert row["ItemId"] not in ids
                seqs.append(row["SeqId"])
                ids.add(row["ItemId"])
            cursor = page["NextItemCursor"]
            assert bool(cursor) == page["HasMore"]
            if not cursor:
                return seqs
            assert cursor not in cursors
            cursors.add(cursor)
            options = dict(ItemCursor=cursor, HistoryEpoch=page["HistoryEpoch"],
                           SnapshotSeqId=page["SnapshotSeqId"])
            page = await read(client, **options)
            if len(cursors) == 1:
                assert (await read(client, **options))["Items"] == page["Items"]

    try:
        await service.create_session("agent", "user", session)
        await insert(1, EVENT_COUNT)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                                     base_url="http://test") as client:
            first = await read(client)
            assert first["SnapshotSeqId"] == EVENT_COUNT
            token = first["NextItemCursor"]
            stale = await client.post(MESSAGES, json={
                **request, "ItemCursor": token, "HistoryEpoch": "stale",
            })
            assert stale.status_code == 409
            assert stale.json()["ReasonCode"] == "HISTORY_RELOAD_REQUIRED"
            other = await client.post(MESSAGES, json={**request, "ItemCursor": token, "UserId": "other"})
            assert other.status_code in (403, 404)
            await insert(EVENT_COUNT + 1, EVENT_COUNT + 375)
            history = await walk(client, first)
            assert sorted(history) == list(range(1, EVENT_COUNT + 1))
            tail = await read(client, AfterSeqId=EVENT_COUNT, HistoryEpoch=first["HistoryEpoch"])
            changes = await walk(client, tail, forward=True)
            assert changes == list(range(EVENT_COUNT + 1, EVENT_COUNT + 376))
    finally:
        await service.delete_session(session)
        await service.aclose()


@pytest.mark.asyncio
async def test_deferred_unicode_event_can_be_reassembled_and_retried():
    import json

    from ksadk.sessions.base import SessionEvent
    from ksadk.sessions.resilient import ResilientSessionService

    service = ResilientSessionService(PostgresSessionService(
        dsn=os.environ["KSADK_TEST_POSTGRES_DSN"], namespace=f"chunk_{uuid.uuid4().hex}",
    ))
    session = "large-output"
    app = create_runtime_app(RuntimeAppConfig(
        route_groups={"sessions"}, session_service_provider=lambda: service,
    ), configure_runtime_app)
    req = {"AgentId": "agent", "SessionId": session, "HistoryView": "items-v1"}
    # Large canonical snapshots must fit the normal write deadline as well as
    # the manifest budget. A repeated/inlined search of snapshot.parts can
    # make the write cost proportional to both the body size and header fields.
    original = {"runtime_event": {"event_type": "item.completed", "item_kind": "tool_result",
                                 "snapshot": {"parts": [{"content_type": "tool_result",
                                                        "call_id": "synthetic",
                                                        "result": "分块🌍" * 1_700_000}]}}}
    metadata = {"ksadk_canonical_runtime_event": True}
    try:
        await service.create_session("agent", "user", session)
        await service.append_event(session, SessionEvent(
            id="output", event_type="item.completed", invocation_id="run", content=original,
            metadata=metadata,
        ))
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                                     base_url="http://test") as client:
            response = await client.post(MESSAGES, json=req)
            assert response.status_code == 200, response.text[:300]
            assert len(response.content) < 4096
            data = response.json()["Data"]
            assert data["Items"][0]["ToolRef"] == {
                "CallId": "synthetic", "Kind": "result", "Status": "completed",
            }
            ref = data["Items"][0]["ContentRef"]
            request = {**req, "HistoryEpoch": data["HistoryEpoch"],
                       "SnapshotSeqId": data["SnapshotSeqId"], "ContentSeqId": ref["SeqId"]}
            parts = []
            offset = 0
            while True:
                response = await client.post(MESSAGES, json={**request, "ContentOffset": offset})
                assert response.status_code == 200, response.text[:300]
                part = response.json()["Data"]
                if offset == 0:
                    retry = await client.post(MESSAGES, json={**request, "ContentOffset": offset})
                    assert retry.json()["Data"] == part
                parts.append(part["ContentChunk"])
                next_offset = part["NextContentOffset"]
                if next_offset is None:
                    break
                assert next_offset == offset + len(parts[-1])
                assert next_offset > offset
                offset = next_offset
            assert len(parts) > 1
            assert json.loads("".join(parts)) == [original, metadata]
    finally:
        await service.delete_session(session)
        await service.aclose()


@pytest.mark.asyncio
async def test_migration_preserves_legacy_offsets_and_transactional_chunks():
    import json

    from ksadk.sessions._postgres_history_backfill import backfill
    from ksadk.sessions._postgres_tables import ITEM_CHUNK_BYTES, KSADK_PG_ITEM_CHUNKS
    from ksadk.sessions.base import SessionEventQuery
    from tests.postgres_isolation import isolated_postgres_dsn

    # Use the historical INSERT column list so this covers older live writers, too.
    insert = f"""
        INSERT INTO {KSADK_PG_EVENTS_TABLE}
        (namespace,session_id,seq_id,id,author,event_type,timestamp,content_json,metadata_json)
        VALUES ('default','s',$1,$2,'tool','tool_result',0,$3::jsonb,'{{"k":"v"}}'::jsonb)
        ON CONFLICT (namespace,id) DO NOTHING
    """
    value = {"text": "工具🌍" * 70000}
    payload = json.dumps(value, ensure_ascii=False)
    async with isolated_postgres_dsn(os.environ["KSADK_TEST_POSTGRES_DSN"]) as dsn:
        service = PostgresSessionService(dsn=dsn)
        try:
            await service.create_session("a", "u", "s")
            async with service._connection(write=True) as c:
                await c.execute(f"""
                    DROP TRIGGER ksadk_measure_item ON {KSADK_PG_EVENTS_TABLE};
                    DROP TRIGGER ksadk_chunk_item ON {KSADK_PG_EVENTS_TABLE};
                    ALTER TABLE {KSADK_PG_EVENTS_TABLE} DROP COLUMN history_body_bytes;
                    DROP TABLE {KSADK_PG_ITEM_CHUNKS}
                """)
                await c.execute(insert, 1, "old", payload)
                original = await c.fetchval(f"""
                    SELECT '[' || content_json::text || ',' || metadata_json::text || ']'
                    FROM {KSADK_PG_EVENTS_TABLE} WHERE namespace='default' AND id='old'
                """)
        finally:
            await service.aclose()

        service = PostgresSessionService(dsn=dsn)
        try:
            await service._ensure_schema()
            async with service._connection(write=True) as c:
                size = await c.fetchval(f"SELECT history_body_bytes FROM {KSADK_PG_EVENTS_TABLE}")
                assert size is None
                opted_in = insert.replace(
                    "metadata_json)", "metadata_json,history_body_bytes)",
                ).replace("::jsonb)", "::jsonb,-1)")
                await c.execute(opted_in, 2, "new", payload)
                await c.execute(opted_in, 2, "new", payload)
                with pytest.raises(ValueError, match="rollback"):
                    async with c.transaction():
                        await c.execute(opted_in, 3, "rollback", payload)
                        raise ValueError("rollback")
                await c.execute(insert, 4, "old-tail", payload)
                chunks = await c.fetch(f"""
                    SELECT seq_id,char_start,char_length(part) AS chars,octet_length(part) AS bytes
                    FROM {KSADK_PG_ITEM_CHUNKS} ORDER BY char_start
                """)
                assert len(chunks) > 3 and {r["seq_id"] for r in chunks} == {2}
                assert max(r["bytes"] for r in chunks) <= ITEM_CHUNK_BYTES
                assert sum(r["chars"] for r in chunks) == len(original)
            rows = await service.get_history_item_manifest_window(
                SessionEventQuery(session_ids=["s"], limit=5), byte_limit=512 * 1024,
            )
            assert [(e.id, deferred) for e, deferred in rows] == [
                ("old", True), ("new", True), ("old-tail", True),
            ]
            for seq in (1, 2):
                for offset in (0, chunks[1]["char_start"] - 1, len(original) - 1, len(original)):
                    piece, next_pos = await service.get_history_item_content("s", seq, offset, 321)
                    assert piece == original[offset:offset + 321]
                    assert next_pos == (offset + 321 if offset + 321 < len(original) else None)
            # Opt-in backfill of an existing event, including mid-read offsets.
            async with service._connection(write=True) as c:
                assert await backfill(c, "default", batch_size=1) == 2
                assert await backfill(c, "default", batch_size=1) == 0
                assert await c.fetchval(f"""
                    SELECT count(*) FROM {KSADK_PG_ITEM_CHUNKS} WHERE seq_id IN (1,4)
                """) == 2 * len(chunks)
            offset = chunks[1]["char_start"] - 1
            piece, _ = await service.get_history_item_content("s", 1, offset, 80001)
            assert piece == original[offset:offset + 80001]
            # Legacy replay sees the same complete event payload as before migration.
            assert [e.content for e in await service.get_events("s", limit=3)] == [value] * 3
            await service.delete_session("s")
            async with service._connection() as c:
                assert await c.fetchval(f"SELECT count(*) FROM {KSADK_PG_ITEM_CHUNKS}") == 0
        finally:
            await service.aclose()


@pytest.mark.asyncio
async def test_old_writer_role_needs_no_chunk_privileges(monkeypatch):
    from contextlib import asynccontextmanager

    from ksadk.sessions._postgres_tables import KSADK_PG_ITEM_CHUNKS
    from tests.postgres_isolation import isolated_postgres_dsn

    async with isolated_postgres_dsn(os.environ["KSADK_TEST_POSTGRES_DSN"]) as dsn:
        service = PostgresSessionService(dsn=dsn)
        try:
            await service.create_session("a", "u", "s")
            async with service._connection(write=True) as c:
                async with c.transaction():
                    role = "history_writer_" + uuid.uuid4().hex
                    schema = await c.fetchval("SELECT current_schema()")
                    await c.execute(f'CREATE ROLE "{role}"')
                    await c.execute(f'GRANT USAGE ON SCHEMA "{schema}" TO "{role}"')
                    await c.execute(f'GRANT SELECT, INSERT ON {KSADK_PG_EVENTS_TABLE} TO "{role}"')
                    await c.execute(f'SET LOCAL ROLE "{role}"')
                    assert not await c.fetchval(
                        "SELECT has_table_privilege(current_user,$1,'INSERT')",
                        KSADK_PG_ITEM_CHUNKS,
                    )
                    for seq, extra_col, marker in [(1, "", ""), (2, ",history_body_bytes", ",-1")]:
                        await c.execute(f"""
                            INSERT INTO {KSADK_PG_EVENTS_TABLE}
                            (namespace,session_id,id,seq_id,author,event_type,timestamp,content_json{extra_col})
                            VALUES ('default','s',$1,$2,'tool','result',0,
                                    jsonb_build_object('text',repeat('x', 300000)){marker})
                        """, str(seq), seq)

                    @asynccontextmanager
                    async def restricted_connection():
                        yield c

                    with monkeypatch.context() as patch:
                        patch.setattr(service, "_connection", restricted_connection)
                        part, next_offset = await service.get_history_item_content("s", 1, 100, 10)
                        assert part == "x" * 10 and next_offset == 110
                    await c.execute("RESET ROLE")
                    assert await c.fetchval(f"""
                        SELECT count(*) FROM {KSADK_PG_EVENTS_TABLE}
                        WHERE history_body_bytes IS NULL
                    """) == 2
                    await c.execute(f'DROP OWNED BY "{role}"')
                    await c.execute(f'DROP ROLE "{role}"')
        finally:
            await service.aclose()


@pytest.mark.asyncio
async def test_kernel_ingress_can_write_before_session_schema_upgrade():
    from ksadk.kernel.postgres_store import PostgresKernelEventLog
    from tests.kernel.test_postgres_store import runtime_envelope
    from tests.postgres_isolation import isolated_postgres_dsn

    async with isolated_postgres_dsn(os.environ["KSADK_TEST_POSTGRES_DSN"]) as dsn:
        service = PostgresSessionService(dsn=dsn)
        try:
            await service.create_session("a", "u", "kernel-session")
            async with service._connection(write=True) as c:
                await c.execute(f"""
                    DROP TRIGGER ksadk_measure_item ON {KSADK_PG_EVENTS_TABLE};
                    DROP TRIGGER ksadk_chunk_item ON {KSADK_PG_EVENTS_TABLE};
                    ALTER TABLE {KSADK_PG_EVENTS_TABLE} DROP COLUMN history_body_bytes
                """)
            writer = PostgresKernelEventLog(service._pool)
            original = runtime_envelope("kernel-session")
            persisted = await writer.append(original)
            assert persisted.event_id == original.event_id and persisted.seq == 1
            assert (await writer.append(original)).seq == 1
        finally:
            await service.aclose()


@pytest.mark.asyncio
async def test_legacy_tool_calls_and_model_facts_survive_page_boundaries():
    """Old 0.8 stream rows, v1 payloads and canonical v2 facts in one durable session."""
    import json

    service = PostgresSessionService(
        dsn=os.environ["KSADK_TEST_POSTGRES_DSN"], namespace=f"semantic_{uuid.uuid4().hex}",
    )
    session = "mixed-history"
    run = "parallel-search"
    prompt = {"role": "user", "parts": [{"text": "比较两个地点 🌏"}]}
    reasoning = {"role": "model", "parts": [{"text": "分别查询"}]}
    result = {"rows": [{"name": "东", "value": 0}], "more": False}

    def call(call_id, city):
        return ("tool_call", {"role": "model", "parts": [{"text": "search"}]},
                {"tool_call_id": call_id, "run_id": run, "tool_name": "search",
                 "tool_args": {"city": city, "options": {"years": [2025, 2026]}}})

    def reply(call_id, value):
        return ("tool_result", {"role": "user", "parts": [{"text": str(value)}]},
                {"tool_call_id": call_id, "run_id": run, "tool_name": "search", "tool_output": value,
                 "tool_receipt": {"tool_call_id": call_id, "idempotency_key": "done-" + call_id}})

    facts = [
        ("user_message", prompt, {}),
        ("reasoning", reasoning, {"reasoning": "分别查询", "stream_boundary": "before_text"}),
        call("east", "东"), call("west", "西"),
        reply("east", result), reply("west", {"rows": [], "more": False}),
        ("assistant_message", {"role": "model", "parts": [{"text": "查完了"}]},
         {"usage": {"input_tokens": 31, "output_tokens": 8}, "response_id": "r-history"}),
        ("tool.call.begin", {"payload": {"call_id": "v1", "name": "search", "args": {"q": "🌏"}}},
         {"ksadk_runtime_event": True}),
        ("tool.call.end", {"payload": {"call_id": "v1", "name": "search",
                                      "result": {"nested": [1, False]}}},
         {"ksadk_runtime_event": True}),
        ("item.completed", {"runtime_event": {
            "schema_version": 2, "event_type": "item.completed", "item_id": "tool-item",
            "item_kind": "tool_result", "run_id": run, "scope_id": "scope",
            "snapshot": {"parts": [{"content_type": "tool_result", "part_id": "part",
                                    "call_id": "v2", "result": {"rows": [1]}, "is_error": False}]},
        }}, {"ksadk_canonical_runtime_event": True}),
    ]
    app = create_runtime_app(RuntimeAppConfig(
        route_groups={"sessions"}, session_service_provider=lambda: service,
    ), configure_runtime_app)
    try:
        await service.create_session("agent", "user", session)
        # Old writers insert no derived history columns.
        async with service._connection(write=True) as c:
            await c.executemany(f"""
                INSERT INTO {KSADK_PG_EVENTS_TABLE}
                    (namespace,session_id,id,seq_id,event_type,author,invocation_id,
                     content_json,metadata_json,timestamp)
                VALUES ($1,$2,$3,$4,$5,$6,$7,$8::jsonb,$9::jsonb,$10)
            """, [
                (service.namespace, session, f"e-{n}", n, kind,
                 "user" if kind == "user_message" else "agent", run,
                 json.dumps(content), json.dumps(meta), 100 - n)
                for n, (kind, content, meta) in enumerate(facts, 1)
            ])
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                                     base_url="http://test") as client:
            ref = {"AgentId": "agent", "UserId": "user", "SessionId": session}
            events_action = "/agentengine/api/v1/ListSessionEvents"
            probe = await client.post(events_action, json={**ref, "Limit": 1, "BeforeSeqId": 1})
            assert probe.status_code == 200, probe.text
            assert probe.json()["Data"]["Events"] == []
            assert probe.json()["Data"]["HistoryViews"] == ["items-v1", "timeline-v1"]
            assert probe.json()["Data"]["SnapshotSeqId"] == len(facts)
            denied = await client.post(events_action, json={**ref, "UserId": "another"})
            assert denied.status_code == 404
            params = {**ref, "HistoryView": "items-v1", "Limit": 1}
            for n in range(len(facts), 0, -1):
                page = (await client.post(MESSAGES, json=params)).json()["Data"]
                item, = page["Items"]
                kind, content, meta = facts[n - 1]
                assert (item["SeqId"], item["ItemId"], item["InvocationId"]) == (n, f"e-{n}", run)
                assert item["EventType"] == kind and item["Event"]["Metadata"] == meta
                assert {k: item["Event"]["Content"][k] for k in content} == content
                assert page["HasMore"] == (n > 1)
                params["ItemCursor"] = page["NextItemCursor"]
            response = await client.post(MESSAGES, json={**ref, "IncludeToolEvents": True,
                                                         "IncludeReasoning": True})
            assert response.status_code == 200, response.text
            messages = response.json()["Data"]["Messages"]
            assert any(m["Content"]["text"] == "比较两个地点 🌏" for m in messages)
            answer = next(m for m in messages if m["Content"]["text"] == "查完了")
            assert [entry["text"] for entry in answer["Reasoning"]] == ["分别查询"]
            tools = {t["ToolCallId"]: t for t in answer["ToolEvents"] if t.get("ToolCallId")}
            assert tools["east"]["Args"]["city"] == "东" and tools["east"]["Result"] == result
            assert tools["west"]["Args"]["city"] == "西" and tools["west"]["Result"]["rows"] == []
            assert tools["v1"]["Result"] == {"nested": [1, False]}
    finally:
        await service.delete_session(session)
        await service.aclose()


@pytest.mark.asyncio
async def test_model_history_skips_legacy_progress_before_fetch_but_item_cursor_keeps_it():
    from ksadk.sessions.base import SessionEventQuery
    from ksadk.sessions.model_history import read_model_history

    service = PostgresSessionService(
        dsn=os.environ["KSADK_TEST_POSTGRES_DSN"], namespace=f"model_{uuid.uuid4().hex}",
    )
    session = "legacy-progress"
    try:
        await service.create_session("agent", "user", session)
        async with service._connection(write=True) as connection:
            await connection.execute(f"""
                INSERT INTO {KSADK_PG_EVENTS_TABLE}
                    (namespace, session_id, id, author, event_type, content_json,
                     timestamp, seq_id, invocation_id)
                SELECT $1, $2, 'e-' || n, 'assistant',
                       CASE n WHEN 1 THEN 'user_message' WHEN 2 THEN 'tool_call'
                         WHEN 17327 THEN 'tool_result' WHEN 17328 THEN 'assistant_message'
                         ELSE 'progress' END,
                       jsonb_build_object('text', 'entry-' || n), n, n, 'long-run'
                FROM generate_series(1, 17328) AS n
            """, service.namespace, session)
        rows = await read_model_history(service, session)
        assert [row.seq_id for row in rows] == [1, 2, 17327, 17328]
        suffix = await read_model_history(service, session, after_seq_id=17326)
        assert [row.id for row in suffix] == ["e-17327", "e-17328"]
        raw = await service.get_events(session, after_seq_id=2, limit=1, before_seq_id=4)
        assert raw[0].event_type == "progress"
        manifest = await service.get_history_item_manifest_window(
            SessionEventQuery(session_ids=[session], after_seq_id=2, limit=1,
                              from_start=True, order_by_seq=True), byte_limit=512 * 1024,
        )
        assert manifest[0][0].id == "e-3"
    finally:
        await service.delete_session(session)
        await service.aclose()


@pytest.mark.asyncio
async def test_model_replay_keeps_positions_without_loading_stream_deltas_or_internal_graph_state():
    from ksadk.conversations.context import build_history_from_events, project_responses_history
    from ksadk.sessions.base import SessionEvent
    from ksadk.sessions.model_history import read_model_history

    service = PostgresSessionService(
        dsn=os.environ["KSADK_TEST_POSTGRES_DSN"], namespace=f"model_sparse_{uuid.uuid4().hex}",
    )
    session = "ongoing-chat"
    updates = {"framework": "langgraph", "metadata": {"channel": "updates", "visibility": "internal"}}
    source = {"framework": "langgraph", "metadata": {"channel": "values", "visibility": "internal"}}
    try:
        await service.create_session("agent", "user", session)
        for kind, item_kind, extra, provider in [
            ("user_message", "", {"parts": [{"text": "question"}]}, {}),
            ("item.updated", "reasoning", {}, {}),
            ("item.updated", "message", {}, {}),
            ("item.completed", "data", {}, source),
            ("item.completed", "data", {}, updates),
            ("item.completed", "data", {"audit": "preserved"}, updates),
            ("item.completed", "data", {}, {**source, "protocol": "a2ui"}),
            ("item.completed", "data", {}, {**updates, "protocol": "a2ui"}),
            ("item.completed", "data", {}, {
                **updates, "metadata": {**updates["metadata"], "protocol": "a2ui"},
            }),
            ("item.completed", "data", {}, {
                **updates, "metadata": {**updates["metadata"], "conversation_visibility": "public"},
            }),
            ("item.completed", "data", {}, {**updates, "framework": "custom"}),
            ("item.completed", "message", {}, {}),
            ("item.updated", "message", {"parts": [{"text": "legacy text"}]}, {}),
            ("assistant_message", "", {"parts": [{"text": "answer"}]}, {}),
        ]:
            frame = {"schema_version": 2, "item_kind": item_kind, "source": provider,
                     "event_type": kind, "snapshot": {"parts": [{"content_type": "data", "data": "z" * 18000}]}}
            body = {"runtime_event": frame, "session_event": {"family": "runtime", "payload": frame}, **extra} if item_kind else extra
            await service.append_event(session, SessionEvent(
                id=uuid.uuid4().hex, event_type=kind, content=body, invocation_id="turn",
            ))
        full = await service.get_events(session)
        sparse = await read_model_history(service, session)
        assert [e.seq_id for e in sparse] == [e.seq_id for e in full]
        assert [e.content for e in sparse[1:5]] == [{}, {}, {}, {}]
        assert sparse[5].content == {"audit": "preserved"}
        assert [e.content for e in sparse[6:]] == [e.content for e in full[6:]]
        assert (await read_model_history(service, session, after_seq_id=full[3].seq_id))[0].content == {}
        assert (await service.get_events(session))[4].content == full[4].content
        for project in (build_history_from_events, project_responses_history):
            assert project(sparse) == project(full)
        assert (await service.get_events(session))[3].content == full[3].content
    finally:
        await service.delete_session(session)
        await service.aclose()


@pytest.mark.asyncio
async def test_model_history_scales_compact_cursor_without_losing_events(monkeypatch):
    from asyncpg.cursor import Cursor
    from ksadk.sessions.model_history import read_model_history

    service = PostgresSessionService(
        dsn=os.environ["KSADK_TEST_POSTGRES_DSN"], namespace=f"replay_{uuid.uuid4().hex}",
    )
    session = "compact-history"
    sizes = []
    fetch = Cursor.fetch

    async def observed(cursor, n, **kwargs):
        sizes.append(n)
        return await fetch(cursor, n, **kwargs)

    try:
        await service.create_session("agent", "user", session)
        async with service._connection(write=True) as connection:
            await connection.execute(f"""
                INSERT INTO {KSADK_PG_EVENTS_TABLE}
                    (namespace, session_id, id, author, event_type, content_json,
                     timestamp, seq_id, invocation_id)
                SELECT $1, $2, 'e-' || n, 'assistant', 'item.updated',
                       jsonb_build_object('runtime_event', jsonb_build_object(
                           'schema_version', 2, 'event_type', 'item.updated',
                           'item_kind', 'message', 'update', 'delta')),
                       n, n, 'long-run'
                FROM generate_series(1, 8192) AS n
            """, service.namespace, session)
        monkeypatch.setattr(Cursor, "fetch", observed)
        rows = await read_model_history(service, session)
        assert [row.seq_id for row in rows] == list(range(1, 8193))
        assert all(row.content == {} for row in rows)
        assert 0 < len(sizes) < 40, len(sizes)
        assert max(sizes) <= 512
        sizes.clear()
        original = await service.get_events(session, after_seq_id=7999)
        assert original[-1].content["runtime_event"]["update"] == "delta"
        assert max(sizes) <= 64
    finally:
        await service.delete_session(session)
        await service.aclose()


@pytest.mark.asyncio
async def test_only_empty_kernel_delta_markers_can_leave_model_input():
    from ksadk.sessions.base import SessionEvent
    from ksadk.sessions.model_history import read_model_history

    service = PostgresSessionService(
        dsn=os.environ["KSADK_TEST_POSTGRES_DSN"], namespace=f"model_{uuid.uuid4().hex}",
    )
    session = "model-markers"
    envelope = {"ksadk_session_event_envelope": True, "family": "runtime", "schema_version": 1}
    try:
        await service.create_session("agent", "user", session)
        cases = [
            ("user_message", {"text": "start"}, {}, {}),
            ("item.updated", {}, envelope, {}),
            ("item.updated", {}, {**envelope, "audit": "keep"}, {}),
            ("item.updated", {}, envelope, {"counter": 1}),
            ("item.updated", {"text": "keep"}, envelope, {}),
            ("item.updated", {}, {}, {}),
            ("item.completed", {}, envelope, {}),
            ("item.updated", {}, envelope, {}),
            ("assistant_message", {"text": "end"}, {}, {}),
        ]
        for kind, extra, meta, delta in cases:
            frame = {"schema_version": 2, "event_type": kind, "item_kind": "message"}
            body = {"runtime_event": frame, **extra} if kind.startswith("item.") else extra
            await service.append_event(session, SessionEvent(
                id=uuid.uuid4().hex, event_type=kind, content=body, invocation_id="turn",
                metadata=meta, state_delta=delta,
            ))
        original = await service.get_events(session)
        sparse = await read_model_history(service, session)
        assert [r.seq_id for r in sparse] == [1, 3, 4, 5, 6, 7, 9]
        assert sparse[1].metadata["audit"] == "keep" and sparse[2].state_delta == {"counter": 1}
        assert [r.seq_id for r in await read_model_history(service, session, after_seq_id=6)] == [7, 9]
        assert len(original) == 9 and await service.get_events(session) == original
    finally:
        await service.delete_session(session)
        await service.aclose()
