# -*- coding: utf-8 -*-
"""PostgreSQL ``AgentKernelStore``（Kernel Task 4）。

预发多写者 durable Inbox / Run / ActivationLease 存储：
- schema 见 ``ksadk/kernel/sql/001_agent_kernel.sql``（BIGINT fencing_token、
  TIMESTAMPTZ lease、JSONB payload、``(tenant_id, session_id, idempotency_key)`` 唯一）；
- claim 用 ``FOR UPDATE SKIP LOCKED`` 且仍按 ``accepted_seq`` 排序；
- activation takeover 用单条 ``INSERT .. ON CONFLICT .. DO UPDATE .. WHERE
  lease_expires_at <= now()``（或 released / 同 activation）原子 ``fencing_token + 1``；
- 每个 writer 事务的第一步是对 activation 行做 ``FOR SHARE`` compare-fence
  (:meth:`_assert_fence`)，token/expiry 不匹配抛 :class:`StaleFenceError`
  并回滚整个事务；
- 与 SQLite 版不同（Task 3 把 ControlEvent 放事务外），这里的 lease CAS、
  Inbox claim/complete、Run transition 与 SessionEvent append 都发生在
  **同一个** PostgreSQL 事务里，commit 前被 kill 不会留下半状态。
"""

from __future__ import annotations

import asyncio
import json
import logging
import math
from contextlib import asynccontextmanager, nullcontext
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from ksadk.kernel._postgres_event_log import PostgresEventLogMixin
from ksadk.kernel.contracts import (
    ActivationLease,
    ActivationWriteGuard,
    AdmissionWriteGuard,
    AgentControlCommand,
    AgentControlReceipt,
    ControlError,
    SessionEventEnvelope,
)
from ksadk.kernel.errors import InvalidCommandError, StaleFenceError
from ksadk.kernel.execution_grants import execution_grant_id
from ksadk.kernel.execution_grants_postgres import PostgresExecutionGrantMixin
from ksadk.kernel.state import (
    InboxState,
    RunState,
    assert_inbox_transition,
    assert_run_transition,
    is_active_run,
)
from ksadk.kernel.store import (
    ActivationLeaseRequest,
    ActiveRunStatus,
    InboxMessage,
    RunRecord,
    command_accepted_event,
    command_digest,
    control_event,
    new_message_id,
    now_iso,
)
from ksadk.sessions._postgres_tables import (
    _PG_SCHEMA_ADVISORY_LOCK_KEY,
    KSADK_PG_EVENTS_TABLE,
    KSADK_PG_SESSIONS_TABLE,
)
from ksadk.sessions.db_budget import budgeted_pool_connection, session_db_budget
from ksadk.sessions.history_budget import CURRENT_HISTORY_READ_BUDGET

SCHEMA_PATH = Path(__file__).parent / "sql" / "001_agent_kernel.sql"
# Stable database-wide migration domain (ASCII KSADKERN). Independent Runtime
# processes must acquire it before any Kernel DDL.
_SCHEMA_MIGRATION_LOCK = 0x4B5341444B45524E

NONCE_RETENTION_SECONDS = 24 * 3600.0

ACTIVATION_FOR_SHARE_SQL = (
    "SELECT activation_id, fencing_token, lease_expires_at, released, runtime_type,"
    " bundle_digest, capability_digest, agent_instance_id, session_id"
    " FROM kernel_activations"
    " WHERE agent_instance_id = $1 AND session_id = $2"
    " AND (session_namespace=$3 OR session_namespace IS NULL)"
    " FOR SHARE"
)


def _now() -> datetime:
    return datetime.now(timezone.utc)




# Interruption closes open items by identity. Preserve every event, including
# part IDs, but leave opaque, already-closed private graph state in PostgreSQL.
# Fail open to full replay for unknown shapes, public data and protocol cards.
_SETTLEMENT_CONTENT = """
    CASE WHEN event_type = 'item.completed'
        AND content_json #>> '{runtime_event,item_kind}' = 'data'
        AND content_json #>> '{runtime_event,source,framework}' = 'langgraph'
        AND content_json #>> '{runtime_event,source,metadata,channel}' IN ('values', 'updates')
        AND COALESCE(content_json #>> '{runtime_event,source,metadata,conversation_visibility}',
                     content_json #>> '{runtime_event,source,metadata,visibility}') IN ('internal', 'hidden')
        AND COALESCE(content_json #>> '{runtime_event,source,protocol}', '') = ''
        AND COALESCE(content_json #>> '{runtime_event,source,metadata,protocol}', '') = ''
        AND content_json #>> '{runtime_event,snapshot,parts,0,content_type}' = 'data'
        AND content_json #> '{runtime_event,snapshot,parts,1}' IS NULL
    THEN jsonb_set(content_json, '{runtime_event,snapshot,parts,0,data}', 'null'::jsonb, false)
    ELSE content_json END
"""


class PostgresKernelEventLog(PostgresEventLogMixin):
    """把 ``SessionEventEnvelope`` 写进共享 session log（ksadk_events）。

    ``append_on(connection, ...)`` 允许调用方把 event insert 并入一个已经
    打开的 kernel writer 事务；``append`` 则自开事务。
    """

    def __init__(
        self,
        pool: Any,
        *,
        namespace: str = "default",
        tenant_id: str = "default",
        workspace_id: str = "default",
    ) -> None:
        self._pool = pool
        self._history_insert_fields = None
        self._namespace = namespace.strip() or "default"
        self._tenant_id = tenant_id.strip() or "default"
        self._workspace_id = workspace_id.strip() or "default"

    @asynccontextmanager
    async def _connection(self, *, write: bool = False):
        async with budgeted_pool_connection(
            self._pool, session_db_budget(), write=write,
        ) as connection:
            yield connection

    async def read_runtime(
        self, session_id: str, *, after_seq: int = 0, before_seq: int | None = None,
        run_id: str | None = None, event_types: list[str] | None = None,
        item_kinds: list[str] | None = None, scope_id: str | None = None,
        limit: int = 256, newest_first: bool = False, _for_settlement: bool = False,
    ) -> list[SessionEventEnvelope]:
        if limit < 1:
            raise ValueError("limit must be positive")
        args: list[Any] = [self._namespace, session_id, after_seq]
        where = ["namespace=$1", "session_id=$2", "seq_id > $3",
                 "metadata_json->>'family' = 'runtime'"]
        for clause, value in (("seq_id <", before_seq), ("invocation_id =", run_id),
                              ("event_type = ANY", event_types),
                              ("content_json->'runtime_event'->>'item_kind' = ANY", item_kinds),
                              ("content_json->'runtime_event'->>'scope_id' =", scope_id)):
            if value is not None:
                args.append(value)
                placeholder = f"${len(args)}"
                where.append(f"{clause}({placeholder}::text[])" if clause.endswith("ANY")
                             else f"{clause} {placeholder}")
        args.append(limit)
        order = "DESC" if newest_first else "ASC"
        async with self._connection() as connection:
            content = _SETTLEMENT_CONTENT if _for_settlement else "content_json"
            query = (f"SELECT id, {content} AS content_json, metadata_json, seq_id, timestamp, author,"
                f" event_type, invocation_id FROM {KSADK_PG_EVENTS_TABLE} WHERE "
                + " AND ".join(where) + f" ORDER BY seq_id {order} LIMIT ${len(args)}")
            if limit > 32 and event_types is None:
                # Restoring a run still needs every fact. Stream its opaque
                # state through the existing replay budget instead of one
                # potentially multi-MiB ordinary read command.
                from ksadk.sessions.postgres_service import _TimedConnection

                budget = session_db_budget()
                replay = _TimedConnection(
                    connection, budget.read_sql_seconds, budget.cleanup_seconds,
                    budget.replay_operation_seconds, budget.replay_sql_seconds,
                )
                # Structural replay has many tiny deltas. Avoid one network
                # round trip per token under the same bounded replay deadline.
                rows = await replay.fetch_replay(
                    query, *args, batch_size=64 if _for_settlement else 1
                )
            else:
                rows = await connection.fetch(query, *args)
        return self._decode_rows(session_id, rows)


class PostgresNonceStore:
    """跨 Pod / 重启 durable 的 mutation nonce 单次使用存储。

    单条 ``INSERT .. ON CONFLICT (nonce) DO NOTHING`` 原子占位；冲突时读回
    既有 identity 比较：同 ``(command_id, idempotency_key)`` 是网络重试，
    否则判为重放（返回 False）。注册成功时顺带清理超过 retention 的旧行。
    """

    def __init__(self, pool: Any, *, retention_seconds: float = NONCE_RETENTION_SECONDS) -> None:
        self._pool = pool
        self._retention = float(retention_seconds)

    @asynccontextmanager
    async def _connection(self, *, write: bool = False):
        async with budgeted_pool_connection(
            self._pool, session_db_budget(), write=write,
        ) as connection:
            yield connection

    async def register(
        self, nonce: str, command_id: str, idempotency_key: str
    ) -> bool:
        async with self._connection(write=True) as connection:
            async with connection.transaction():
                inserted = await connection.fetchval(
                    "INSERT INTO kernel_permit_nonces (nonce, command_id,"
                    " idempotency_key) VALUES ($1, $2, $3)"
                    " ON CONFLICT (nonce) DO NOTHING RETURNING nonce",
                    nonce,
                    command_id,
                    idempotency_key,
                )
                if inserted is not None:
                    await connection.execute(
                        "DELETE FROM kernel_permit_nonces"
                        " WHERE created_at < now() - make_interval(secs => $1)",
                        self._retention,
                    )
                    return True
                existing = await connection.fetchrow(
                    "SELECT command_id, idempotency_key FROM kernel_permit_nonces"
                    " WHERE nonce=$1",
                    nonce,
                )
                return existing is not None and (
                    existing["command_id"] == command_id
                    and existing["idempotency_key"] == idempotency_key
                )


from ksadk.kernel.interactions_postgres import PostgresInteractionStoreMixin


class PostgresAgentKernelStore(PostgresInteractionStoreMixin, PostgresExecutionGrantMixin):
    def __init__(
        self,
        pool: Any,
        session_event_log: PostgresKernelEventLog | None,
        *,
        tenant_id: str = "default",
        owns_pool: bool = False,
    ) -> None:
        self._pool = pool
        self._events = session_event_log or PostgresKernelEventLog(pool)
        self.tenant_id = tenant_id
        self._owns_pool = owns_pool

    # ------------------------------------------------------------- lifecycle

    @asynccontextmanager
    async def _connection(self, *, write: bool = False):
        async with budgeted_pool_connection(
            self._pool, session_db_budget(), write=write,
        ) as connection:
            yield connection

    async def ensure_schema(self) -> None:
        from ksadk.kernel.legacy_postgres_repair import repair_legacy_sessions
        from ksadk.sessions._postgres_schema import install_kernel_session_delete_trigger

        async with self._connection(write=True) as connection:
            async with connection.transaction():
                await connection.execute(
                    "SELECT pg_advisory_xact_lock($1::bigint)", _SCHEMA_MIGRATION_LOCK
                )
                # The last function in 002 was committed atomically with both
                # schemas, including in databases upgraded by the previous wheel.
                state = await connection.fetchrow(f"""
                    SELECT to_regprocedure(format('%I.ksadk_after_kernel_session_delete()',
                                                  current_schema())) IS NOT NULL AS migrated,
                           to_regclass(format('%I.kernel_legacy_repair_progress',
                                              current_schema())) IS NOT NULL AS repairs_installed,
                           to_regclass('{KSADK_PG_SESSIONS_TABLE}') IS NOT NULL AND NOT EXISTS (
                               SELECT FROM pg_trigger
                               WHERE tgrelid=to_regclass('{KSADK_PG_SESSIONS_TABLE}')
                                 AND tgname='ksadk_retire_deleted_session'
                           ) AS needs_trigger
                """)
                if not state["migrated"] or state["needs_trigger"]:
                    await connection.execute(
                        "SELECT pg_advisory_xact_lock($1::bigint)", _PG_SCHEMA_ADVISORY_LOCK_KEY
                    )
                    if not state["migrated"]:
                        await connection.execute(SCHEMA_PATH.read_text(encoding="utf-8"))
                        retirement = SCHEMA_PATH.with_name("002_session_retirement.sql")
                        await connection.execute(retirement.read_text(encoding="utf-8"))
                    await install_kernel_session_delete_trigger(connection)

                if not state["repairs_installed"]:
                    for migration in ("003_legacy_repair_queue.sql", "backfill_session_namespaces.sql"):
                        await connection.execute(SCHEMA_PATH.with_name(migration).read_text(encoding="utf-8"))

        # Data repair must never hold either database-wide DDL lock.
        await repair_legacy_sessions(self._connection, self.tenant_id, self._events._namespace)

    async def reset_for_tests(self) -> None:
        async with self._connection(write=True) as connection:
            await connection.execute(
                "DELETE FROM kernel_inbox; DELETE FROM kernel_runs;"
                " DELETE FROM kernel_activations; DELETE FROM kernel_accepted_seq;"
                " DELETE FROM kernel_interactions; DELETE FROM kernel_interaction_submissions;"
                " DELETE FROM kernel_legacy_session_repairs;"
                " DELETE FROM kernel_execution_grant_operations;"
                " DELETE FROM kernel_execution_grants;"
                " DELETE FROM ksadk_events WHERE namespace = 'default';"
            )

    async def close(self) -> None:
        if self._owns_pool and hasattr(self._pool, "close"):
            await self._pool.close()

    # ---------------------------------------------------------------- helpers

    async def _assert_fence(
        self, connection: Any, agent_instance_id: str, session_id: str, expected_fence: int
    ) -> dict[str, Any]:
        """compare-fence：事务内 ``FOR SHARE`` 读 activation 并比较 token/expiry。"""

        # Lease expiry is authored by PostgreSQL. Never compare it with a Pod's
        # wall clock: skew can reject a live owner or authorize an expired one.
        row = await connection.fetchrow(
            ACTIVATION_FOR_SHARE_SQL, agent_instance_id, session_id, self._events._namespace
        )
        if (
            row is None
            or row["released"]
            or row["lease_expires_at"] <= await connection.fetchval("SELECT clock_timestamp()")
            or int(row["fencing_token"]) != int(expected_fence)
        ):
            raise StaleFenceError(
                "activation lease does not match expected fence",
                details={
                    "agent_instance_id": agent_instance_id,
                    "session_id": session_id,
                    "expected_fence": int(expected_fence),
                },
            )
        return dict(row)

    @staticmethod
    def _receipt(
        command: AgentControlCommand,
        status: str,
        *,
        message_id: str | None = None,
        accepted_seq: int | None = None,
        error: ControlError | None = None,
    ) -> AgentControlReceipt:
        return AgentControlReceipt(
            command_id=command.command_id,
            status=status,  # type: ignore[arg-type]
            message_id=message_id,
            accepted_seq=accepted_seq,
            error=error,
        )

    async def _append_admission(
        self, connection: Any, command: AgentControlCommand, envelope: SessionEventEnvelope
    ) -> SessionEventEnvelope:
        # accepted/rejected 事实的 write guard 绑定提交方的 permit 引用
        # （server permit_id 或本地 authority），不落内核自造 ref。
        return await self._events.append_on(
            connection,
            envelope,
            AdmissionWriteGuard(
                authorization_ref=command.authorization_ref,
                command_id=command.command_id,
            ),
        )

    async def _append_activation_fact(
        self,
        connection: Any,
        envelope: SessionEventEnvelope,
        activation: dict[str, Any],
        fence: int,
    ) -> SessionEventEnvelope:
        return await self._events.append_on(
            connection,
            envelope,
            ActivationWriteGuard(
                activation_id=activation["activation_id"], fencing_token=int(fence)
            ),
        )

    # --------------------------------------------------------------- commands

    async def accept_command(
        self, command: AgentControlCommand, *, queue_limit: int
    ) -> AgentControlReceipt:
        if queue_limit < 1:
            raise InvalidCommandError("queue_limit must be positive")
        async with self._connection(write=True) as connection:
            async with connection.transaction():
                if execution_grant_id(command):
                    await self._postgres_lock_command_grant(connection, command)
                # Serialize admission before reading idempotency/queue depth.
                # Locking only during sequence allocation lets concurrent
                # writers both observe a missing key or the same free slot.
                # Keep the existing grant -> cursor -> event lock order.
                await connection.execute(
                    "INSERT INTO kernel_accepted_seq (tenant_id, session_id, last_seq)"
                    " VALUES ($1, $2, 0) ON CONFLICT (tenant_id, session_id) DO NOTHING",
                    self.tenant_id,
                    command.session_id,
                )
                await connection.fetchval(
                    "SELECT last_seq FROM kernel_accepted_seq"
                    " WHERE tenant_id=$1 AND session_id=$2 FOR UPDATE",
                    self.tenant_id,
                    command.session_id,
                )
                existing = await connection.fetchrow(
                    "SELECT message_id, accepted_seq, request_digest, payload FROM kernel_inbox"
                    " WHERE tenant_id=$1 AND session_id=$2 AND idempotency_key=$3",
                    self.tenant_id,
                    command.session_id,
                    command.idempotency_key,
                )
                if existing is not None:
                    if existing["request_digest"] != command_digest(command):
                        await self._append_admission(
                            connection,
                            command,
                            control_event(
                                session_id=command.session_id,
                                event_type="control.command_rejected",
                                payload={
                                    "command_id": str(command.command_id),
                                    "status": "rejected",
                                    "reason": "idempotency_conflict",
                                },
                                causation_id=str(command.command_id),
                            ),
                        )
                        return self._receipt(
                            command,
                            "rejected",
                            error=ControlError(
                                code="idempotency_conflict",
                                message=(
                                    "idempotency key reused with a different request digest"
                                ),
                                retryable=False,
                            ),
                        )
                    return self._receipt(
                        AgentControlCommand.model_validate_json(existing["payload"]),
                        "duplicate",
                        message_id=str(existing["message_id"]),
                        accepted_seq=int(existing["accepted_seq"]),
                    )

                grant_error = await self._postgres_admission_grant_error(connection, command)
                if grant_error:
                    await self._append_admission(connection, command, control_event(
                        session_id=command.session_id, event_type="control.command_rejected",
                        payload={
                            "command_id": str(command.command_id), "status": "rejected",
                            "reason": grant_error,
                        },
                    ))
                    return self._receipt(command, "rejected", error=ControlError(
                        code=grant_error, message=grant_error, retryable=False,
                    ))

                depth = await connection.fetchval(
                    "SELECT COUNT(*) FROM kernel_inbox WHERE tenant_id=$1"
                    " AND agent_instance_id=$2 AND session_id=$3 AND status='accepted'",
                    self.tenant_id,
                    command.agent_instance_id,
                    command.session_id,
                )
                if int(depth) >= queue_limit:
                    await self._append_admission(
                        connection,
                        command,
                        control_event(
                            session_id=command.session_id,
                            event_type="control.command_rejected",
                            payload={
                                "command_id": str(command.command_id),
                                "status": "queue_full",
                                "queue_limit": queue_limit,
                            },
                            causation_id=str(command.command_id),
                        ),
                    )
                    return self._receipt(
                        command,
                        "queue_full",
                        error=ControlError(
                            code="queue_full",
                            message=f"inbox reached queue_limit={queue_limit}",
                            retryable=True,
                        ),
                    )

                accepted_seq = await connection.fetchval(
                    "UPDATE kernel_accepted_seq SET last_seq = last_seq + 1"
                    " WHERE tenant_id=$1 AND session_id=$2 RETURNING last_seq",
                    self.tenant_id,
                    command.session_id,
                )
                if accepted_seq is None:
                    await connection.execute(
                        "INSERT INTO kernel_accepted_seq (tenant_id, session_id, last_seq)"
                        " VALUES ($1, $2, 1) ON CONFLICT (tenant_id, session_id)"
                        " DO UPDATE SET last_seq = kernel_accepted_seq.last_seq + 1"
                        " RETURNING last_seq",
                        self.tenant_id,
                        command.session_id,
                    )
                    accepted_seq = await connection.fetchval(
                        "SELECT last_seq FROM kernel_accepted_seq"
                        " WHERE tenant_id=$1 AND session_id=$2",
                        self.tenant_id,
                        command.session_id,
                    )
                accepted_seq = int(accepted_seq or 1)
                message_id = new_message_id()
                await connection.execute(
                    "INSERT INTO kernel_inbox (message_id, tenant_id, agent_instance_id,"
                    " session_id, idempotency_key, request_digest, accepted_seq, status,"
                    " claimed_fence, payload, session_namespace) VALUES ($1::uuid, $2, $3, $4, $5, $6, $7,"
                    " 'accepted', NULL, $8::jsonb, $9)",
                    message_id,
                    self.tenant_id,
                    command.agent_instance_id,
                    command.session_id,
                    command.idempotency_key,
                    command_digest(command),
                    accepted_seq,
                    command.model_dump_json(),
                    self._events._namespace,
                )
                # ControlEvent 与 inbox insert 同一事务（SQLite 版在事务外，此处按计划收进）。
                admitted = await self._append_admission(
                    connection,
                    command,
                    command_accepted_event(command, message_id, accepted_seq),
                )
                accepted_seq = admitted.seq
                await connection.execute(
                    "UPDATE kernel_inbox SET accepted_seq=$1"
                    " WHERE tenant_id=$2 AND message_id=$3::uuid",
                    accepted_seq, self.tenant_id, message_id,
                )
        return self._receipt(
            command, "accepted", message_id=message_id, accepted_seq=accepted_seq
        )

    async def load_message(self, message_id: str) -> InboxMessage | None:
        async with self._connection() as connection:
            row = await connection.fetchrow(
                "SELECT * FROM kernel_inbox WHERE message_id=$1::uuid", str(message_id)
            )
        return self._row_to_message(row)

    async def history_input_chunks(
        self, accepted: dict[str, str], *, tenant_id: str, agent_instance_id: str,
        session_id: str, offset: int, limit: int,
    ) -> dict[str, tuple[str, int | None]]:
        """Read only the caller-visible content from verified enqueue commands."""
        async with self._connection() as connection:
            rows = await connection.fetch("""
                SELECT message_id::text AS id,
                       substring((payload->'payload'->'content')::text FROM $7::integer FOR $8::integer) AS part
                FROM kernel_inbox
                JOIN unnest($1::uuid[], $2::text[]) AS accepted(id, cmd)
                  ON message_id=accepted.id AND payload->>'command_id'=accepted.cmd
                WHERE tenant_id=$3 AND agent_instance_id=$4 AND session_id=$5
                  AND payload->>'command_type'='enqueue' AND payload->>'tenant_id'=$6
                  AND payload->>'agent_instance_id'=$4 AND payload->>'session_id'=$5
            """, list(accepted), list(accepted.values()), self.tenant_id, agent_instance_id,
                session_id, tenant_id, offset + 1, limit + 1)
        return {
            row["id"]: (row["part"][:limit], offset + limit if len(row["part"]) > limit else None)
            for row in rows if row["part"] is not None
        }

    async def history_native_message_ids(
        self, accepted: dict[str, str], *, tenant_id: str, agent_instance_id: str, session_id: str,
    ) -> set[str]:
        """Verify native user bindings without transferring the admitted input body."""
        verified = set()
        ids = list(accepted)
        for start in range(0, len(ids), 100):
            batch = ids[start:start + 100]
            async with self._connection() as connection:
                rows = await connection.fetch("""
                    SELECT message_id::text AS id FROM kernel_inbox
                    JOIN unnest($1::uuid[], $2::text[]) AS accepted(id, cmd)
                      ON message_id=accepted.id
                    WHERE tenant_id=$3 AND agent_instance_id=$4 AND session_id=$5
                      AND payload @> jsonb_build_object(
                          'command_type', 'enqueue', 'command_id', accepted.cmd,
                          'tenant_id', $6::text, 'agent_instance_id', $4::text,
                          'session_id', $5::text)
                """, batch, [accepted[mid] for mid in batch], self.tenant_id,
                    agent_instance_id, session_id, tenant_id)
            verified.update(row["id"] for row in rows)
        return verified

    async def load_messages_for_history(
        self, message_ids: list[str], *, tenant_id: str, agent_instance_id: str,
        session_id: str,
    ) -> dict[str, InboxMessage]:
        """Fetch admitted messages in bounded batches with the original scope."""
        result: dict[str, InboxMessage] = {}
        for start in range(0, len(message_ids), 100):
            batch = message_ids[start:start + 100]
            async with self._connection() as connection:
                budget = CURRENT_HISTORY_READ_BUDGET.get()
                async with (connection.transaction(isolation="repeatable_read", readonly=True)
                            if budget is not None else nullcontext()):
                    if budget is not None:
                        size = await connection.fetchval(
                            "SELECT COALESCE(SUM(octet_length(payload::text)+512),0) "
                            "FROM kernel_inbox WHERE message_id=ANY($1::uuid[]) "
                            "AND tenant_id=$2 AND agent_instance_id=$3 AND session_id=$4",
                            batch, tenant_id, agent_instance_id, session_id,
                        )
                        budget.account(int(size or 0))
                    rows = await connection.fetch(
                        "SELECT * FROM kernel_inbox WHERE message_id=ANY($1::uuid[]) "
                        "AND tenant_id=$2 AND agent_instance_id=$3 AND session_id=$4",
                        batch, tenant_id, agent_instance_id, session_id,
                    )
            for row in rows:
                message = self._row_to_message(row)
                if message is not None:
                    result[message.message_id] = message
        return result

    @staticmethod
    def _row_to_message(row: Any) -> InboxMessage | None:
        if row is None:
            return None
        return InboxMessage(
            message_id=str(row["message_id"]),
            agent_instance_id=row["agent_instance_id"],
            session_id=row["session_id"],
            idempotency_key=row["idempotency_key"],
            request_digest=row["request_digest"],
            accepted_seq=int(row["accepted_seq"]),
            status=InboxState(row["status"]),
            claimed_fence=(
                int(row["claimed_fence"]) if row["claimed_fence"] is not None else None
            ),
            command=AgentControlCommand.model_validate_json(row["payload"]),
        )

    async def load_by_idempotency(
        self, session_id: str, idempotency_key: str
    ) -> InboxMessage | None:
        async with self._connection() as connection:
            row = await connection.fetchrow(
                "SELECT * FROM kernel_inbox WHERE tenant_id=$1 AND session_id=$2"
                " AND idempotency_key=$3",
                self.tenant_id,
                session_id,
                idempotency_key,
            )
        return self._row_to_message(row)

    async def reject_command(
        self,
        command: AgentControlCommand,
        *,
        status: str,
        code: str,
        message: str,
        retryable: bool = False,
    ) -> AgentControlReceipt:
        """admission 拒绝（invalid_permit / unsupported / ...）的脱敏审计 + receipt。

        与 InMemory 版语义一致：只追加 ``control.command_rejected`` 事实，
        不写 Inbox 行。
        """
        async with self._connection(write=True) as connection:
            async with connection.transaction():
                await self._append_admission(
                    connection,
                    command,
                    control_event(
                        session_id=command.session_id,
                        event_type="control.command_rejected",
                        payload={
                            "command_id": str(command.command_id),
                            "status": status,
                            "reason": code,
                        },
                        causation_id=str(command.command_id),
                    ),
                )
        return self._receipt(
            command,
            status,
            error=ControlError(code=code, message=message, retryable=retryable),
        )

    async def list_messages(
        self, agent_instance_id: str, session_id: str | None = None
    ) -> list[InboxMessage]:
        async with self._connection() as connection:
            rows = await connection.fetch(
                "SELECT * FROM kernel_inbox WHERE agent_instance_id=$1"
                + (" AND session_id=$2" if session_id else "")
                + " ORDER BY accepted_seq",
                agent_instance_id,
                *([session_id] if session_id else []),
            )
        return [m for m in (self._row_to_message(r) for r in rows) if m is not None]

    async def pending_session_ids(self, agent_instance_id: str) -> set[str]:
        """Scheduler metadata only: no completed command payloads or N+1 reads."""
        async with self._connection() as connection:
            rows = await connection.fetch(
                f"""
                WITH candidates AS (
                    SELECT session_id, session_namespace, false AS needs_missing FROM kernel_inbox
                    WHERE agent_instance_id=$1 AND tenant_id=$2 AND status IN ('accepted','claimed')
                    UNION ALL
                    SELECT r.session_id, r.session_namespace, r.state='pending' OR NOT EXISTS (
                        SELECT FROM kernel_inbox i WHERE i.agent_instance_id=$1 AND i.tenant_id=$2
                          AND i.session_id=r.session_id AND (i.session_namespace=$3 OR i.session_namespace IS NULL)
                    ) FROM kernel_runs r WHERE r.agent_instance_id=$1 AND r.tenant_id=$2
                      AND r.state IN ('pending','running','paused','waiting')
                    UNION ALL
                    SELECT session_id, session_namespace, true FROM kernel_interactions
                    WHERE agent_instance_id=$1 AND status IN ('pending','resolving')
                      AND (session_namespace=$3 OR (session_namespace IS NULL AND tenant_id=$2))
                )
                SELECT DISTINCT c.session_id FROM candidates c
                LEFT JOIN {KSADK_PG_SESSIONS_TABLE} s ON s.namespace=$3 AND s.id=c.session_id
                WHERE (NOT c.needs_missing OR s.id IS NULL)
                  AND (c.session_namespace=$3 OR (c.session_namespace IS NULL AND (
                    s.id IS NOT NULL OR NOT EXISTS (
                        SELECT FROM {KSADK_PG_SESSIONS_TABLE} other
                        WHERE other.id=c.session_id AND other.tenant_id=$2 AND other.namespace<>$3
                    )
                  )))
                """,
                agent_instance_id, self.tenant_id, self._events._namespace,
            )
        return {row["session_id"] for row in rows}

    async def is_session_missing(self, session_id: str) -> bool:
        async with self._connection() as connection:
            return not await connection.fetchval(
                f"SELECT 1 FROM {KSADK_PG_SESSIONS_TABLE} WHERE namespace=$1 AND id=$2",
                self._events._namespace, session_id,
            )

    async def read_runtime_leases(
        self, agent_instance_id: str, session_ids: list[str],
    ) -> dict[str, ActivationLease]:
        """One real DB round trip for reachability and every retained fence."""
        async with self._connection() as connection:
            rows = await connection.fetch(
                "SELECT session_id,activation_id,fencing_token,lease_expires_at,"
                "bundle_digest,runtime_type,capability_digest FROM kernel_activations "
                "WHERE agent_instance_id=$1 AND session_id=ANY($2::text[]) "
                "AND released=FALSE AND lease_expires_at>clock_timestamp()",
                agent_instance_id, session_ids,
            )
        return {row["session_id"]: ActivationLease(
            agent_instance_id=agent_instance_id, activation_id=row["activation_id"],
            fencing_token=int(row["fencing_token"]),
            lease_expires_at=row["lease_expires_at"].isoformat(),
            bundle_digest=row["bundle_digest"], runtime_type=row["runtime_type"],
            capability_digest=row["capability_digest"],
        ) for row in rows}

    async def renew_owned_activations(
        self, agent_instance_id: str, owned: dict[str, tuple[str, int]], *,
        lease_ttl_seconds: float,
    ) -> set[str]:
        """Renew valid leases in one statement, retaining owner/fence checks.

        Expired, released or foreign leases are never revived by this port;
        they retain the ordinary acquire/takeover/recovery path.
        """
        if not math.isfinite(lease_ttl_seconds) or lease_ttl_seconds <= 0:
            raise ValueError("lease TTL must be positive finite seconds")
        if not owned:
            return set()
        sessions = list(owned)
        async with self._connection(write=True) as connection:
            rows = await connection.fetch(
                "WITH requested AS (SELECT * FROM UNNEST($2::text[],$3::text[],$4::bigint[]) "
                "AS r(session_id,activation_id,fencing_token)) "
                "UPDATE kernel_activations a SET lease_expires_at="
                "clock_timestamp()+$5::double precision*interval '1 second' "
                "FROM requested r WHERE a.agent_instance_id=$1 "
                "AND a.session_id=r.session_id AND a.activation_id=r.activation_id "
                "AND a.fencing_token=r.fencing_token AND a.released=FALSE "
                "AND a.lease_expires_at>clock_timestamp() RETURNING a.session_id",
                agent_instance_id, sessions, [owned[s][0] for s in sessions],
                [owned[s][1] for s in sessions], lease_ttl_seconds,
            )
        return {row["session_id"] for row in rows}

    async def list_pending(
        self,
        agent_instance_id: str,
        session_id: str | None = None,
        *,
        fencing_token: int | None = None,
    ) -> list[InboxMessage]:
        """按 accepted_seq 返回可恢复消息。

        传入当前 fence 时，旧 fence 留下的 ``claimed`` 也必须可见；真正的
        owner 校验与 token 改写由 ``claim_message`` 在事务内完成。否则 Pod
        恰好在 claim 后退出，会让 stale claimed 永久挡住 FIFO 头。
        """
        sql = (
            "SELECT * FROM kernel_inbox WHERE agent_instance_id=$1 AND tenant_id=$2"
            " AND (session_namespace=$3 OR session_namespace IS NULL)"
            + (" AND session_id=$4" if session_id else "")
            + (
                " AND status IN ('accepted','claimed')"
                if fencing_token is not None
                else " AND status='accepted'"
            )
            + " ORDER BY accepted_seq"
        )
        args: list[Any] = [agent_instance_id, self.tenant_id, self._events._namespace]
        if session_id:
            args.append(session_id)
        async with self._connection() as connection:
            rows = await connection.fetch(sql, *args)
        return [m for m in (self._row_to_message(r) for r in rows) if m is not None]

    async def claim_message(self, message_id: str, fencing_token: int) -> InboxMessage:
        """按 message_id 认领（worker 选择性 FIFO）；同 fence 重复认领幂等。"""
        message_id = str(message_id)
        async with self._connection(write=True) as connection:
            async with connection.transaction():
                # Lock grant before Inbox, matching the revocation lock order.
                candidate = await connection.fetchrow(
                    "SELECT payload FROM kernel_inbox WHERE message_id=$1::uuid AND tenant_id=$2"
                    " AND (session_namespace=$3 OR session_namespace IS NULL)",
                    message_id, self.tenant_id, self._events._namespace,
                )
                if candidate is None:
                    raise InvalidCommandError(f"unknown message_id {message_id!r}")
                command = AgentControlCommand.model_validate_json(candidate["payload"])
                grant = await self._postgres_lock_command_grant(connection, command)
                row = await connection.fetchrow(
                    "SELECT * FROM kernel_inbox WHERE message_id=$1::uuid FOR UPDATE",
                    message_id,
                )
                if row is None:
                    raise InvalidCommandError(f"unknown message_id {message_id!r}")
                activation = await self._assert_fence(
                    connection, row["agent_instance_id"], row["session_id"], fencing_token,
                )
                await self._postgres_require_claim_grant(connection, row, command, grant)
                if (
                    row["status"] == InboxState.CLAIMED.value
                    and int(row["claimed_fence"]) == int(fencing_token)
                ):
                    return self._row_to_message(row)
                if row["status"] not in (
                    InboxState.ACCEPTED.value,
                    InboxState.CLAIMED.value,
                ):
                    raise InvalidCommandError(
                        f"message {message_id!r} is not claimable"
                        f" at status {row['status']}"
                    )
                command = AgentControlCommand.model_validate_json(row["payload"])
                if command.command_type == "enqueue":
                    # Strict per-session FIFO is a database invariant, not a
                    # scheduler convention.  A second worker may have listed
                    # pending rows before the first worker committed its
                    # claim.  Never let it skip an earlier enqueue that is
                    # still accepted/claimed; the query also observes an
                    # uncommitted earlier update as ``accepted`` under READ
                    # COMMITTED, so the later claim fails closed.
                    earlier = await connection.fetchval(
                        "SELECT EXISTS (SELECT 1 FROM kernel_inbox"
                        " WHERE tenant_id=$1 AND agent_instance_id=$2"
                        " AND session_id=$3 AND accepted_seq < $4"
                        " AND (session_namespace=$5 OR session_namespace IS NULL)"
                        " AND status IN ('accepted','claimed')"
                        " AND payload->>'command_type'='enqueue')",
                        self.tenant_id,
                        row["agent_instance_id"],
                        row["session_id"],
                        int(row["accepted_seq"]),
                        self._events._namespace,
                    )
                    if earlier:
                        raise InvalidCommandError(
                            f"message {message_id!r} is not the FIFO enqueue head"
                        )
                if row["status"] == InboxState.ACCEPTED.value:
                    assert_inbox_transition(
                        InboxState(row["status"]), InboxState.CLAIMED
                    )
                claimed = await connection.fetchrow(
                    "UPDATE kernel_inbox SET status='claimed', claimed_fence=$1"
                    " WHERE message_id=$2::uuid RETURNING *",
                    int(fencing_token),
                    message_id,
                )
                await self._append_activation_fact(
                    connection,
                    control_event(
                        session_id=row["session_id"],
                        event_type="control.message_claimed",
                        payload={
                            "message_id": message_id,
                            "accepted_seq": int(row["accepted_seq"]),
                            "fencing_token": int(fencing_token),
                        },
                    ),
                    activation,
                    fencing_token,
                )
        # Return only after the claim and its activation fact have committed.
        message = self._row_to_message(claimed)
        if message is None:
            raise InvalidCommandError("claim did not update the Inbox row")
        return message

    async def discard_claim(self, message_id: str, *, expected_fence: int) -> None:
        """typed rejection 的确定性收口：CLAIMED -> DISCARDED。"""
        message_id = str(message_id)
        async with self._connection(write=True) as connection:
            async with connection.transaction():
                row = await connection.fetchrow(
                    "SELECT * FROM kernel_inbox WHERE message_id=$1::uuid FOR UPDATE",
                    message_id,
                )
                if row is None:
                    raise InvalidCommandError(f"unknown message_id {message_id!r}")
                activation = await self._assert_fence(
                    connection,
                    row["agent_instance_id"],
                    row["session_id"],
                    expected_fence,
                )
                if (
                    row["status"] != InboxState.CLAIMED.value
                    or int(row["claimed_fence"]) != int(expected_fence)
                ):
                    raise StaleFenceError(
                        f"message {message_id!r} is not claimed at fence {expected_fence}"
                    )
                assert_inbox_transition(InboxState(row["status"]), InboxState.DISCARDED)
                await connection.execute(
                    "UPDATE kernel_inbox SET status='discarded' WHERE message_id=$1::uuid",
                    message_id,
                )
                await self._append_activation_fact(
                    connection,
                    control_event(
                        session_id=row["session_id"],
                        event_type="control.message_discarded",
                        payload={
                            "message_id": message_id,
                            "fencing_token": int(expected_fence),
                        },
                    ),
                    activation,
                    expected_fence,
                )

    async def inbox_depth(
        self, agent_instance_id: str, session_id: str | None = None
    ) -> int:
        async with self._connection() as connection:
            return int(
                await connection.fetchval(
                    "SELECT COUNT(*) FROM kernel_inbox WHERE agent_instance_id=$1"
                    + (" AND session_id=$2" if session_id else "")
                    + " AND status='accepted'",
                    agent_instance_id,
                    *([session_id] if session_id else []),
                )
            )

    async def has_claimed_work(self, agent_instance_id: str, session_id: str) -> bool:
        """Observe a Worker claim before its Run reaches the active query."""
        async with self._connection() as connection:
            return bool(await connection.fetchval(
                "SELECT EXISTS(SELECT 1 FROM kernel_inbox WHERE agent_instance_id=$1"
                " AND tenant_id=$2 AND (session_namespace=$3 OR session_namespace IS NULL)"
                " AND session_id=$4 AND status='claimed')",
                agent_instance_id, self.tenant_id, self._events._namespace, session_id,
            ))

    async def _active_row(
        self, agent_instance_id: str, session_id: str | None, columns: str,
    ) -> Any:
        # Only static projections supplied by the methods below. Keep scope,
        # active states, and legacy namespace handling identical for every read.
        async with self._connection() as connection:
            return await connection.fetchrow(
                f"SELECT {columns} FROM kernel_runs WHERE agent_instance_id=$1 AND tenant_id=$2"
                " AND (session_namespace=$3 OR session_namespace IS NULL)"
                + (" AND session_id=$4" if session_id else "")
                + " AND state IN ('running','paused','waiting') ORDER BY created_at LIMIT 1",
                agent_instance_id, self.tenant_id, self._events._namespace,
                *([session_id] if session_id else []),
            )

    async def find_active_run(
        self, agent_instance_id: str, session_id: str | None = None
    ) -> RunRecord | None:
        row = await self._active_row(agent_instance_id, session_id, "*")
        return self._run_record(row) if row is not None else None

    async def find_active_run_status(
        self, agent_instance_id: str, session_id: str | None = None
    ) -> ActiveRunStatus | None:
        row = await self._active_row(agent_instance_id, session_id, "run_id, session_id, state")
        if row is None:
            return None
        return ActiveRunStatus(row["run_id"], row["session_id"], RunState(row["state"]))

    async def active_retry_state(
        self, agent_instance_id: str, session_id: str,
    ) -> tuple[str | None, bool]:
        """Take one snapshot for the retry decision, never for a transition."""
        from ksadk.kernel.recovery import is_checkpointed_native_wait

        row = await self._active_row(
            agent_instance_id, session_id,
            "run_id, agent_instance_id, session_id, state, activation_fence,"
            " created_at, updated_at, CASE WHEN state='waiting'"
            " THEN jsonb_build_object('handle', metadata->'handle')"
            " ELSE '{}'::jsonb END AS metadata",
        )
        if row is None:
            return None, False
        return row["run_id"], is_checkpointed_native_wait(self._run_record(row))

    async def find_active_authorization_run(
        self, agent_instance_id: str, session_id: str,
    ) -> RunRecord | None:
        # An idle MCP poll need not transfer an unrelated run's attachments.
        row = await self._active_row(
            agent_instance_id, session_id,
            "run_id, agent_instance_id, session_id, state, activation_fence,"
            " created_at, updated_at,"
            " CASE WHEN metadata ? 'mcp_authorization' THEN metadata END AS metadata",
        )
        return self._run_record(row) if row and row["metadata"] is not None else None

    async def refresh_stream_run(self, run: RunRecord, *, expected_fence: int) -> RunRecord | None:
        # start_request is immutable once the stream starts. Reuse it only
        # for this exact owner; all mutable fields come from the current row.
        if run.activation_fence != expected_fence or "start_request" not in run.metadata:
            return await self.find_active_run(run.agent_instance_id, run.session_id)
        row = await self._active_row(
            run.agent_instance_id, run.session_id,
            "run_id, agent_instance_id, session_id, state, activation_fence,"
            " created_at, updated_at,"
            " metadata ? 'start_request' AS has_start, metadata - 'start_request' AS metadata",
        )
        if not row or row["run_id"] != run.run_id:
            return None
        if row["activation_fence"] != expected_fence:
            return await self.find_active_run(run.agent_instance_id, run.session_id)
        latest = self._run_record(row)
        if row["has_start"]:
            latest.metadata["start_request"] = run.metadata["start_request"]
        return latest

    async def can_start_enqueue(
        self, agent_instance_id: str, session_id: str, activation_id: str
    ) -> bool:
        """Scheduling hint only. claim_message still fences and locks the grant."""
        async with self._connection() as connection:
            return await connection.fetchval(
                "SELECT EXISTS (SELECT 1 FROM kernel_activations"
                " WHERE agent_instance_id=$1 AND session_id=$2 AND activation_id=$3"
                " AND NOT released AND lease_expires_at > clock_timestamp())"
                " AND NOT EXISTS (SELECT 1 FROM kernel_runs"
                " WHERE agent_instance_id=$1 AND session_id=$2 AND tenant_id=$4"
                " AND (session_namespace=$5 OR session_namespace IS NULL)"
                " AND state IN ('running','paused','waiting'))",
                agent_instance_id, session_id, activation_id, self.tenant_id, self._events._namespace,
            )

    async def current_lease(
        self, agent_instance_id: str, session_id: str | None = None
    ) -> ActivationLease | None:
        async with self._connection() as connection:
            row = await connection.fetchrow(
                "SELECT * FROM kernel_activations WHERE agent_instance_id=$1"
                + (" AND session_id=$2" if session_id else "")
                + " AND released=FALSE AND lease_expires_at > clock_timestamp()"
                + (" ORDER BY lease_expires_at DESC LIMIT 1"),
                agent_instance_id,
                *([session_id] if session_id else []),
            )
        if row is None:
            return None
        return ActivationLease(
            agent_instance_id=row["agent_instance_id"],
            activation_id=row["activation_id"],
            fencing_token=int(row["fencing_token"]),
            lease_expires_at=row["lease_expires_at"].isoformat(),
            bundle_digest=row["bundle_digest"],
            runtime_type=row["runtime_type"],
            capability_digest=row["capability_digest"],
        )

    async def claim_next(
        self, agent_instance_id: str, session_id: str, fencing_token: int
    ) -> InboxMessage | None:
        async with self._connection(write=True) as connection:
            async with connection.transaction():
                activation = await self._assert_fence(
                    connection, agent_instance_id, session_id, fencing_token
                )
                row = await connection.fetchrow(
                    "SELECT * FROM kernel_inbox"
                    " WHERE agent_instance_id=$1 AND session_id=$2"
                    " AND tenant_id=$4 AND (session_namespace=$5 OR session_namespace IS NULL)"
                    " AND (status='accepted' OR (status='claimed' AND claimed_fence <> $3))"
                    " ORDER BY accepted_seq"
                    " FOR UPDATE SKIP LOCKED"
                    " LIMIT 1",
                    agent_instance_id,
                    session_id,
                    int(fencing_token),
                    self.tenant_id, self._events._namespace,
                )
                if row is None:
                    return None
                command = AgentControlCommand.model_validate_json(row["payload"])
                grant_qualified_path = execution_grant_id(command) is not None
                if not grant_qualified_path:
                    if row["status"] == InboxState.ACCEPTED.value:
                        assert_inbox_transition(InboxState(row["status"]), InboxState.CLAIMED)
                    await connection.execute(
                        "UPDATE kernel_inbox SET status='claimed', claimed_fence=$1"
                        " WHERE message_id=$2::uuid",
                        int(fencing_token),
                        str(row["message_id"]),
                    )
                    await self._append_activation_fact(
                        connection,
                        control_event(
                            session_id=session_id,
                            event_type="control.message_claimed",
                            payload={
                                "message_id": str(row["message_id"]),
                                "fencing_token": int(fencing_token),
                            },
                        ),
                        activation,
                        fencing_token,
                    )
        if grant_qualified_path:
            return await self.claim_message(str(row["message_id"]), fencing_token)
        return await self.load_message(row["message_id"])

    async def complete_claim(self, message_id: str, *, expected_fence: int) -> None:
        message_id = str(message_id)
        async with self._connection(write=True) as connection:
            async with connection.transaction():
                row = await connection.fetchrow(
                    "SELECT * FROM kernel_inbox WHERE message_id=$1::uuid", message_id
                )
                if row is None:
                    raise InvalidCommandError(f"unknown message_id {message_id!r}")
                activation = await self._assert_fence(
                    connection, row["agent_instance_id"], row["session_id"], expected_fence
                )
                if (
                    row["status"] != InboxState.CLAIMED.value
                    or row["claimed_fence"] != int(expected_fence)
                ):
                    raise StaleFenceError(
                        f"message {message_id!r} is not claimed at fence {expected_fence}"
                    )
                assert_inbox_transition(InboxState(row["status"]), InboxState.COMPLETED)
                await connection.execute(
                    "UPDATE kernel_inbox SET status='completed' WHERE message_id=$1::uuid",
                    message_id,
                )
                await self._append_activation_fact(
                    connection,
                    control_event(
                        session_id=row["session_id"],
                        event_type="control.message_completed",
                        payload={"message_id": message_id, "fencing_token": int(expected_fence)},
                    ),
                    activation,
                    expected_fence,
                )

    # ------------------------------------------------------------- activations

    async def acquire_activation(self, request: ActivationLeaseRequest) -> ActivationLease:
        async with self._connection(write=True) as connection:
            async with connection.transaction():
                # ON CONFLICT locks the row before evaluating its UPDATE predicate.
                # Defer a poll while a fenced append holds FOR SHARE. The upsert
                # still decides ownership atomically, including concurrent inserts.
                row = await connection.fetchrow(
                    f"""
                    INSERT INTO kernel_activations (
                        agent_instance_id, session_id, activation_id, fencing_token,
                        lease_expires_at, runtime_type, bundle_digest, capability_digest, session_namespace
                    )
                    SELECT $1, $2, $3, 1, clock_timestamp() + make_interval(secs => $4), $5, $6, $7, $8
                    WHERE NOT EXISTS (
                        SELECT FROM kernel_activations
                        WHERE agent_instance_id=$1 AND session_id=$2
                    ) OR EXISTS (
                        SELECT FROM kernel_activations
                        WHERE agent_instance_id=$1 AND session_id=$2
                          AND (released OR lease_expires_at <= clock_timestamp() OR activation_id=$3)
                        FOR UPDATE SKIP LOCKED
                    )
                    ON CONFLICT (agent_instance_id, session_id) DO UPDATE SET
                        activation_id = excluded.activation_id,
                        fencing_token = CASE
                            WHEN kernel_activations.activation_id = excluded.activation_id
                                AND NOT kernel_activations.released
                                AND kernel_activations.lease_expires_at > clock_timestamp()
                                THEN kernel_activations.fencing_token
                            ELSE kernel_activations.fencing_token + 1
                        END,
                        lease_expires_at = excluded.lease_expires_at,
                        released = FALSE,
                        runtime_type = excluded.runtime_type,
                        bundle_digest = excluded.bundle_digest,
                        capability_digest = excluded.capability_digest,
                        session_namespace = excluded.session_namespace
                    WHERE (kernel_activations.session_namespace IS NULL
                       OR kernel_activations.session_namespace=excluded.session_namespace
                       OR (kernel_activations.released AND NOT EXISTS (
                           SELECT FROM {KSADK_PG_SESSIONS_TABLE} previous
                           WHERE previous.namespace=kernel_activations.session_namespace AND previous.id=$2
                       )))
                      AND (kernel_activations.released
                       OR kernel_activations.lease_expires_at <= clock_timestamp()
                       OR kernel_activations.activation_id = excluded.activation_id)
                    RETURNING fencing_token, lease_expires_at, EXISTS (
                        SELECT FROM {KSADK_PG_SESSIONS_TABLE} WHERE namespace=$8 AND id=$2 FOR KEY SHARE
                    ) AS session_present
                    """,
                    request.agent_instance_id,
                    request.session_id,
                    request.activation_id,
                    request.lease_ttl_seconds,
                    request.runtime_type,
                    request.bundle_digest,
                    request.capability_digest,
                    self._events._namespace,
                )
                if row is None:
                    holder = await connection.fetchrow(
                        "SELECT activation_id, lease_expires_at FROM kernel_activations"
                        " WHERE agent_instance_id=$1 AND session_id=$2",
                        request.agent_instance_id,
                        request.session_id,
                    )
                    raise InvalidCommandError(
                        "activation lease is busy or still held by another owner",
                        details={
                            "holder": holder["activation_id"] if holder else None,
                            "lease_expires_at": (
                                holder["lease_expires_at"].isoformat() if holder else None
                            ),
                        },
                    )
                token = row["fencing_token"]
                if not row["session_present"]:
                    # Ownership and orphan retirement commit together. The function
                    # rechecks the parent before touching any work.
                    advanced = await connection.fetchval(
                        "SELECT ksadk_retire_kernel_session($1,$2,$3,$4,'session_missing')",
                        self._events._namespace, self.tenant_id, request.session_id, request.agent_instance_id,
                    )
                    if advanced is not None:
                        token = advanced
        return ActivationLease(
            agent_instance_id=request.agent_instance_id,
            activation_id=request.activation_id,
            fencing_token=int(token),
            lease_expires_at=row["lease_expires_at"].isoformat(),
            bundle_digest=request.bundle_digest,
            runtime_type=request.runtime_type,
            capability_digest=request.capability_digest,
        )

    async def renew_activation(
        self, activation_id: str, *, expected_fence: int, lease_ttl_seconds: float
    ) -> ActivationLease:
        async with self._connection(write=True) as connection:
            async with connection.transaction():
                row = await connection.fetchrow(
                    "SELECT * FROM kernel_activations WHERE activation_id=$1 FOR UPDATE",
                    activation_id,
                )
                if row is None:
                    raise InvalidCommandError(f"unknown activation_id {activation_id!r}")
                if (
                    row["released"]
                    or row["lease_expires_at"] <= await connection.fetchval(
                        "SELECT clock_timestamp()"
                    )
                    or int(row["fencing_token"]) != int(expected_fence)
                ):
                    raise StaleFenceError(
                        f"cannot renew activation {activation_id!r} at fence {expected_fence}"
                    )
                expires_at = await connection.fetchval(
                    "UPDATE kernel_activations SET lease_expires_at = clock_timestamp()"
                    " + make_interval(secs => $1) WHERE activation_id=$2"
                    " RETURNING lease_expires_at",
                    lease_ttl_seconds,
                    activation_id,
                )
        return ActivationLease(
            agent_instance_id=row["agent_instance_id"],
            activation_id=activation_id,
            fencing_token=int(row["fencing_token"]),
            lease_expires_at=expires_at.isoformat(),
            bundle_digest=row["bundle_digest"],
            runtime_type=row["runtime_type"],
            capability_digest=row["capability_digest"],
        )

    async def release_activation(self, activation_id: str, *, expected_fence: int) -> None:
        async with self._connection(write=True) as connection:
            async with connection.transaction():
                row = await connection.fetchrow(
                    "SELECT fencing_token, released FROM kernel_activations"
                    " WHERE activation_id=$1 FOR UPDATE",
                    activation_id,
                )
                if row is None:
                    raise InvalidCommandError(f"unknown activation_id {activation_id!r}")
                if row["released"] or int(row["fencing_token"]) != int(expected_fence):
                    raise StaleFenceError(
                        f"cannot release activation {activation_id!r} at fence {expected_fence}"
                    )
                await connection.execute(
                    "UPDATE kernel_activations SET released=TRUE,"
                    " lease_expires_at=clock_timestamp()"
                    " WHERE activation_id=$1",
                    activation_id,
                )

    # ------------------------------------------------------------------ events

    async def append_event(
        self,
        envelope: SessionEventEnvelope,
        *,
        expected_fence: int,
        agent_instance_id: str | None = None,
    ) -> SessionEventEnvelope:
        async with self._connection(write=True) as connection:
            async with connection.transaction():
                activation = await self._resolve_activation(
                    connection, envelope.session_id, agent_instance_id
                )
                # fence 比较必须发生在 event insert 之前且同一事务。
                await self._assert_fence(
                    connection,
                    activation["agent_instance_id"],
                    envelope.session_id,
                    expected_fence,
                )
                return await self._append_activation_fact(
                    connection, envelope, activation, expected_fence
                )

    async def _resolve_activation(
        self, connection: Any, session_id: str, agent_instance_id: str | None
    ) -> dict[str, Any]:
        if agent_instance_id is not None:
            row = await connection.fetchrow(
                "SELECT activation_id, agent_instance_id, session_id, released,"
                " fencing_token, lease_expires_at FROM kernel_activations"
                " WHERE agent_instance_id=$1 AND session_id=$2",
                agent_instance_id,
                session_id,
            )
            if row is None or row["released"]:
                raise StaleFenceError(
                    "no active activation lease",
                    details={"agent_instance_id": agent_instance_id, "session_id": session_id},
                )
            return dict(row)
        rows = await connection.fetch(
            "SELECT activation_id, agent_instance_id, session_id, released,"
            " fencing_token, lease_expires_at FROM kernel_activations WHERE session_id=$1",
            session_id,
        )
        active = [dict(row) for row in rows if not row["released"]]
        if len(active) != 1:
            raise StaleFenceError(
                "cannot resolve a single activation lease for session",
                details={"session_id": session_id, "matches": len(active)},
            )
        return active[0]

    # -------------------------------------------------------------------- runs

    async def find_command_run(
        self, agent_instance_id: str, session_id: str, command_id: str
    ) -> RunRecord | None:
        async with self._connection() as connection:
            rows = await connection.fetch(
                "SELECT run_id FROM kernel_runs WHERE agent_instance_id=$1 AND session_id=$2 "
                "AND metadata->>'command_id'=$3 LIMIT 2",
                agent_instance_id, session_id, command_id,
            )
        if len(rows) > 1:
            raise InvalidCommandError("ambiguous runs for the same command")
        return await self.load_run(rows[0]["run_id"]) if rows else None

    async def find_run_for_start(
        self, run_id: str, agent_instance_id: str, session_id: str, command_id: str
    ) -> RunRecord | None:
        """Preserve stable-ID precedence and reject ambiguous legacy matches."""
        async with self._connection() as connection:
            rows = await connection.fetch(
                "SELECT * FROM kernel_runs WHERE run_id=$1 OR"
                " (agent_instance_id=$2 AND session_id=$3 AND metadata->>'command_id'=$4)"
                " ORDER BY (run_id=$1) DESC LIMIT 2",
                run_id, agent_instance_id, session_id, command_id,
            )
        if len(rows) > 1 and rows[0]["run_id"] != run_id:
            raise InvalidCommandError("ambiguous runs for the same command")
        return self._run_record(rows[0]) if rows else None

    async def load_run(self, run_id: str) -> RunRecord | None:
        async with self._connection() as connection:
            row = await connection.fetchrow(
                "SELECT * FROM kernel_runs WHERE run_id=$1", run_id
            )
        if row is None:
            return None
        return self._run_record(row)

    @staticmethod
    def _run_record(row: Any) -> RunRecord:
        return RunRecord(
            run_id=row["run_id"],
            agent_instance_id=row["agent_instance_id"],
            session_id=row["session_id"],
            state=row["state"],
            activation_fence=int(row["activation_fence"]),
            created_at=row["created_at"].isoformat(),
            updated_at=row["updated_at"].isoformat(),
            metadata=json.loads(row["metadata"]),
        )

    async def history_input_command_ids(
        self, run_ids: list[str], *, agent_instance_id: str, session_id: str,
    ) -> dict[str, str]:
        """Return only the stable command identity, without loading run metadata blobs."""
        async with self._connection() as connection:
            rows = await connection.fetch("""
                SELECT run_id, metadata->>'command_id' AS cmd FROM kernel_runs
                WHERE run_id=ANY($1::text[]) AND tenant_id=$2
                  AND agent_instance_id=$3 AND session_id=$4
                  AND length(metadata->>'command_id') BETWEEN 1 AND 128
            """, run_ids, self.tenant_id, agent_instance_id, session_id)
        return {row["run_id"]: row["cmd"] for row in rows}

    async def history_input_start_seq(
        self, command_id: str, *, agent_instance_id: str, session_id: str,
        after_seq_id: int, before_seq_id: int,
    ) -> int | None:
        """Locate the durable acceptance in its Session sequence space."""
        async with self._connection() as connection:
            return await connection.fetchval(f"""
                SELECT e.seq_id
                FROM kernel_inbox AS i
                JOIN {KSADK_PG_EVENTS_TABLE} AS e
                  ON e.namespace=$1 AND e.session_id=i.session_id AND e.seq_id=i.accepted_seq
                WHERE i.tenant_id=$2 AND i.agent_instance_id=$3 AND i.session_id=$4
                  AND i.session_namespace=$1 AND i.payload->>'command_id'=$5
                  AND i.accepted_seq>$6 AND i.accepted_seq<$7
                  AND e.event_type='control.command_accepted'
                  AND e.content_json#>>'{{session_event,family}}'='control'
                  AND e.content_json#>>'{{session_event,payload,command_id}}'=$5
                  AND e.content_json#>>'{{session_event,payload,message_id}}'=i.message_id::text
                  AND e.content_json#>>'{{session_event,payload,command_type}}'='enqueue'
                ORDER BY e.seq_id DESC LIMIT 1
            """, self._events._namespace, self.tenant_id, agent_instance_id, session_id,
                command_id, after_seq_id, before_seq_id)

    async def load_runs_for_history(
        self, run_ids: list[str], *, tenant_id: str, agent_instance_id: str,
        session_id: str,
    ) -> dict[str, RunRecord]:
        result: dict[str, RunRecord] = {}
        for start in range(0, len(run_ids), 100):
            batch = run_ids[start:start + 100]
            async with self._connection() as connection:
                budget = CURRENT_HISTORY_READ_BUDGET.get()
                async with (connection.transaction(isolation="repeatable_read", readonly=True)
                            if budget is not None else nullcontext()):
                    if budget is not None:
                        size = await connection.fetchval(
                            "SELECT COALESCE(SUM(octet_length(metadata::text)+512),0) "
                            "FROM kernel_runs WHERE run_id=ANY($1::text[]) "
                            "AND tenant_id=$2 AND agent_instance_id=$3 AND session_id=$4",
                            batch, tenant_id, agent_instance_id, session_id,
                        )
                        budget.account(int(size or 0))
                    rows = await connection.fetch(
                        "SELECT * FROM kernel_runs WHERE run_id=ANY($1::text[]) "
                        "AND tenant_id=$2 AND agent_instance_id=$3 AND session_id=$4",
                        batch, tenant_id, agent_instance_id, session_id,
                    )
            for row in rows:
                result[row["run_id"]] = RunRecord(
                    run_id=row["run_id"], agent_instance_id=row["agent_instance_id"],
                    session_id=row["session_id"], state=row["state"],
                    activation_fence=int(row["activation_fence"]),
                    created_at=row["created_at"].isoformat(),
                    updated_at=row["updated_at"].isoformat(),
                    metadata=json.loads(row["metadata"]),
                )
        return result

    async def save_runtime_checkpoint(
        self, run_id: str, checkpoint: dict, *, agent_instance_id: str,
        session_id: str, guard: ActivationWriteGuard,
    ) -> None:
        from ksadk.kernel.runtime_checkpoint import checkpoint_copy, require_checkpoint_owner

        checkpoint = checkpoint_copy(checkpoint)
        async with self._connection(write=True) as connection:
            async with connection.transaction():
                activation = await self._assert_fence(
                    connection, agent_instance_id, session_id, guard.fencing_token,
                )
                if str(activation["activation_id"]) != guard.activation_id:
                    raise StaleFenceError("runtime checkpoint activation mismatch")
                row = await connection.fetchrow(
                    "SELECT run_id, agent_instance_id, session_id, state FROM kernel_runs "
                    "WHERE run_id=$1 FOR UPDATE", run_id,
                )
                run = (RunRecord(run_id=row["run_id"], agent_instance_id=row["agent_instance_id"],
                                 session_id=row["session_id"], state=row["state"])
                       if row is not None else None)
                require_checkpoint_owner(
                    run, agent_instance_id=agent_instance_id, session_id=session_id,
                )
                await connection.execute(
                    "UPDATE kernel_runs SET metadata=jsonb_set(metadata, '{runtime_checkpoint}', "
                    "$2::jsonb), updated_at=now() WHERE run_id=$1",
                    run_id, json.dumps(checkpoint, ensure_ascii=False),
                )

    async def save_run_transition(
        self, run: RunRecord, *, expected_fence: int
    ) -> RunRecord:
        async with self._connection(write=True) as connection:
            async with connection.transaction():
                activation = await self._assert_fence(
                    connection, run.agent_instance_id, run.session_id, expected_fence
                )
                existing = await connection.fetchrow(
                    "SELECT state, created_at, metadata->'runtime_checkpoint' AS checkpoint "
                    "FROM kernel_runs WHERE run_id=$1 FOR UPDATE", run.run_id
                )
                from ksadk.kernel.runtime_checkpoint import preserve_runtime_checkpoint

                run = run.model_copy(update={"metadata": preserve_runtime_checkpoint(
                    run.metadata, {"runtime_checkpoint": json.loads(existing["checkpoint"])}
                    if existing and existing["checkpoint"] is not None else None,
                )})
                assert_run_transition(
                    RunState(existing["state"]) if existing is not None else None, run.state
                )
                if is_active_run(run.state):
                    clash = await connection.fetchval(
                        "SELECT run_id FROM kernel_runs WHERE session_id=$1 AND run_id <> $2"
                        " AND (session_namespace=$3 OR (session_namespace IS NULL AND tenant_id=$4))"
                        " AND state IN ('running','paused','waiting')",
                        run.session_id,
                        run.run_id,
                        self._events._namespace,
                        self.tenant_id,
                    )
                    if clash is not None:
                        raise InvalidCommandError(
                            "session already has an active run",
                            details={"session_id": run.session_id, "active_run_id": clash},
                        )
                timestamp = now_iso()
                stored = run.model_copy(
                    update={
                        "activation_fence": int(expected_fence),
                        "created_at": (
                            existing["created_at"].isoformat() if existing else timestamp
                        ),
                        "updated_at": timestamp,
                    }
                )
                await connection.execute(
                    """
                    INSERT INTO kernel_runs (run_id, tenant_id, agent_instance_id, session_id,
                        state, activation_fence, created_at, updated_at, metadata, session_namespace)
                    VALUES ($1, $2, $3, $4, $5, $6, now(), now(), $7::jsonb, $8)
                    ON CONFLICT (run_id) DO UPDATE SET
                        state = excluded.state,
                        activation_fence = excluded.activation_fence,
                        updated_at = now(),
                        metadata = excluded.metadata, session_namespace=excluded.session_namespace
                    """,
                    stored.run_id,
                    self.tenant_id,
                    stored.agent_instance_id,
                    stored.session_id,
                    stored.state.value,
                    stored.activation_fence,
                    json.dumps(stored.metadata, ensure_ascii=False),
                    self._events._namespace,
                )
                await self._append_activation_fact(
                    connection,
                    control_event(
                        session_id=run.session_id,
                        event_type="control.run_transition",
                        payload={
                            "run_id": run.run_id,
                            "state": run.state.value,
                            "fencing_token": int(expected_fence),
                        },
                        run_id=run.run_id,
                        causation_id=str(run.metadata.get("command_id") or "") or None,
                    ),
                    activation,
                    expected_fence,
                )
        return stored


class PostgresFencedSessionEventStore:
    """事务级 fenced ``SessionEventStore``（Task 4 Step 5）。

    typed RuntimeEvent 写路径（``RuntimeEventStore.append -> append(envelope,
    guard=ActivationWriteGuard)``）的缺口修复：每个 ActivationWriteGuard
    append 都在**同一个 PostgreSQL 事务**里先对 activation 行做
    ``FOR SHARE`` compare-fence（activation_id / fencing_token / 未过期 /
    未 released），再执行 event insert——被 takeover 的旧 owner 在写出任何
    runtime/progress/terminal 事实之前就被 :class:`StaleFenceError` 回滚。

    AdmissionWriteGuard（accepted/rejected admission 事实）继续由
    :class:`PostgresAgentKernelStore` 的 writer 事务内联处理；独立调用时
    走 event log 自开事务。
    """

    subscription_cursor_chain = True

    def __init__(self, store: "PostgresAgentKernelStore") -> None:
        self._store = store
        self._log = store._events

    @asynccontextmanager
    async def _connection(self):
        async with self._store._connection(write=True) as connection:
            yield connection

    async def append(
        self, envelope: SessionEventEnvelope, *, guard: Any
    ) -> SessionEventEnvelope:
        from ksadk.events.session_event import validate_write_guard

        validate_write_guard(envelope, guard)
        if isinstance(guard, ActivationWriteGuard):
            async with asyncio.timeout(session_db_budget().write_operation_seconds):
                async with self._connection() as connection:
                    async with connection.transaction():
                        return await self._log.append_on(
                            connection, envelope, guard,
                            check_fence=lambda: self._assert_activation_fence(
                                connection, guard, envelope.session_id
                            ),
                        )
        return await self._log.append(envelope, guard=guard)

    async def _assert_activation_fence(
        self, connection: Any, guard: ActivationWriteGuard, session_id: str
    ) -> None:
        row = await connection.fetchrow(
            "SELECT activation_id, fencing_token, lease_expires_at, released"
            " FROM kernel_activations WHERE activation_id = $1 AND session_id = $2"
            " AND (session_namespace=$3 OR session_namespace IS NULL) FOR SHARE",
            guard.activation_id,
            session_id,
            self._log._namespace,
        )
        if (
            row is None
            or row["released"]
            or row["lease_expires_at"] <= await connection.fetchval("SELECT clock_timestamp()")
            or int(row["fencing_token"]) != int(guard.fencing_token)
        ):
            raise StaleFenceError(
                "activation lease does not match runtime event write guard",
                details={
                    "activation_id": guard.activation_id,
                    "expected_fence": int(guard.fencing_token),
                    "observed_activation_id": (
                        str(row["activation_id"]) if row is not None else None
                    ),
                    "observed_fence": (
                        int(row["fencing_token"]) if row is not None else None
                    ),
                    "released": bool(row["released"]) if row is not None else None,
                    "lease_expires_at": (
                        row["lease_expires_at"].isoformat() if row is not None else None
                    ),
                },
            )

    async def read(
        self, session_id: str, after_seq: int, limit: int
    ) -> list[SessionEventEnvelope]:
        return await self._log.read(session_id, after_seq, limit)

    async def get_by_id(self, session_id: str, event_id: Any) -> SessionEventEnvelope | None:
        return await self._log.get_by_id(session_id, event_id)

    async def get_max_seq_id(self, session_id: str) -> int:
        return await self._log.get_max_seq_id(session_id)

    async def has_run_transition(self, session_id, run_id, state):
        return await self._log.has_run_transition(session_id, run_id, state)

    async def find_interaction_resolution(self, record):
        return await self._log.find_interaction_resolution(record)

    async def read_runtime(self, session_id: str, **query) -> list[SessionEventEnvelope]:
        return await self._log.read_runtime(session_id, **query)

    async def read_runtime_for_settlement(self, session_id: str, **query) -> list[SessionEventEnvelope]:
        return await self._log.read_runtime(session_id, _for_settlement=True, **query)

    async def subscribe(
        self, session_id: str, after_seq: int, *, poll_interval: float = 0.25
    ):
        import asyncio

        cursor = int(after_seq or 0)
        while True:
            envelopes = await self._log.read_subscription_page(session_id, cursor)
            for envelope in envelopes:
                cursor = max(cursor, int(envelope.seq))
                yield envelope
            if not envelopes:
                await asyncio.sleep(poll_interval)

    async def subscribe_recovering(
        self, session_id: str, after_seq: int, *, poll_interval: float = 0.25,
    ):
        """Internal A2A observation: resume reads, never submit another command.

        Public SSE keeps its existing transport recovery/permit boundary. This
        capability is for the direct, already-admitted A2A observer which has
        no HTTP reconnect layer. Each successful SQL page, including an empty
        page, establishes backend health before another outage budget starts.
        """
        from ksadk.sessions.resilience import is_transient_session_backend_failure

        cursor = int(after_seq or 0)
        loop = asyncio.get_running_loop()
        while True:
            deadline = loop.time() + session_db_budget().event_observe_recovery_seconds
            delay = 0.2
            while True:
                try:
                    async with asyncio.timeout(max(0.001, deadline - loop.time())):
                        envelopes = await self._log.read_subscription_page(session_id, cursor)
                    break
                except Exception as exc:
                    remaining = deadline - loop.time()
                    if remaining <= 0 or not is_transient_session_backend_failure(exc):
                        raise
                    logging.getLogger(__name__).warning(
                        "Retrying admitted A2A event read after %s at cursor=%d",
                        type(exc).__name__, cursor,
                    )
                    await asyncio.sleep(min(delay, remaining))
                    delay = min(5.0, delay * 2)
            for envelope in envelopes:
                if envelope.session_id != session_id:
                    raise PermissionError("Kernel event store returned another session")
                if envelope.seq <= cursor:
                    continue
                cursor = envelope.seq
                yield envelope
            if not envelopes:
                await asyncio.sleep(poll_interval)


__all__ = [
    "PostgresAgentKernelStore",
    "PostgresFencedSessionEventStore",
    "PostgresKernelEventLog",
    "PostgresNonceStore",
    "SCHEMA_PATH",
    "NONCE_RETENTION_SECONDS",
]
