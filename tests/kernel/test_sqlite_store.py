# -*- coding: utf-8 -*-
"""SQLiteAgentKernelStore conformance（Kernel Task 3 Step 5/6）。"""

from __future__ import annotations

import pytest

from ksadk.events.session_event import SessionServiceEventStore
from ksadk.kernel.sqlite_store import SCHEMA_VERSION, SQLiteAgentKernelStore
from ksadk.kernel.store import AgentKernelStore
from ksadk.sessions.local_service import LocalSessionService
from tests.kernel.store_conformance import (
    CONFORMANCE_CHECKS,
    assert_concurrent_accepts_have_no_loss_or_duplicate,
    seed_session,
)


@pytest.fixture
async def store(tmp_path):
    service = LocalSessionService(db_path=tmp_path / "sessions.sqlite")
    await seed_session(service)()
    kernel_store = SQLiteAgentKernelStore(
        tmp_path / "kernel.sqlite", SessionServiceEventStore(service)
    )
    await kernel_store.ensure_schema()
    yield kernel_store
    await kernel_store.close()


@pytest.mark.parametrize("check", CONFORMANCE_CHECKS)
async def test_sqlite_store_conformance(store, check):
    await check(store)


async def test_sqlite_store_concurrency(store):
    await assert_concurrent_accepts_have_no_loss_or_duplicate(store)


async def test_cancel_during_begin_does_not_poison_shutdown_or_reacquisition(store, monkeypatch):
    """SQLite may execute BEGIN before a cancelled caller gets its result."""
    import asyncio

    from tests.kernel.store_conformance import lease_request

    connection = await store._connect()
    execute = connection.execute
    began = asyncio.Event()
    hold = asyncio.Event()

    async def delayed_begin(sql, *args, **kwargs):
        cursor = await execute(sql, *args, **kwargs)
        if sql == "BEGIN IMMEDIATE":
            began.set()
            await hold.wait()
        return cursor

    monkeypatch.setattr(connection, "execute", delayed_begin)
    task = asyncio.create_task(store.acquire_activation(lease_request("interrupted-owner")))
    await asyncio.wait_for(began.wait(), 2)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    monkeypatch.setattr(connection, "execute", execute)
    assert not connection.in_transaction
    lease = await store.acquire_activation(lease_request("next-owner"))
    await store.release_activation(lease.activation_id, expected_fence=lease.fencing_token)
    replacement = await store.acquire_activation(lease_request("replacement-owner"))
    assert replacement.fencing_token == lease.fencing_token + 1


async def test_sqlite_store_satisfies_port_protocol(store):
    assert isinstance(store, AgentKernelStore)


async def test_sqlite_schema_migration_is_idempotent(tmp_path):
    service = LocalSessionService(db_path=tmp_path / "sessions.sqlite")
    await seed_session(service)()
    db_path = tmp_path / "kernel.sqlite"
    first = SQLiteAgentKernelStore(db_path, SessionServiceEventStore(service))
    await first.ensure_schema()
    await first.ensure_schema()
    await first.close()
    second = SQLiteAgentKernelStore(db_path, SessionServiceEventStore(service))
    await second.ensure_schema()

    import sqlite3

    with sqlite3.connect(db_path) as connection:
        version = connection.execute("PRAGMA user_version").fetchone()[0]
        journal = connection.execute("PRAGMA journal_mode").fetchone()[0]
        tables = {
            row[0]
            for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            )
        }
    assert version == SCHEMA_VERSION
    assert journal == "wal"
    assert {"kernel_inbox", "kernel_runs", "kernel_activations"} <= tables
    await second.close()


async def test_sqlite_store_control_events_share_session_log(store):
    from tests.kernel.store_conformance import SESSION, command, lease_request

    await store.accept_command(command("k1", "hello"), queue_limit=4)
    lease = await store.acquire_activation(lease_request("act-log"))
    message = await store.claim_next("agent-1", SESSION, lease.fencing_token)
    assert message is not None
    events = await store._events.read(SESSION, 0, 20)
    types = [event.event_type for event in events]
    assert "control.command_accepted" in types
    assert "control.message_claimed" in types
    assert all(event.family == "control" and event.family_version == 1 for event in events)


async def test_sqlite_store_supports_worker_selection_and_rejection_ports(store):
    """The local durable store must implement every port used by Kernel/Worker."""

    from tests.kernel.store_conformance import SESSION, command, lease_request

    accepted = await store.accept_command(command("worker-port", "hello"), queue_limit=4)
    loaded = await store.load_by_idempotency(SESSION, "worker-port")
    assert loaded is not None and loaded.message_id == str(accepted.message_id)

    lease = await store.acquire_activation(lease_request("act-worker-port"))
    pending = await store.list_pending(
        "agent-1", SESSION, fencing_token=lease.fencing_token
    )
    assert [item.message_id for item in pending] == [str(accepted.message_id)]
    claimed = await store.claim_message(str(accepted.message_id), lease.fencing_token)
    assert claimed.status.value == "claimed"
    await store.discard_claim(
        str(accepted.message_id), expected_fence=lease.fencing_token
    )
    discarded = await store.load_message(str(accepted.message_id))
    assert discarded is not None and discarded.status.value == "discarded"

    rejected_command = command("rejected-port", "blocked")
    receipt = await store.reject_command(
        rejected_command,
        status="unsupported",
        code="test_unsupported",
        message="not supported",
    )
    assert receipt.status == "unsupported"
    assert await store.load_by_idempotency(SESSION, "rejected-port") is None


class _FlakyEventStore:
    """第一步成功、之后 append 全部抛错的 SessionEventStore 包装。"""

    def __init__(self, inner, fail_on: int = 0):
        self._inner = inner
        self._fail_on = fail_on
        self.calls = 0

    async def append(self, envelope, *, guard=None):
        if self.calls >= self._fail_on:
            raise RuntimeError("session event store crashed mid-flight")
        self.calls += 1
        return await self._inner.append(envelope, guard=guard)

    async def read(self, session_id, after_seq, limit):
        return await self._inner.read(session_id, after_seq, limit)


async def test_accept_command_rolls_back_inbox_when_event_append_fails(tmp_path):
    """事件写入失败时 Inbox 必须回滚：不允许 persisted-but-untracked 半状态。"""

    from tests.kernel.store_conformance import command

    service = LocalSessionService(db_path=tmp_path / "sessions.sqlite")
    await seed_session(service)()
    flaky = _FlakyEventStore(SessionServiceEventStore(service), fail_on=0)
    store = SQLiteAgentKernelStore(tmp_path / "kernel.sqlite", flaky)
    await store.ensure_schema()

    with pytest.raises(RuntimeError):
        await store.accept_command(command("rb-1", "hello"), queue_limit=4)

    import sqlite3

    with sqlite3.connect(tmp_path / "kernel.sqlite") as connection:
        rows = connection.execute("SELECT COUNT(*) FROM kernel_inbox").fetchone()[0]
        seq = connection.execute(
            "SELECT COUNT(*) FROM kernel_accepted_seq"
        ).fetchone()[0]
    assert rows == 0
    assert seq == 0

    # 重试（事件存储恢复后）能正常接受，无残留半状态。
    good = SQLiteAgentKernelStore(tmp_path / "kernel.sqlite", SessionServiceEventStore(service))
    await good.ensure_schema()
    receipt = await good.accept_command(command("rb-1", "hello"), queue_limit=4)
    assert receipt.status == "accepted"
    assert receipt.accepted_seq == 1
    await good.close()
    await store.close()


@pytest.mark.parametrize(("agui", "hosted"), [(False, False), (True, True), (False, True)])
async def test_public_run_alias_uses_persisted_admission(store, agui, hosted):
    import hashlib
    from ksadk.kernel.contracts import ControlSource
    from ksadk.kernel.execution_grants import execution_grant_run_id
    from ksadk.kernel.run_references import resolve_public_run_id
    from tests.kernel.store_conformance import command

    wire = "persisted-wire-run"
    key = "agui.enqueue:" + hashlib.sha256(wire.encode()).hexdigest() if hosted else wire
    start = command(key, "hello").model_copy(
        update={"source": ControlSource(kind="agui" if agui else "responses", ref=wire)}
    )
    assert (await store.accept_command(start, queue_limit=5)).status == "accepted"
    scope = dict(agent_instance_id=start.agent_instance_id, session_id=start.session_id, public_ref=wire)
    assert await resolve_public_run_id(store, tenant_id=start.tenant_id, **scope) == execution_grant_run_id(start)
    assert await resolve_public_run_id(store, tenant_id="foreign-tenant", **scope) is None
