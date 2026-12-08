"""Deferred tool attachment identity survives each supported storage envelope."""

import json
import os

import httpx
import pytest

from ksadk.server.composition import configure_runtime_app
from ksadk.server.factory import RuntimeAppConfig, create_runtime_app
from ksadk.sessions._postgres_tables import KSADK_PG_EVENTS_TABLE
from ksadk.sessions.base import SessionEvent, SessionEventQuery
from ksadk.sessions.in_memory import InMemorySessionService
from ksadk.sessions.local_service import LocalSessionService
from ksadk.sessions.postgres_service import PostgresSessionService
from tests.postgres_isolation import isolated_postgres_dsn


def tool_cases():
    pad = "旧🌏" * 90_000
    name = {"Name": "lookup"}
    result = {"CallId": "receipt", "Kind": "result", "Status": "error", **name}
    source = {"tool_receipt": {"tool_call_id": "receipt"}, "tool_name": "lookup",
              "tool_output": {"ok": False, "text": pad}}
    frame = {"item_kind": "tool_result", "scope_id": "child", "parent_scope_id": "parent",
             "source": {"metadata": {"tool_name": "lookup"}},
             "snapshot": {"parts": [{"content_type": "text", "text": "other"},
                                    {"content_type": "tool_result", "call_id": "canonical",
                                     "result": {"ok": False, "body": pad}}]}}
    return [
        ("tool_call", {}, {"tool_args": {"input": pad}, "tool_call_id": "flat", "tool_name": "lookup"},
         {"CallId": "flat", "Kind": "call", "Status": "running", **name}),
        ("tool_result", {}, source, result),
        ("tool.call.end", {"payload": {"name": "lookup", "call_id": "v1", "result": pad,
                                      "error": {"reason": "failed"}}}, {"runtime_scope_id": "scope"},
         {"CallId": "v1", "Kind": "result", "Status": "error", "ScopeId": "scope", **name}),
        ("item.completed", {"runtime_event": frame}, {},
         {"CallId": "canonical", "Kind": "result", "Status": "error", "ScopeId": "child",
          "ParentScopeId": "parent", **name}),
        ("item.started", {"runtime_event": {"item_kind": "tool_call", "initial": {"parts": []},
         "source": {"framework": "langgraph", "native_item_id": "native-run",
                    "metadata": {"tool_name": "lookup", "large": pad}}}}, {},
         {"CallId": "native-run", "Kind": "call", "Status": "running", **name}),
        ("item.updated", {"runtime_event": {"item_kind": "tool_call", "scope_id": "scope",
         "update": {"content_type": "tool_call", "name": "lookup", "call_id": "up", "arguments": pad}}}, {},
         {"CallId": "up", "Kind": "call", "Status": "running", "ScopeId": "scope", **name}),
        ("tool_result", {"session_event": {"family": "workflow", "payload": {"legacy_history_event": {
            "EventType": "tool_result", "Content": {}, "Metadata": source}}}}, {}, result),
        ("tool_result", {}, {"tool_call_id": "x" * 257, "tool_name": "lookup", "tool_output": pad}, None),
        ("item.completed", {"runtime_event": {**frame,
         "source": {"metadata": {"conversation_visibility": "internal"}}}}, {}, None),
    ]


async def verify(service, *, postgres=False):
    session = "test"
    await service.create_session("agent", "user", session)
    expected = []
    for typ, content, metadata, ref in tool_cases():
        await service.append_event(session, SessionEvent(
            id=str(len(expected)), event_type=typ, content=content, metadata=metadata,
        ))
        expected.append(ref)
        if postgres:
            # Old writers keep the derived columns NULL. Use the original
            # JSONB-backed envelope for the same result on this read path.
            async with service._connection(write=True) as c:
                await c.execute(f"""
                    INSERT INTO {KSADK_PG_EVENTS_TABLE}
                      (namespace,session_id,seq_id,id,author,event_type,timestamp,content_json,metadata_json)
                    VALUES ($1,$2,$3,$4,'agent',$5,0,$6::jsonb,$7::jsonb)
                """, service.namespace, session, len(expected) + 1, str(len(expected)), typ,
                                json.dumps(content, ensure_ascii=False), json.dumps(metadata, ensure_ascii=False))
            expected.append(ref)

    manifest = await service.get_history_item_manifest_window(
        SessionEventQuery(session_ids=[session], limit=50), byte_limit=512 * 1024,
    )
    assert all(deferred and e.content == {} and e.metadata == {} for e, deferred in manifest)
    if postgres:
        async with service._connection() as c:
            facts = await c.fetch(f"""
                SELECT char_length(history_tool_facts::text) AS length FROM {KSADK_PG_EVENTS_TABLE}
                WHERE namespace=$1 AND session_id=$2 ORDER BY seq_id
            """, service.namespace, session)
        assert all(row["length"] is None if i % 2 else 0 < row["length"] < 512
                   for i, row in enumerate(facts))

    app = create_runtime_app(RuntimeAppConfig(route_groups={"sessions"},
        session_service_provider=lambda: service), configure_runtime_app)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as c:
        response = await c.post("/agentengine/api/v1/ListSessionMessages", json={
            "SessionId": session, "AgentId": "agent", "HistoryView": "items-v1", "Limit": 50,
        })
    assert response.is_success, response.text[:300]
    assert len(response.content) < 16 * 1024
    items = response.json()["Data"]["Items"]
    assert [item.get("ToolRef") for item in items] == expected
    assert all(item["ContentRef"] == {"SeqId": item["SeqId"]} for item in items)


@pytest.mark.asyncio
@pytest.mark.parametrize("backend", ["memory", "sqlite"])
async def test_deferred_tool_headers_local(tmp_path, backend):
    service = (LocalSessionService(db_path=tmp_path / "events.sqlite")
               if backend == "sqlite" else InMemorySessionService())
    await verify(service)


@pytest.mark.asyncio
@pytest.mark.skipif(not os.getenv("KSADK_TEST_POSTGRES_DSN"), reason="Postgres DSN required")
async def test_deferred_tool_headers_postgres():
    async with isolated_postgres_dsn(os.environ["KSADK_TEST_POSTGRES_DSN"]) as dsn:
        service = PostgresSessionService(dsn=dsn)
        try:
            await verify(service, postgres=True)
        finally:
            await service.aclose()
