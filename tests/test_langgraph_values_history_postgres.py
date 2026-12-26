"""Opaque graph state remains durable without inflating readable history/SSE batches."""
import asyncio
from types import SimpleNamespace
from uuid import uuid4

import httpx
import pytest

from ksadk.conversations.message_projection import project_session_messages
from ksadk.events.canonical import ItemCompleted, ItemUpdated, SourceRef
from ksadk.events.canonical_store import runtime_event_envelope
from ksadk.events.content import ContentSnapshot, DataContent, TextContent
from ksadk.kernel.postgres_store import PostgresKernelEventLog, PostgresFencedSessionEventStore
from ksadk.sessions.base import SessionEvent, SessionEventQuery
from ksadk.sessions.history_budget import (
    CURRENT_HISTORY_READ_BUDGET,
    CURRENT_MESSAGE_PROJECTION,
    HistoryReadBudget,
)
from tests.test_history_cache_postgres import dsn, pg  # noqa: F401


def state_fact(size, *, protocol=None):
    return ItemCompleted(
        schema_version=2, event_id=str(uuid4()), seq=0, timestamp=1_800_000_000,
        run_id='one-run', scope_id='scope', item_id=str(uuid4()), item_kind='data',
        source=SourceRef(framework='langgraph', protocol=protocol,
                         metadata={'channel': 'values', 'stream_version': 'v3'}),
        snapshot=ContentSnapshot(parts=(DataContent(part_id='state', data={'messages': ['x'*size]}),)),
    )


@pytest.mark.asyncio
async def test_values_are_not_fetched_for_messages_but_raw_history_is_complete(pg, monkeypatch):
    from ksadk.server.composition import configure_runtime_app
    from ksadk.server.factory import RuntimeAppConfig, create_runtime_app
    from ksadk.server.routes import sessions as routes
    from ksadk.kernel import bootstrap

    await pg.append_event('session', SessionEvent(
        id='first', session_id='session', author='user', event_type='user_message',
        content={'text': 'first-turn-memory'}, invocation_id='one-run'))
    log = PostgresKernelEventLog(pg._pool, namespace=pg.namespace)
    for _ in range(35):
        await log.append(runtime_event_envelope('session', state_fact(250_000)))
    await pg.append_event('session', SessionEvent(
        id='last', session_id='session', author='agent', event_type='assistant_message',
        content={'text': 'complete answer'}, invocation_id='one-run'))
    watermark = await pg.get_max_seq_id('session')
    raw = await pg.get_events('session', limit=1000)
    expected = project_session_messages([routes._event_to_action_payload(e) for e in raw])
    token = CURRENT_MESSAGE_PROJECTION.set(True)
    try:
        assert len(await pg.get_events('session', limit=256)) == 2
        assert len(await pg.query_events(SessionEventQuery(session_ids=['session'], limit=256))) == 2
        assert len(await pg.get_events_by_invocation_id('session', 'one-run')) == 2
        assert len(await pg.get_message_event_window('session', limit=256)) == 2
        assert await pg.count_events('session') == 2
    finally:
        CURRENT_MESSAGE_PROJECTION.reset(token)
    monkeypatch.setattr(routes, 'get_runtime_execution', lambda: (None, None))
    monkeypatch.setattr(bootstrap, 'get_agent_kernel_runtime', lambda: None)
    app = create_runtime_app(RuntimeAppConfig(
        route_groups={'sessions'}, session_service_provider=lambda: pg,
    ), configure_runtime_app)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url='http://fixture') as client:
        response = await client.post('/agentengine/api/v1/ListSessionMessages', json={
            'AgentId':'agent', 'UserId':'user', 'SessionId':'session', 'Limit':50})
        assert response.status_code == 200, response.text
        data = response.json()['Data']
        assert data['Messages'] == expected
        assert data['SnapshotSeqId'] == watermark
        assert not data['HasMore']
        events = await client.post('/agentengine/api/v1/ListSessionEvents', json={
            'AgentId':'agent', 'UserId':'user', 'SessionId':'session', 'Limit':2})
        assert events.status_code == 200
        page = events.json()['Data']
        # A raw values snapshot can exhaust the byte budget before the count
        # limit. It must remain present and explicitly report that pagination.
        assert 1 <= len(page['Events']) <= 2
        if len(page['Events']) < 2:
            assert page['HasMore'] and page['PageLimitedByBytes']
    assert not CURRENT_MESSAGE_PROJECTION.get()
    assert len(await pg.get_events('session', limit=1000)) == 37
    assert await pg.count_events('session') == 37


@pytest.mark.asyncio
async def test_protocol_data_is_retained_by_message_projection(pg):
    log = PostgresKernelEventLog(pg._pool, namespace=pg.namespace)
    opaque = await log.append(runtime_event_envelope('session', state_fact(500)))
    a2ui = await log.append(runtime_event_envelope('session', state_fact(500, protocol='a2ui')))
    token = CURRENT_MESSAGE_PROJECTION.set(True)
    try:
        rows = await pg.get_events('session', limit=256)
        assert [r.seq_id for r in rows] == [a2ui.seq]
        assert not await pg.has_events('session', before_seq_id=a2ui.seq)
    finally:
        CURRENT_MESSAGE_PROJECTION.reset(token)
    assert await pg.has_events('session', before_seq_id=a2ui.seq)
    assert opaque.seq < a2ui.seq


async def test_raw_history_restores_the_envelope_payload_with_its_original_seq(pg):
    log = PostgresKernelEventLog(pg._pool, namespace=pg.namespace)
    await log.append(runtime_event_envelope("session", state_fact(4_000)))
    await pg.append_event("session", SessionEvent(
        id="legacy", session_id="session", author="user", event_type="user_message",
        content={"session_event": {"payload": "legacy"}, "runtime_event": 0, "text": "keep me"},
    ))
    query = SessionEventQuery(session_ids=["session"], limit=5, order_by_seq=True, from_start=True)
    raw = await pg.query_events(query)
    assert raw[0].content["session_event"]["payload"]["seq"] != raw[0].seq_id
    assert raw[0].content["runtime_event"]["seq"] == raw[0].seq_id

    budget = CURRENT_HISTORY_READ_BUDGET.set(HistoryReadBudget())
    try:
        assert await pg.get_raw_event_page(query, byte_limit=64 * 1024) == raw
    finally:
        CURRENT_HISTORY_READ_BUDGET.reset(budget)


@pytest.mark.asyncio
async def test_compact_text_updates_preserve_transcript_and_raw_events(pg):
    from ksadk.server.routes.projection import _event_to_action_payload

    log = PostgresKernelEventLog(pg._pool, namespace=pg.namespace)
    for item, kind, op, text, visibility in (
        ("thought", "reasoning", "append", "先检查", {}),
        ("answer", "message", "append", "正在查找", {}),
        ("private", "message", "append", "内部推理", {"visibility": "internal"}),
        ("answer", "message", "replace", "查询完成 ✅", {}),
    ):
        update = ItemUpdated(
            schema_version=2, event_id=str(uuid4()), seq=0, timestamp=1_800_000_000,
            run_id="one-run", scope_id="scope", item_id=item, item_kind=kind,
            source=SourceRef(framework="langgraph", metadata={"unused": "x" * 1000, **visibility}),
            op=op, update=TextContent(part_id="text", text=text),
        )
        await log.append(runtime_event_envelope("session", update))

    def transcript(events):
        return project_session_messages(
            [_event_to_action_payload(e) for e in events], include_reasoning=True,
            include_tool_events=True,
        )

    raw = await pg.get_events("session", limit=20)
    expected = transcript(raw)
    assert expected[0]["Content"]["text"] == "查询完成 ✅"
    with_reasoning = expected[0]["Reasoning"]
    assert [entry["text"] for entry in with_reasoning] == ["先检查"]
    projection = CURRENT_MESSAGE_PROJECTION.set(True)
    budget = CURRENT_HISTORY_READ_BUDGET.set(HistoryReadBudget())
    try:
        for compact in (
            await pg.get_events("session", limit=20),
            await pg.get_message_event_window("session", limit=20),
        ):
            assert [e.seq_id for e in compact] == [e.seq_id for e in raw]
            assert all("session_event" not in e.content for e in compact)
            assert transcript(compact) == expected
    finally:
        CURRENT_HISTORY_READ_BUDGET.reset(budget)
        CURRENT_MESSAGE_PROJECTION.reset(projection)
    assert await pg.get_events("session", limit=20) == raw


@pytest.mark.asyncio
async def test_kernel_subscription_drains_short_byte_pages_without_losing_facts(pg):
    log = PostgresKernelEventLog(pg._pool, namespace=pg.namespace)
    stored = []
    for n in range(12):
        stored.append(await log.append(runtime_event_envelope(
            'session', state_fact(600_000 if n == 3 else 100_000))))
    # Generic count-limited replay keeps its original semantics.
    assert len(await log.read('session', 0, 1000)) == 12
    first = await log.read_subscription_page('session', 0, byte_limit=250_000)
    assert 0 < len(first) < 12
    assert not await log.read_subscription_page('foreign-session', 0)
    source = PostgresFencedSessionEventStore(SimpleNamespace(_events=log))
    stream = source.subscribe('session', 0)
    try:
        received = [await asyncio.wait_for(anext(stream), 2) for _ in stored]
    finally:
        await stream.aclose()
    assert [e.seq for e in received] == [e.seq for e in stored]
    assert [e.event_id for e in received] == [e.event_id for e in stored]
    assert all(e.payload == original.payload for e, original in zip(received, stored))


@pytest.mark.asyncio
async def test_large_runtime_run_replay_uses_cursor_and_preserves_filters(pg, monkeypatch):
    from contextlib import asynccontextmanager

    log = PostgresKernelEventLog(pg._pool, namespace=pg.namespace)
    for _ in range(70):
        await log.append(runtime_event_envelope('session', state_fact(5_000)))
    original = log._connection

    class CursorOnly:
        def __init__(self, connection):
            self.connection = connection

        def __getattr__(self, name):
            return getattr(self.connection, name)

        async def fetch(self, *args, **kwargs):
            raise AssertionError('large run replay must not use one ordinary fetch')

    @asynccontextmanager
    async def cursor_only(**kwargs):
        async with original(**kwargs) as connection:
            yield CursorOnly(connection)

    monkeypatch.setattr(log, '_connection', cursor_only)
    events = await log.read_runtime('session', run_id='one-run', after_seq=17,
                                    before_seq=58, limit=256)
    assert [e.seq for e in events] == list(range(18, 58))
    assert all(e.run_id == 'one-run' for e in events)
    assert not await log.read_runtime('foreign-session', run_id='one-run', limit=256)


@pytest.mark.asyncio
async def test_kernel_subscription_progresses_past_a_full_page_of_legacy_rows(pg):
    log = PostgresKernelEventLog(pg._pool, namespace=pg.namespace)
    for n in range(80):
        await pg.append_event('session', SessionEvent(
            id=f'legacy-{n}', session_id='session', author='user',
            event_type='user_message', content={'parts': [{'text': 'legacy'}]}, timestamp=1_800_000_000,
        ))
    fact = await log.append(runtime_event_envelope('session', state_fact(100)))

    rows = await log.read_subscription_page('session', 0)

    assert [(event.seq, event.event_id) for event in rows] == [(fact.seq, fact.event_id)]
    assert fact.seq == 81


@pytest.mark.asyncio
async def test_oversize_subscription_reassembles_bytes_outside_the_page_connection(pg, monkeypatch):
    from contextlib import asynccontextmanager

    log = PostgresKernelEventLog(pg._pool, namespace=pg.namespace)
    fact = state_fact(0)
    text = '华东📦' * 320_000
    fact = fact.model_copy(update={'snapshot': ContentSnapshot(parts=(
        DataContent(part_id='state', data={'messages': [text]}),
    ))})
    stored = await log.append(runtime_event_envelope('session', fact))
    following = await log.append(runtime_event_envelope('session', state_fact(30)))
    original = log._connection
    sizes = []
    borrowed = False
    reject = False

    class Measured:
        def __init__(self, connection):
            self.connection = connection

        async def fetch(self, *args):
            rows = await self.connection.fetch(*args)
            for row in rows:
                assert len((row['content_json'] or '').encode()) <= 512 * 1024
            return rows

        async def fetchval(self, *args):
            part = await self.connection.fetchval(*args)
            assert isinstance(part, bytes) and 0 < len(part) <= 512 * 1024
            sizes.append(len(part))
            return None if reject else part

    @asynccontextmanager
    async def tracked():
        nonlocal borrowed
        assert not borrowed
        async with original() as conn:
            borrowed = True
            try:
                yield Measured(conn)
            finally:
                borrowed = False

    monkeypatch.setattr(log, '_connection', tracked)
    page = await log.read_subscription_page('session', 0)
    assert len(sizes) > 1 and not borrowed
    assert page == [stored]
    assert await log.read_subscription_page('session', stored.seq) == [following]
    reject = True
    with pytest.raises(RuntimeError, match='subscription event changed'):
        await log.read_subscription_page('session', 0)
    assert not borrowed
    reject = False
    assert await log.read_subscription_page('session', 0) == [stored]


@pytest.mark.asyncio
async def test_kernel_interruption_replay_only_compacts_private_closed_graph_data(pg):
    from ksadk.events.canonical_store import RuntimeEventStore

    log = PostgresKernelEventLog(pg._pool, namespace=pg.namespace)
    source = PostgresFencedSessionEventStore(SimpleNamespace(_events=log))
    for metadata, protocol in (
        ({'visibility': 'internal', 'channel': 'values'}, None),
        ({'conversation_visibility': 'hidden', 'channel': 'updates'}, None),
        ({'visibility': 'internal', 'channel': 'values'}, 'a2ui'),
        ({'visibility': 'internal', 'channel': 'values', 'protocol': 'custom'}, None),
        ({'visibility': 'internal', 'conversation_visibility': 'public', 'channel': 'updates'}, None),
        ({'visibility': 'internal', 'channel': 'custom'}, None),
        ({'channel': 'values'}, None),
    ):
        fact = state_fact(120_000).model_copy(update={
            'source': SourceRef(framework='langgraph', protocol=protocol, metadata=metadata),
        })
        await log.append(runtime_event_envelope('session', fact))

    raw = RuntimeEventStore(source, session_id='session')
    before = await raw.list('session', run_id='one-run')
    recovery = RuntimeEventStore(source, session_id='session', _for_settlement=True)
    reduced = await recovery.list('session', run_id='one-run')
    assert len(before) == len(reduced) == 7
    assert before[2:] == reduced[2:]
    for event, compact in zip(before[:2], reduced[:2]):
        assert event.snapshot.parts[0].data
        assert compact.snapshot.parts[0].data is None
        assert compact.snapshot.parts[0].part_id == event.snapshot.parts[0].part_id
        assert compact.model_copy(update={'snapshot': event.snapshot}) == event
    assert await raw.list('session', run_id='one-run') == before
