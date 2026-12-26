"""Timeline pages preserve visible order without transferring reasoning deltas."""

import json
import os
import uuid

import httpx
import pytest

from ksadk.server.composition import configure_runtime_app
from ksadk.server.factory import RuntimeAppConfig, create_runtime_app
from ksadk.sessions._postgres_timeline import DETAIL_TYPES, reasoning_events_sql
from ksadk.sessions.base import SessionEvent, SessionEventQuery
from ksadk.sessions.postgres_service import PostgresSessionService, _TimedConnection


@pytest.mark.asyncio
async def test_timeline_probe_respects_page_and_original_scan_boundary(monkeypatch):
    service = PostgresSessionService(
        dsn=os.environ["KSADK_TEST_POSTGRES_DSN"],
        namespace=f"probe_{uuid.uuid4().hex}",
    )
    sid = "history"
    await service.create_session("agent", "user", sid)
    try:
        # A dense text run longer than the original scan cap, then discrete items.
        async with service._connection(write=True) as conn:
            await conn.execute(
                """
                INSERT INTO ksadk_events
                    (namespace, session_id, id, author, event_type, content_json,
                     timestamp, seq_id, invocation_id)
                SELECT $1,$2,'row-'||n,'agent',
                    CASE WHEN n<=12801 THEN 'item.updated' ELSE 'user_message' END,
                    CASE WHEN n<=12801 THEN
                      '{"runtime_event":{"item_kind":"message","item_id":"item","op":"append",
                      "update":{"part_id":"part","content_type":"text","text":"x"}}}'::jsonb
                      ELSE '{}'::jsonb END, 0, n, 'run'
                FROM generate_series(1,17000) n
                """,
                service.namespace, sid,
            )
            await conn.execute("ANALYZE ksadk_events")
        scans = []
        fetch = _TimedConnection.fetch

        async def record(self, sql, *args, **kwargs):
            if len(args) == 8 and args[:2] == (service.namespace, sid):
                scans.append(args[6:])
            return await fetch(self, sql, *args, **kwargs)

        monkeypatch.setattr(_TimedConnection, "fetch", record)

        async def page(before, limit):
            scans.clear()
            return await service.get_history_item_manifest_window(
                SessionEventQuery(
                    session_ids=[sid], limit=limit, before_seq_id=before,
                    history_timeline=True, history_snapshot_seq_id=17000,
                ),
                byte_limit=512 * 1024,
            )

        latest = await page(17001, 100)
        assert [event.seq_id for event, _ in latest] == list(range(16901, 17001))
        assert len(scans) == 1 and scans[0][0] <= 4096
        previous = await page(16901, 32)
        assert [event.seq_id for event, _ in previous] == list(range(16869, 16901))
        assert len(scans) == 1 and scans[0][0] < 4096

        [(text, _)] = await page(12802, 100)
        assert len(scans) == 2 and scans[-1] == (12800, 17000)
        assert text.seq_id == 2
        assert text.content["runtime_event"]["update"]["text"] == "x" * 12800
        [(oldest, _)] = await page(text.seq_id, 100)
        assert oldest.seq_id == 1 and len(scans) == 1
    finally:
        await service.delete_session(sid)
        await service.aclose()


@pytest.mark.asyncio
async def test_timeline_pages_and_deferred_reasoning():
    service = PostgresSessionService(
        dsn=os.environ["KSADK_TEST_POSTGRES_DSN"],
        namespace=f"timeline_{uuid.uuid4().hex}",
    )
    app = create_runtime_app(
        RuntimeAppConfig(
            route_groups={"sessions"},
            session_service_provider=lambda: service,
        ),
        configure_runtime_app,
    )
    sid = "history"
    await service.create_session("agent", "user", sid)

    def frame(kind, item, suffix, **payload):
        return SessionEvent(
            id=suffix,
            session_id=sid,
            event_type=kind,
            invocation_id="run",
            content={
                "runtime_event": {
                    "schema_version": 2,
                    "event_type": kind,
                    "event_id": suffix,
                    "item_kind": item,
                    "item_id": item,
                    "run_id": "run",
                    "scope_id": "root",
                    "source": {"framework": "langgraph"},
                    **payload,
                }
            },
        )

    async def add(kind, item, suffix, **payload):
        return await service.append_event(sid, frame(kind, item, suffix, **payload))

    def text(value):
        return {"content_type": "text", "part_id": "text", "text": value}

    try:
        await service.append_event(
            sid,
            SessionEvent(
                id="user",
                session_id=sid,
                author="user",
                event_type="user_message",
                content={"parts": [{"text": "question"}]},
                invocation_id="run",
            ),
        )
        reason = await add(
            "item.started", "reasoning", "reason", initial={"parts": [text("start ")]}
        )
        async with service._connection(write=True) as conn:
            await conn.execute(
                """
                INSERT INTO ksadk_events
                    (namespace, session_id, id, author, event_type, content_json,
                     timestamp, seq_id, invocation_id)
                SELECT $1,$2,'reason-'||n,'langgraph','item.updated',
                  jsonb_build_object('runtime_event',
                    jsonb_build_object('schema_version',2,'event_type','item.updated','item_kind','reasoning',
                        'run_id','run','scope_id','root','item_id','reasoning','op','append',
                        'update',jsonb_build_object('part_id','text','content_type','text','text','思'))),
                    0,n,'run'
                FROM generate_series(3,9002) n
            """,
                service.namespace,
                sid,
            )
        await add("item.started", "message", "text-start")
        left = await add(
            "item.updated", "message", "text-left", op="append", update=text("before ")
        )
        await add("item.updated", "message", "text-left-tail", op="append", update=text("tool"))
        tool = await add("item.started", "tool_call", "tool-call", initial={"parts": []})
        right = await add(
            "item.updated", "message", "text-right", op="append", update=text("after tool")
        )
        await add(
            "item.completed",
            "reasoning",
            "reason-final",
            snapshot={"parts": [text("complete thought")]},
        )
        hidden_frame = frame("item.started", "reasoning", "private", initial=None)
        hidden_payload = hidden_frame.content["runtime_event"]
        hidden_payload["item_id"] = "private-reasoning"
        hidden_payload["source"]["metadata"] = {"conversation_visibility": "internal"}
        hidden = await service.append_event(sid, hidden_frame)

        # A stale cardinality estimate can put the anchor on the inner side
        # of a nested loop. Count scans, not milliseconds or specific indexes.
        async with service._connection() as conn:
            plan = await conn.fetchval(
                "EXPLAIN (ANALYZE, TIMING OFF, FORMAT JSON) "
                + reasoning_events_sql("ksadk_events"),
                service.namespace, sid, reason.seq_id, 0, hidden.seq_id, list(DETAIL_TYPES), 64,
            )
        root = json.loads(plan)[0]["Plan"]
        assert root["Actual Rows"] == 64
        nodes = [root]
        while nodes:
            node = nodes.pop()
            if node.get("Relation Name") == "ksadk_events":
                assert node["Actual Loops"] <= 1
            nodes.extend(node.get("Plans", ()))

        endpoint = "/agentengine/api/v1/ListSessionMessages"
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:

            async def read(**params):
                res = await client.post(
                    endpoint,
                    json={
                        "SessionId": sid,
                        "AgentId": "agent",
                        "HistoryView": "timeline-v1",
                        **params,
                    },
                )
                assert res.status_code == 200, res.text[:300]
                return res.json()["Data"]

            head = await read(Limit=3)
            scope = {"HistoryEpoch": head["HistoryEpoch"], "SnapshotSeqId": head["SnapshotSeqId"]}
            assert [item["SeqId"] for item in head["Items"]] == [
                left.seq_id,
                tool.seq_id,
                right.seq_id,
            ]
            assert (
                head["Items"][0]["Event"]["Content"]["runtime_event"]["update"]["text"]
                == "before tool"
            )
            older = await read(Limit=3, ItemCursor=head["NextItemCursor"], **scope)
            assert [item["SeqId"] for item in older["Items"]] == [1, reason.seq_id, 9003]
            assert older["Items"][1]["ReasoningRef"] == {"SeqId": reason.seq_id}
            assert "Content" not in older["Items"][1]["Event"]
            assert older["HasMore"] is False

            cursor, count, result = 0, 0, {}
            while cursor is not None:
                details = await read(
                    ContentPart="reasoning",
                    ContentSeqId=reason.seq_id,
                    ContentOffset=cursor,
                    **scope,
                )
                for patch in details["ReasoningPatches"]:
                    if patch["Op"] == "snapshot":
                        result.clear()
                    for part, value in patch["Parts"]:
                        result[part] = (
                            result.get(part, "") + value if patch["Op"] == "append" else value
                        )
                        if patch["Op"] == "append":
                            count += len(value)
                cursor = details["NextReasoningAfterSeqId"]
            assert count == 9000
            assert result == {"text": "complete thought"}

            hidden_details = await client.post(
                endpoint,
                json={
                    "SessionId": sid,
                    "HistoryView": "timeline-v1",
                    "ContentPart": "reasoning",
                    "ContentSeqId": hidden.seq_id,
                    **scope,
                },
            )
            assert hidden_details.status_code == 409
            wrong_view = await client.post(
                endpoint,
                json={
                    "SessionId": sid,
                    "HistoryView": "items-v1",
                    "ItemCursor": head["NextItemCursor"],
                    **scope,
                },
            )
            assert wrong_view.status_code == 422
            foreign = await client.post(
                endpoint,
                json={
                    "SessionId": sid,
                    "HistoryView": "timeline-v1",
                    "ContentPart": "reasoning",
                    "ContentSeqId": reason.seq_id,
                    "UserId": "other",
                    **scope,
                },
            )
            assert foreign.status_code in (403, 404)
    finally:
        await service.delete_session(sid)
        await service.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize("wrapped", [False, True])
async def test_reasoning_can_start_empty_and_replace_earlier_parts(wrapped):
    """Old writers may omit the opening snapshot; replacement remains authoritative."""
    service = PostgresSessionService(
        dsn=os.environ["KSADK_TEST_POSTGRES_DSN"],
        namespace=f"reason_empty_{uuid.uuid4().hex}",
    )
    sid = "session"
    app = create_runtime_app(RuntimeAppConfig(
        route_groups={"sessions"}, session_service_provider=lambda: service,
    ), configure_runtime_app)
    try:
        await service.create_session("agent", "user", sid)
        anchor = None
        for index, (kind, data) in enumerate([
            ("item.started", {}),
            ("item.updated", {"op": "append", "update": {
                "part_id": "old", "content_type": "text", "text": "old text",
            }}),
            ("item.snapshot_replaced", {"snapshot": {"parts": [{
                "part_id": "new", "content_type": "text", "text": "replacement",
            }]}}),
            ("item.completed", {"snapshot": {"parts": [{
                "part_id": "new", "content_type": "text", "text": "final text",
            }]}}),
        ]):
            payload = {"item_kind": "reasoning", "run_id": "run", "scope_id": "root",
                       "item_id": "reason", "event_type": kind, **data}
            content = ({"session_event": {"payload": payload}} if wrapped
                       else {"runtime_event": payload})
            event = await service.append_event(sid, SessionEvent(
                id=f"event-{index}", event_type=kind, invocation_id="run", content=content,
            ))
            if anchor is None:
                anchor = event.seq_id
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test",
        ) as client:
            request = {"SessionId": sid, "AgentId": "agent", "HistoryView": "timeline-v1"}
            page = (await client.post("/agentengine/api/v1/ListSessionMessages", json=request))
            assert page.status_code == 200
            history = page.json()["Data"]
            response = await client.post("/agentengine/api/v1/ListSessionMessages", json={
                **request, "ContentPart": "reasoning", "ContentSeqId": anchor,
                "HistoryEpoch": history["HistoryEpoch"],
                "SnapshotSeqId": history["SnapshotSeqId"],
            })
            assert response.status_code == 200
            patches = response.json()["Data"]["ReasoningPatches"]
            assert patches[0] == {"Op": "snapshot", "Parts": []}
            assert patches[-1] == {"Op": "snapshot", "Parts": [["new", "final text"]]}
            result = {}
            for patch in patches:
                if patch["Op"] == "snapshot":
                    result.clear()
                for key, value in patch["Parts"]:
                    result[key] = result.get(key, "") + value if patch["Op"] == "append" else value
            assert result == {"new": "final text"}

            # A terminal snapshot replaces all parts. Keep the opening cursor
            # addressable, but do not offer an empty disclosure on a new read.
            empty = {**payload, "snapshot": {"parts": [
                {"part_id": "new", "content_type": "text", "text": "   "},
            ]}}
            await service.append_event(sid, SessionEvent(
                id="empty-final", event_type="item.completed", invocation_id="run",
                content={"session_event": {"payload": empty}} if wrapped else {"runtime_event": empty},
            ))
            url = "/agentengine/api/v1/ListSessionMessages"
            updated = (await client.post(url, json=request)).json()["Data"]
            row = next(item for item in updated["Items"] if item["SeqId"] == anchor)
            assert "ReasoningRef" not in row and "ContentRef" not in row
            pinned = (await client.post(url, json={
                **request, "HistoryEpoch": history["HistoryEpoch"], "SnapshotSeqId": history["SnapshotSeqId"],
            })).json()["Data"]
            assert any(i.get("ReasoningRef") == {"SeqId": anchor} for i in pinned["Items"])
    finally:
        await service.delete_session(sid)
        await service.aclose()


@pytest.mark.asyncio
async def test_reasoning_tail_keeps_imported_fragments_and_snapshot_boundary():
    """Later runs can reuse item ids. Imports need not preserve the invocation column."""
    service = PostgresSessionService(
        dsn=os.environ["KSADK_TEST_POSTGRES_DSN"],
        namespace=f"reason_tail_{uuid.uuid4().hex}",
    )
    sid = "session"

    async def add(kind, run, invocation, metadata, text, *, wrapped=False, hidden=False):
        part = {"content_type": "text", "part_id": "part", "text": text}
        payload = {
            "item_kind": "reasoning", "run_id": run, "scope_id": "root",
            "item_id": "shared", "event_type": kind,
            "source": {"metadata": {"visibility": "hidden" if hidden else "public"}},
        }
        if kind == "item.updated":
            payload.update(op="append", update=part)
        else:
            payload["initial" if kind == "item.started" else "snapshot"] = {"parts": [part]}
        content = {"session_event": {"payload": payload}} if wrapped else {"runtime_event": payload}
        event = await service.append_event(sid, SessionEvent(
            event_type=kind, invocation_id=invocation, metadata=metadata, content=content,
        ))
        return event.seq_id

    def envelope(run):
        return {"ksadk_session_event_envelope": True, "family": "runtime",
                "family_version": 2, "run_id": run}

    canonical = {"ksadk_canonical_runtime_event": True}
    try:
        await service.create_session("agent", "user", sid)
        first = await add("item.started", "a", "a", canonical, "opening")
        second = await add("item.updated", "a", "a", envelope("a"), "delta")
        await add("item.completed", "b", "b", envelope("b"), "unrelated", wrapped=True)
        await add("item.completed", "c", "c", canonical, "unrelated")
        await add("item.updated", "a", "a", canonical, "hidden", hidden=True)
        legacy = await add("item.updated", "a", None, {}, "late", wrapped=True)
        final = await add("item.completed", "a", "import", {}, "replacement")
        latest = await add("item.completed", "d", "d", envelope("d"), "unrelated")

        async def page(after, snapshot):
            return await service.get_history_reasoning_events(sid, first, after, snapshot, 10)

        assert [r[0] for r in await page(0, legacy)] == [first, second, legacy]
        tail = await page(second, latest)
        assert [r[0] for r in tail] == [legacy, final]
        assert tail[-1][3]["parts"][0]["text"] == "replacement"
        assert await page(final, latest) == []
    finally:
        await service.delete_session(sid)
        await service.aclose()
