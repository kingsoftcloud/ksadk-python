"""Local persistent session backend for embedded KSADK runtimes."""

from __future__ import annotations

import asyncio
import json
import os
import sqlite3
import threading
import time
from collections.abc import AsyncIterator, Iterator
from contextlib import closing, contextmanager
from pathlib import Path
from typing import Optional

from ksadk.sessions._local_service_sync import _LocalServiceSyncMixin
from ksadk.sessions._local_tables import (
    DEFAULT_SESSION_DB_NAME,
    KSADK_EVENTS_TABLE,
    KSADK_SESSIONS_TABLE,
    KSADK_STATES_TABLE,
    LEGACY_EVENTS_TABLE,
    LEGACY_SESSIONS_TABLE,
    LEGACY_STATES_TABLE,
    tool_receipts_table,
)
from ksadk.sessions.base import (
    CANONICAL_EVENT_STORAGE_CAPABILITIES,
    BaseSessionService,
    CheckpointEventQuery,
    Session,
    SessionEvent,
    SessionEventQuery,
    SessionState,
    ToolReceiptClaim,
)
from ksadk.sessions.db_budget import session_db_budget
from ksadk.sessions.errors import (
    CheckpointLookupTimeout,
    HistoryProjectionBudgetExceeded,
    SessionBackendUnavailable,
)
from ksadk.sessions.history_state import history_state_sql
from ksadk.sessions.history_tool_refs import sqlite_tool_facts_sql, with_tool_ref


def resolve_local_session_dir(project_dir: Optional[str] = None) -> Path:
    configured = (os.getenv("AGENTENGINE_UI_DIR") or "").strip()
    if configured:
        return Path(configured).expanduser().resolve()

    root = Path(project_dir or os.getenv("KSADK_PROJECT_DIR") or os.getcwd()).resolve()
    return root / ".agentengine" / "ui"


def resolve_local_session_path(project_dir: Optional[str] = None) -> Path:
    configured_ui_dir = (os.getenv("AGENTENGINE_UI_DIR") or "").strip()
    if configured_ui_dir:
        return Path(configured_ui_dir).expanduser().resolve() / DEFAULT_SESSION_DB_NAME

    explicit_path = (os.getenv("KSADK_STM_PATH") or os.getenv("KSADK_STM_DB_PATH") or "").strip()
    if explicit_path:
        return Path(explicit_path).expanduser().resolve()

    return resolve_local_session_dir(project_dir) / DEFAULT_SESSION_DB_NAME


class LocalSessionService(_LocalServiceSyncMixin, BaseSessionService):
    storage_capabilities = CANONICAL_EVENT_STORAGE_CAPABILITIES

    def _resume_related_pages_sync(
        self, session_id: str, page_size: int,
        cancelled: threading.Event,
        active_connection: list[sqlite3.Connection | None],
        expected_session: Session | None,
    ) -> list[list[SessionEvent]]:
        pages: list[list[SessionEvent]] = []
        event_types = ("run_checkpoint", "run_resume", "runtime_resume", "continuation.created", "continuation.resumed")
        with self._connection() as connection:
            active_connection[0] = connection
            budget = session_db_budget()
            deadline = time.monotonic() + budget.write_operation_seconds
            # SQLite interrupt() cannot stop a busy-lock wait. Keep each wait
            # shorter than the cancellation cleanup window.
            busy_ms = max(1, int(1000 * min(
                budget.lock_seconds, budget.cleanup_seconds,
                max(0.001, deadline - time.monotonic()),
            )))
            connection.execute(f"PRAGMA busy_timeout = {busy_ms}")
            connection.set_progress_handler(
                lambda: int(cancelled.is_set() or time.monotonic() >= deadline), 1000
            )
            try:
                connection.execute("BEGIN")
            except sqlite3.OperationalError as exc:
                if "locked" in str(exc).lower() or "interrupted" in str(exc).lower():
                    raise CheckpointLookupTimeout("Checkpoint lookup deadline exceeded") from exc
                raise
            if expected_session is not None:
                from ksadk.sessions.errors import HistoryReloadRequired

                owner = connection.execute(
                    f"SELECT agent_id,user_id,created_at FROM {KSADK_SESSIONS_TABLE} WHERE id=?",
                    (session_id,),
                ).fetchone()
                if (owner is None or owner["agent_id"] != expected_session.agent_id
                        or owner["user_id"] != expected_session.user_id
                        or float(owner["created_at"]) != expected_session.created_at):
                    raise HistoryReloadRequired("Checkpoint session changed during lookup")
            upper = int(connection.execute(
                f"SELECT COALESCE(MAX(seq_id),0) FROM {KSADK_EVENTS_TABLE} WHERE session_id=?",
                (session_id,),
            ).fetchone()[0])
            count = int(connection.execute(
                f"SELECT COUNT(*) FROM {KSADK_EVENTS_TABLE} WHERE session_id=? "
                "AND event_type IN (?,?,?,?,?) AND seq_id<=?",
                (session_id, *event_types, upper),
            ).fetchone()[0])
            if count > 8192:
                raise HistoryProjectionBudgetExceeded(
                    "Checkpoint lookup exceeds 8192 related events"
                )
            cursor = 0
            used = 0
            while True:
                if cancelled.is_set() or time.monotonic() >= deadline:
                    raise CheckpointLookupTimeout("Checkpoint lookup deadline exceeded")
                candidate = (
                    f"FROM {KSADK_EVENTS_TABLE} WHERE session_id=? "
                    "AND event_type IN (?,?,?,?,?) AND seq_id>? AND seq_id<=? "
                    "ORDER BY seq_id,id LIMIT ?"
                )
                params = (session_id, *event_types, cursor, upper, page_size)
                size = int(connection.execute(
                    "SELECT COALESCE(SUM(LENGTH(CAST(content_json AS BLOB))+"
                    "LENGTH(CAST(state_delta_json AS BLOB))+"
                    "LENGTH(CAST(metadata_json AS BLOB))+"
                    "LENGTH(CAST(json_quote(id) AS BLOB))+"
                    "LENGTH(CAST(json_quote(session_id) AS BLOB))+"
                    "LENGTH(CAST(json_quote(author) AS BLOB))+"
                    "LENGTH(CAST(json_quote(event_type) AS BLOB))+"
                    "LENGTH(CAST(json_quote(invocation_id) AS BLOB))+256),0) "
                    "FROM (SELECT id,session_id,author,event_type,invocation_id,"
                    "content_json,state_delta_json,metadata_json "
                    + candidate + ")", params,
                ).fetchone()[0])
                if used + size > 16 * 1024 * 1024:
                    raise HistoryProjectionBudgetExceeded(
                        "Checkpoint lookup exceeds 16 MiB of related events"
                    )
                rows = connection.execute(
                    "SELECT id,session_id,author,event_type,content_json,timestamp,"
                    "state_delta_json,seq_id,invocation_id,metadata_json "
                    + candidate, params,
                ).fetchall()
                if not rows:
                    break
                pages.append([self._event_from_query_row(row) for row in rows])
                used += size
                cursor = int(rows[-1]["seq_id"])
                if len(rows) < page_size:
                    break
        active_connection[0] = None
        return pages

    async def iter_resume_related_event_pages(
        self, session_id: str, *, page_size: int = 256,
        expected_session: Session | None = None,
    ) -> AsyncIterator[list[SessionEvent]]:
        async with self._lock:
            cancelled = threading.Event()
            active_connection: list[sqlite3.Connection | None] = [None]
            task = asyncio.create_task(asyncio.to_thread(
                self._resume_related_pages_sync, session_id, page_size,
                cancelled, active_connection, expected_session,
            ))
            try:
                pages = await asyncio.shield(task)
            except sqlite3.OperationalError as exc:
                if "locked" in str(exc).lower() or "interrupted" in str(exc).lower():
                    raise CheckpointLookupTimeout("Checkpoint lookup deadline exceeded") from exc
                raise
            except asyncio.CancelledError:
                cancelled.set()
                if active_connection[0] is not None:
                    try:
                        active_connection[0].interrupt()
                    except sqlite3.ProgrammingError:
                        pass  # Worker closed its connection during cancellation.
                # Join the interrupted SQLite worker before releasing _lock.
                try:
                    await asyncio.wait_for(asyncio.shield(task), timeout=1.0)
                except (Exception, asyncio.CancelledError):
                    pass
                if not task.done():
                    task.add_done_callback(
                        lambda done: done.exception() if not done.cancelled() else None
                    )
                raise
        for page in pages:
            yield page

    async def get_session_ids_by_ids(
        self, session_ids: list[str], agent_id: str | None = None
    ) -> list[str]:
        async with self._lock:
            return await asyncio.to_thread(
                self._get_session_ids_by_ids_sync, session_ids, agent_id
            )

    async def list_session_ids(self, agent_id: str | None = None) -> list[str]:
        async with self._lock:
            return await asyncio.to_thread(self._list_session_ids_sync, agent_id)

    def __init__(self, db_path: Optional[Path] = None, *, project_dir: Optional[str] = None):
        self.db_path = (
            Path(db_path).expanduser().resolve()
            if db_path is not None
            else resolve_local_session_path(project_dir)
        )
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = asyncio.Lock()
        self._checkpoint_scan_lock = asyncio.Lock()
        self._checkpoint_snapshot_by_task: dict[asyncio.Task[object], int] = {}
        self._ensure_schema()

    async def create_session(
        self,
        agent_id: str,
        user_id: str,
        session_id: Optional[str] = None,
    ) -> Session:
        async with self._lock:
            return await asyncio.to_thread(self._create_session_sync, agent_id, user_id, session_id)

    async def get_session(self, session_id: str) -> Optional[Session]:
        async with self._lock:
            return await asyncio.to_thread(self._get_session_sync, session_id)

    async def get_adk_session_snapshot(
        self, session_id: str, expected_session: Session | None = None
    ) -> Optional[Session]:
        def read() -> Optional[Session]:
            with self._connection() as connection:
                connection.execute("BEGIN")
                session = self._get_session_sync(session_id, connection=connection)
                if expected_session is not None and (
                    session is None or session.agent_id != expected_session.agent_id
                    or session.user_id != expected_session.user_id
                    or session.created_at != expected_session.created_at
                ):
                    from ksadk.sessions.errors import HistoryReloadRequired

                    raise HistoryReloadRequired("Session changed during legacy read")
                return session

        async with self._lock:
            return await asyncio.to_thread(read)

    async def get_session_metadata(self, session_id: str) -> Optional[Session]:
        async with self._lock:
            return await asyncio.to_thread(
                self._get_session_sync,
                session_id,
                include_events=False,
            )

    async def get_session_header(self, session_id: str) -> Optional[Session]:
        def read_header() -> Optional[Session]:
            with self._connection() as connection:
                row = connection.execute(
                    f"SELECT id,agent_id,user_id,title,title_source,summary,"
                    f"first_prompt,last_prompt,created_at,updated_at,version "
                    f"FROM {KSADK_SESSIONS_TABLE} WHERE id=?",
                    (session_id,),
                ).fetchone()
            if row is None:
                return None
            return Session(
                id=row["id"], agent_id=row["agent_id"], user_id=row["user_id"],
                title=row["title"], title_source=row["title_source"],
                summary=row["summary"], first_prompt=row["first_prompt"],
                last_prompt=row["last_prompt"], created_at=row["created_at"],
                updated_at=row["updated_at"], version=row["version"],
            )

        async with self._lock:
            return await asyncio.to_thread(read_header)

    async def ensure_session_header(
        self, agent_id: str, user_id: str, session_id: str
    ) -> Session:
        def ensure() -> Session:
            now = time.time()
            with self._connection() as connection:
                inserted = connection.execute(
                    f"INSERT OR IGNORE INTO {KSADK_SESSIONS_TABLE} ("
                    "id,agent_id,user_id,title,title_source,summary,first_prompt,"
                    "last_prompt,state_json,created_at,updated_at,version) "
                    "VALUES (?,?,?,'','','','','','{}',?,?,0)",
                    (session_id, agent_id, user_id, now, now),
                ).rowcount
                row = connection.execute(
                    f"SELECT id,agent_id,user_id,title,title_source,summary,"
                    f"first_prompt,last_prompt,created_at,updated_at,version "
                    f"FROM {KSADK_SESSIONS_TABLE} WHERE id=?",
                    (session_id,),
                ).fetchone()
                if row is None:
                    raise RuntimeError("Canonical AG-UI session creation was not visible")
                if inserted:
                    connection.execute(
                        f"INSERT OR IGNORE INTO {KSADK_STATES_TABLE} ("
                        "scope,agent_id,user_id,session_id,state_json,version,updated_at) "
                        "VALUES ('session',?,?,?,'{}',0,?)",
                        (row["agent_id"], row["user_id"], session_id, now),
                    )
            return Session(
                id=row["id"], agent_id=row["agent_id"], user_id=row["user_id"],
                title=row["title"], title_source=row["title_source"],
                summary=row["summary"], first_prompt=row["first_prompt"],
                last_prompt=row["last_prompt"], created_at=row["created_at"],
                updated_at=row["updated_at"], version=row["version"],
            )

        async with self._lock:
            return await asyncio.to_thread(ensure)

    async def get_session_summary_events(self, session_id: str) -> list[SessionEvent]:
        async with self._lock:
            return await asyncio.to_thread(self._get_session_summary_events_sync, session_id)

    async def list_sessions(
        self,
        agent_id: str,
        user_id: Optional[str] = None,
        offset: Optional[int] = None,
        limit: Optional[int] = None,
    ) -> list[Session]:
        async with self._lock:
            return await asyncio.to_thread(
                self._list_sessions_sync,
                agent_id,
                user_id,
                offset,
                limit,
            )

    async def count_sessions(
        self,
        agent_id: str,
        user_id: Optional[str] = None,
    ) -> int:
        async with self._lock:
            return await asyncio.to_thread(self._count_sessions_sync, agent_id, user_id)

    async def delete_session(self, session_id: str) -> bool:
        async with self._lock:
            return await asyncio.to_thread(self._delete_session_sync, session_id)

    async def update_session_metadata(
        self,
        session_id: str,
        *,
        title: Optional[str] = None,
        title_source: Optional[str] = None,
        summary: Optional[str] = None,
        first_prompt: Optional[str] = None,
        last_prompt: Optional[str] = None,
    ) -> Session:
        async with self._lock:
            return await asyncio.to_thread(
                self._update_session_metadata_sync,
                session_id,
                title,
                title_source,
                summary,
                first_prompt,
                last_prompt,
            )

    async def append_event(self, session_id: str, event: SessionEvent) -> SessionEvent:
        async with self._lock:
            return await asyncio.to_thread(self._append_event_sync, session_id, event)

    async def append_event_if_session_matches(
        self, session_id: str, event: SessionEvent, expected_session: Session
    ) -> SessionEvent:
        async with self._lock:
            return await asyncio.to_thread(
                self._append_event_sync, session_id, event, expected_session
            )

    async def claim_tool_receipt(self, session_id: str, **kwargs) -> ToolReceiptClaim:
        async with self._lock:
            return await asyncio.to_thread(
                self._claim_tool_receipt_sync, session_id, **kwargs
            )

    async def settle_tool_receipt(self, session_id: str, **kwargs) -> ToolReceiptClaim:
        async with self._lock:
            return await asyncio.to_thread(
                self._settle_tool_receipt_sync, session_id, **kwargs
            )

    async def get_tool_receipt_claim(
        self, session_id: str, *, idempotency_key: str
    ) -> ToolReceiptClaim | None:
        async with self._lock:
            return await asyncio.to_thread(
                self._get_tool_receipt_claim_sync,
                session_id,
                idempotency_key=idempotency_key,
            )

    async def get_event_by_id(self, session_id: str, event_id: str) -> Optional[SessionEvent]:
        async with self._lock:
            return await asyncio.to_thread(self._get_event_by_id_sync, session_id, event_id)

    async def get_event_by_id_if_session_matches(
        self, session_id: str, event_id: str, expected_session: Session
    ) -> Optional[SessionEvent]:
        def read() -> Optional[SessionEvent]:
            with self._connection() as connection:
                connection.execute("BEGIN")
                owner = connection.execute(
                    f"SELECT agent_id,user_id,created_at FROM {KSADK_SESSIONS_TABLE} "
                    "WHERE id=?", (session_id,),
                ).fetchone()
                if (owner is None or owner["agent_id"] != expected_session.agent_id
                        or owner["user_id"] != expected_session.user_id
                        or float(owner["created_at"]) != expected_session.created_at):
                    from ksadk.sessions.errors import HistoryReloadRequired

                    raise HistoryReloadRequired("Session changed during legacy import")
                row = connection.execute(
                    f"SELECT id,session_id,author,event_type,content_json,timestamp,"
                    f"state_delta_json,seq_id,invocation_id,metadata_json "
                    f"FROM {KSADK_EVENTS_TABLE} WHERE session_id=? AND id=?",
                    (session_id, event_id),
                ).fetchone()
                return self._event_from_query_row(row) if row is not None else None

        async with self._lock:
            return await asyncio.to_thread(read)

    async def get_events_by_invocation_id(
        self,
        session_id: str,
        invocation_id: str,
        *,
        after_seq_id: Optional[int] = None,
        before_seq_id: Optional[int] = None,
    ) -> list[SessionEvent]:
        async with self._lock:
            return await asyncio.to_thread(
                self._get_events_by_invocation_id_sync,
                session_id,
                invocation_id,
                after_seq_id,
                before_seq_id,
            )

    async def get_events(
        self,
        session_id: str,
        offset: Optional[int] = None,
        limit: Optional[int] = None,
        after_seq_id: Optional[int] = None,
        before_seq_id: Optional[int] = None,
    ) -> list[SessionEvent]:
        async with self._lock:
            return await asyncio.to_thread(
                self._get_events_sync,
                session_id,
                offset,
                limit,
                after_seq_id,
                before_seq_id,
            )

    async def count_events(
        self,
        session_id: str,
        after_seq_id: Optional[int] = None,
        before_seq_id: Optional[int] = None,
    ) -> int:
        async with self._lock:
            return await asyncio.to_thread(
                self._count_events_sync,
                session_id,
                after_seq_id,
                before_seq_id,
            )

    async def get_sessions_by_ids(self, session_ids: list[str]) -> list[Session]:
        async with self._lock:
            return await asyncio.to_thread(self._get_sessions_by_ids_sync, session_ids)

    async def list_session_metadata(
        self, agent_id: Optional[str] = None, user_id: Optional[str] = None
    ) -> list[Session]:
        async with self._lock:
            return await asyncio.to_thread(self._list_session_metadata_sync, agent_id, user_id)

    async def query_events(self, query: SessionEventQuery) -> list[SessionEvent]:
        async with self._lock:
            return await asyncio.to_thread(self._query_events_sync, query, False)

    async def get_history_item_manifest_window(self, query: SessionEventQuery, *, byte_limit: int):
        def read():
            session_id, = query.session_ids or ()
            direction = "ASC" if query.from_start else "DESC"
            with self._connection() as connection:
                cursor = connection.execute(f"""
                    WITH selected AS (
                        SELECT * FROM {KSADK_EVENTS_TABLE}
                        WHERE session_id=? AND seq_id>? AND seq_id<?
                        ORDER BY seq_id {direction} LIMIT ?
                    ), classified AS (
                        SELECT *, {history_state_sql(postgres=False)} AS state_content
                        FROM selected LIMIT -1 OFFSET 0
                    ), candidates AS (
                        SELECT *, length(CAST(coalesce(state_content,content_json) AS BLOB)) +
                               CASE WHEN state_content IS NULL THEN length(CAST(metadata_json AS BLOB))
                                    ELSE 2 END + 1024 > ? AS deferred FROM classified
                    )
                    SELECT id,session_id,author,event_type,timestamp,seq_id,invocation_id,deferred,
                           CASE WHEN deferred THEN {sqlite_tool_facts_sql()} END AS tool_facts,
                           CASE WHEN NOT deferred THEN coalesce(state_content,content_json) END AS content_json,
                           CASE WHEN NOT deferred AND state_content IS NULL THEN metadata_json END AS metadata_json,
                           NULL AS state_delta_json
                    FROM candidates ORDER BY seq_id {direction}
                """, (session_id, query.after_seq_id or 0,
                      query.before_seq_id or 2**63 - 1, query.limit, byte_limit))
                result = []
                used = 0
                for row in cursor:
                    size = sum(len((row[key] or "").encode()) for key in
                               ("content_json", "metadata_json")) + 1024
                    if result and used + size > byte_limit:
                        break
                    event = self._event_from_query_row(row)
                    if row["tool_facts"]:
                        event = with_tool_ref(event, json.loads(row["tool_facts"]))
                    result.append((event, bool(row["deferred"])))
                    used += size
            return result if query.from_start else result[::-1]

        async with self._lock:
            return await asyncio.to_thread(read)

    async def get_history_item_content(self, session_id: str, seq_id: int, offset: int, limit: int):
        def read():
            with self._connection() as connection:
                row = connection.execute(f"""
                    SELECT substr('[' || content_json || ',' || metadata_json || ']', ?, ?)
                    FROM {KSADK_EVENTS_TABLE} WHERE session_id=? AND seq_id=?
                """, (offset + 1, limit + 1, session_id, seq_id)).fetchone()
                if row is None:
                    return None
                chunk = row[0]
                return chunk[:limit], offset + limit if len(chunk) > limit else None

        async with self._lock:
            return await asyncio.to_thread(read)

    async def get_max_seq_id(self, session_id: str) -> int:
        def read():
            with self._connection() as connection:
                return connection.execute(
                    f"SELECT COALESCE(MAX(seq_id), 0) FROM {KSADK_EVENTS_TABLE} WHERE session_id=?",
                    (session_id,),
                ).fetchone()[0]

        async with self._lock:
            return await asyncio.to_thread(read)

    async def has_events(self, session_id: str, *, after_seq_id=None, before_seq_id=None) -> bool:
        def read():
            with self._connection() as connection:
                return connection.execute(
                    f"SELECT 1 FROM {KSADK_EVENTS_TABLE} WHERE session_id=? "
                    "AND seq_id>? AND seq_id<? LIMIT 1",
                    (session_id, after_seq_id or 0,
                     before_seq_id if before_seq_id is not None else 2**63 - 1),
                ).fetchone() is not None

        async with self._lock:
            return await asyncio.to_thread(read)

    async def count_event_query(self, query: SessionEventQuery) -> int:
        async with self._lock:
            return int(await asyncio.to_thread(self._query_events_sync, query, True))

    async def get_checkpoint_lookup_stats(
        self, session_id: str, run_id: str, checkpoint_id: str
    ) -> dict[str, object]:
        async with self._lock:
            return await asyncio.to_thread(
                self._checkpoint_lookup_stats_sync, session_id, run_id, checkpoint_id
            )

    async def scan_checkpoint_events(
        self, query: CheckpointEventQuery
    ) -> list[SessionEvent]:
        if query.limit < 1 or query.limit > 50:
            raise ValueError("checkpoint scan limit must be between 1 and 50")
        async with self._lock:
            return await asyncio.to_thread(self._scan_checkpoint_events_sync, query)

    async def iter_checkpoint_event_chunks(
        self, query: CheckpointEventQuery
    ) -> AsyncIterator[list[SessionEvent]]:
        if query.limit < 1 or query.limit > 50:
            raise ValueError("checkpoint scan limit must be between 1 and 50")
        async with self._checkpoint_scan_lock:
            async with self._lock:
                snapshot_rowid = await asyncio.to_thread(self._checkpoint_max_rowid_sync)
            task = asyncio.current_task()
            if task is not None:
                self._checkpoint_snapshot_by_task[task] = snapshot_rowid
            offset = query.offset
            try:
                while True:
                    async with self._lock:
                        batch = await asyncio.to_thread(
                            self._scan_checkpoint_events_sync,
                            CheckpointEventQuery(**{**query.__dict__, "offset": offset}),
                            snapshot_rowid,
                        )
                    if not batch:
                        break
                    yield batch
                    offset += len(batch)
                    if len(batch) < query.limit:
                        break
            finally:
                if task is not None:
                    self._checkpoint_snapshot_by_task.pop(task, None)

    async def get_checkpoint_stats(
        self, keys: list[tuple[str, str, str]]
    ) -> dict[str, object]:
        if len(keys) > 50:
            raise ValueError("checkpoint stats batch cannot exceed 50 keys")
        async with self._lock:
            task = asyncio.current_task()
            snapshot_rowid = (
                self._checkpoint_snapshot_by_task.get(task) if task is not None else None
            )
            return await asyncio.to_thread(
                self._get_checkpoint_stats_sync, keys, snapshot_rowid
            )

    async def get_events_for_agent(
        self,
        agent_id: str,
        user_id: Optional[str] = None,
        offset: Optional[int] = None,
        limit: Optional[int] = None,
    ) -> list[SessionEvent]:
        async with self._lock:
            return await asyncio.to_thread(
                self._get_events_for_agent_sync,
                agent_id,
                user_id,
                offset,
                limit,
            )

    async def count_events_for_agent(
        self,
        agent_id: str,
        user_id: Optional[str] = None,
    ) -> int:
        async with self._lock:
            return await asyncio.to_thread(
                self._count_events_for_agent_sync,
                agent_id,
                user_id,
            )

    def _get_events_for_agent_sync(
        self,
        agent_id: str,
        user_id: Optional[str],
        offset: Optional[int],
        limit: Optional[int],
    ) -> list[SessionEvent]:
        columns = (
            "e.id, e.session_id, e.author, e.event_type, e.content_json, e.timestamp, "
            "e.state_delta_json, e.seq_id, e.invocation_id, e.metadata_json"
        )
        user_clause = "AND s.user_id = ?" if user_id is not None else ""
        from_clause = (
            f"FROM {KSADK_EVENTS_TABLE} e "
            f"JOIN {KSADK_SESSIONS_TABLE} s ON s.id = e.session_id "
            f"WHERE s.agent_id = ? {user_clause}"
        )
        base_params: list[object] = [agent_id]
        if user_id is not None:
            base_params.append(user_id)
        with self._connection() as connection:
            if limit is not None or offset is not None:
                # 与 get_events 一致的"最新 N 条"尾部语义：先 DESC 取窗口再 ASC 重排
                query = f"""
                    SELECT id, session_id, author, event_type, content_json, timestamp,
                           state_delta_json, seq_id, invocation_id, metadata_json
                    FROM (
                        SELECT {columns}
                        {from_clause}
                        ORDER BY e.timestamp DESC, e.seq_id DESC, e.id DESC
                        LIMIT ? OFFSET ?
                    )
                    ORDER BY timestamp ASC, seq_id ASC, id ASC
                """
                params = [*base_params, limit if limit is not None else -1, offset or 0]
            else:
                query = f"""
                    SELECT {columns}
                    {from_clause}
                    ORDER BY e.timestamp ASC, e.seq_id ASC, e.id ASC
                """
                params = base_params
            rows = connection.execute(query, params).fetchall()
            return [
                SessionEvent(
                    id=row["id"],
                    session_id=row["session_id"],
                    author=row["author"],
                    event_type=row["event_type"],
                    content=json.loads(row["content_json"] or "{}"),
                    timestamp=row["timestamp"],
                    state_delta=json.loads(row["state_delta_json"] or "{}"),
                    seq_id=row["seq_id"],
                    invocation_id=row["invocation_id"],
                    metadata=json.loads(row["metadata_json"] or "{}"),
                )
                for row in rows
            ]

    def _count_events_for_agent_sync(
        self,
        agent_id: str,
        user_id: Optional[str],
    ) -> int:
        user_clause = "AND s.user_id = ?" if user_id is not None else ""
        params: list[object] = [agent_id]
        if user_id is not None:
            params.append(user_id)
        with self._connection() as connection:
            row = connection.execute(
                f"""
                SELECT COUNT(*) AS total
                FROM {KSADK_EVENTS_TABLE} e
                JOIN {KSADK_SESSIONS_TABLE} s ON s.id = e.session_id
                WHERE s.agent_id = ? {user_clause}
                """,
                params,
            ).fetchone()
            return int(row["total"] if row else 0)

    async def get_state(
        self,
        agent_id: str,
        user_id: Optional[str],
        session_id: Optional[str],
        scope: str = "session",
    ) -> Optional[SessionState]:
        async with self._lock:
            return await asyncio.to_thread(
                self._get_state_sync,
                agent_id,
                user_id,
                session_id,
                scope,
            )

    async def update_state(
        self,
        *,
        agent_id: str,
        user_id: Optional[str],
        session_id: Optional[str],
        scope: str,
        state_delta: dict,
    ) -> SessionState:
        async with self._lock:
            return await asyncio.to_thread(
                self._update_state_sync,
                agent_id,
                user_id,
                session_id,
                scope,
                state_delta,
            )

    async def aclose(self) -> None:
        return None

    def _connect(self) -> sqlite3.Connection:
        connection = sqlite3.connect(str(self.db_path))
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys = ON")
        return connection

    @contextmanager
    def _connection(self) -> Iterator[sqlite3.Connection]:
        with closing(self._connect()) as connection:
            with connection:
                yield connection

    @staticmethod
    def _table_exists(connection: sqlite3.Connection, table_name: str) -> bool:
        row = connection.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?",
            (table_name,),
        ).fetchone()
        return row is not None

    @classmethod
    def _table_columns(cls, connection: sqlite3.Connection, table_name: str) -> set[str]:
        if not cls._table_exists(connection, table_name):
            return set()
        rows = connection.execute(f"PRAGMA table_info({table_name})").fetchall()
        return {str(row["name"]) for row in rows}

    @staticmethod
    def _ensure_columns(
        connection: sqlite3.Connection,
        table_name: str,
        required_columns: dict[str, str],
    ) -> None:
        existing_columns = {
            str(row["name"])
            for row in connection.execute(f"PRAGMA table_info({table_name})").fetchall()
        }
        for column_name, ddl in required_columns.items():
            if column_name not in existing_columns:
                connection.execute(f"ALTER TABLE {table_name} ADD COLUMN {column_name} {ddl}")

    def _migrate_legacy_schema(self, connection: sqlite3.Connection) -> None:
        legacy_session_columns = self._table_columns(connection, LEGACY_SESSIONS_TABLE)
        if (
            legacy_session_columns
            and not self._table_exists(connection, KSADK_SESSIONS_TABLE)
            and "agent_id" in legacy_session_columns
            and "app_name" not in legacy_session_columns
        ):
            connection.execute(
                f"ALTER TABLE {LEGACY_SESSIONS_TABLE} RENAME TO {KSADK_SESSIONS_TABLE}"
            )

        legacy_event_columns = self._table_columns(connection, LEGACY_EVENTS_TABLE)
        if (
            legacy_event_columns
            and not self._table_exists(connection, KSADK_EVENTS_TABLE)
            and {"session_id", "author", "event_type"}.issubset(legacy_event_columns)
        ):
            connection.execute(f"ALTER TABLE {LEGACY_EVENTS_TABLE} RENAME TO {KSADK_EVENTS_TABLE}")

        legacy_state_columns = self._table_columns(connection, LEGACY_STATES_TABLE)
        if (
            legacy_state_columns
            and not self._table_exists(connection, KSADK_STATES_TABLE)
            and {"scope", "agent_id", "state_json"}.issubset(legacy_state_columns)
        ):
            connection.execute(f"ALTER TABLE {LEGACY_STATES_TABLE} RENAME TO {KSADK_STATES_TABLE}")

    @staticmethod
    def _ensure_event_seq_unique_index(connection: sqlite3.Connection) -> None:
        index_name = "idx_ksadk_events_session_seq"
        existing = next(
            (
                row
                for row in connection.execute(
                    f"PRAGMA index_list('{KSADK_EVENTS_TABLE}')"
                ).fetchall()
                if str(row[1]) == index_name
            ),
            None,
        )
        if existing is not None and not bool(existing[2]):
            # ``CREATE UNIQUE INDEX IF NOT EXISTS`` does not upgrade the old
            # ordinary index with the same name.  Replace it explicitly so
            # reopened pre-v2 databases gain the durable cursor invariant.
            connection.execute(f"DROP INDEX {index_name}")
        connection.execute(
            f"CREATE UNIQUE INDEX IF NOT EXISTS {index_name} "
            f"ON {KSADK_EVENTS_TABLE} (session_id, seq_id)"
        )

    def _ensure_schema(self) -> None:
        with self._connection() as connection:
            self._migrate_legacy_schema(connection)
            connection.executescript(f"""
                CREATE TABLE IF NOT EXISTS {KSADK_SESSIONS_TABLE} (
                    id TEXT PRIMARY KEY,
                    agent_id TEXT NOT NULL,
                    user_id TEXT NOT NULL,
                    title TEXT NOT NULL DEFAULT '',
                    title_source TEXT NOT NULL DEFAULT '',
                    summary TEXT NOT NULL DEFAULT '',
                    first_prompt TEXT NOT NULL DEFAULT '',
                    last_prompt TEXT NOT NULL DEFAULT '',
                    state_json TEXT NOT NULL DEFAULT '{{}}',
                    created_at REAL NOT NULL,
                    updated_at REAL NOT NULL,
                    version INTEGER NOT NULL DEFAULT 0
                );

                CREATE TABLE IF NOT EXISTS {KSADK_EVENTS_TABLE} (
                    id TEXT PRIMARY KEY,
                    session_id TEXT NOT NULL,
                    author TEXT NOT NULL,
                    event_type TEXT NOT NULL,
                    content_json TEXT NOT NULL DEFAULT '{{}}',
                    timestamp REAL NOT NULL,
                    state_delta_json TEXT NOT NULL DEFAULT '{{}}',
                    seq_id INTEGER NOT NULL,
                    invocation_id TEXT,
                    metadata_json TEXT NOT NULL DEFAULT '{{}}',
                    FOREIGN KEY(session_id) REFERENCES {KSADK_SESSIONS_TABLE}(id) ON DELETE CASCADE
                );

                CREATE UNIQUE INDEX IF NOT EXISTS idx_ksadk_events_session_seq
                ON {KSADK_EVENTS_TABLE} (session_id, seq_id);

                -- 跨会话事件查询（get_events_for_agent）JOIN sessions 按
                -- s.agent_id 过滤 + ORDER BY e.timestamp；覆盖索引服务 JOIN 键
                -- s.id=e.session_id + 排序。
                CREATE INDEX IF NOT EXISTS idx_ksadk_events_session_ts
                ON {KSADK_EVENTS_TABLE} (session_id, timestamp, id);

                CREATE INDEX IF NOT EXISTS idx_ksadk_events_session_invocation_seq
                ON {KSADK_EVENTS_TABLE} (session_id, invocation_id, seq_id);

                -- ListSessions 按 agent_id 过滤 + updated_at DESC 排序。
                CREATE INDEX IF NOT EXISTS idx_ksadk_sessions_agent_updated
                ON {KSADK_SESSIONS_TABLE} (agent_id, updated_at DESC, id);

                CREATE TABLE IF NOT EXISTS {KSADK_STATES_TABLE} (
                    scope TEXT NOT NULL,
                    agent_id TEXT NOT NULL,
                    user_id TEXT NOT NULL DEFAULT '',
                    session_id TEXT NOT NULL DEFAULT '',
                    state_json TEXT NOT NULL DEFAULT '{{}}',
                    version INTEGER NOT NULL DEFAULT 0,
                    updated_at REAL NOT NULL,
                    PRIMARY KEY (scope, agent_id, user_id, session_id)
                    );

                CREATE TABLE IF NOT EXISTS {tool_receipts_table} (
                    session_id TEXT NOT NULL,
                    idempotency_key TEXT NOT NULL,
                    tool_name TEXT NOT NULL,
                    arguments_digest TEXT NOT NULL,
                    state TEXT NOT NULL CHECK (state IN ('unknown', 'completed', 'failed')),
                    claim_id TEXT NOT NULL,
                    output_json TEXT,
                    PRIMARY KEY (session_id, idempotency_key),
                    FOREIGN KEY(session_id) REFERENCES {KSADK_SESSIONS_TABLE}(id) ON DELETE CASCADE
                );
                """)
            self._validate_tool_receipt_schema(connection)
            self._ensure_columns(
                connection,
                KSADK_SESSIONS_TABLE,
                {
                    "title": "TEXT NOT NULL DEFAULT ''",
                    "title_source": "TEXT NOT NULL DEFAULT ''",
                    "summary": "TEXT NOT NULL DEFAULT ''",
                    "first_prompt": "TEXT NOT NULL DEFAULT ''",
                    "last_prompt": "TEXT NOT NULL DEFAULT ''",
                    "state_json": "TEXT NOT NULL DEFAULT '{}'",
                    "version": "INTEGER NOT NULL DEFAULT 0",
                },
            )
            self._ensure_columns(
                connection,
                KSADK_EVENTS_TABLE,
                {
                    "state_delta_json": "TEXT NOT NULL DEFAULT '{}'",
                    "invocation_id": "TEXT",
                    "metadata_json": "TEXT NOT NULL DEFAULT '{}'",
                },
            )
            self._ensure_columns(
                connection,
                KSADK_STATES_TABLE,
                {
                    "version": "INTEGER NOT NULL DEFAULT 0",
                    "updated_at": "REAL NOT NULL DEFAULT 0",
                },
            )
            self._ensure_event_seq_unique_index(connection)
            connection.commit()

    @staticmethod
    def _validate_tool_receipt_schema(connection: sqlite3.Connection) -> None:
        columns = connection.execute(
            f"PRAGMA table_info({tool_receipts_table})"
        ).fetchall()
        required = {
            "session_id",
            "idempotency_key",
            "tool_name",
            "arguments_digest",
            "state",
            "claim_id",
            "output_json",
        }
        if {str(row["name"]) for row in columns} != required:
            raise RuntimeError("tool receipt schema is incomplete")
        primary_key = [str(row["name"]) for row in columns if int(row["pk"] or 0)]
        if primary_key != ["session_id", "idempotency_key"]:
            raise RuntimeError("tool receipt schema primary key is invalid")
        foreign_keys = connection.execute(
            f"PRAGMA foreign_key_list({tool_receipts_table})"
        ).fetchall()
        if not any(
            str(row["table"]) == KSADK_SESSIONS_TABLE
            and str(row["on_delete"]).upper() == "CASCADE"
            for row in foreign_keys
        ):
            raise RuntimeError("tool receipt schema foreign key is invalid")
        schema_row = connection.execute(
            "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = ?",
            (tool_receipts_table,),
        ).fetchone()
        schema_sql = str(schema_row["sql"] if schema_row else "").lower()
        if "check" not in schema_sql or "unknown" not in schema_sql:
            raise RuntimeError("tool receipt schema state check is invalid")


def create_local_session_service(*, project_dir: Optional[str] = None) -> BaseSessionService:
    return LocalSessionService(project_dir=project_dir)


__all__ = [
    "DEFAULT_SESSION_DB_NAME",
    "KSADK_EVENTS_TABLE",
    "KSADK_SESSIONS_TABLE",
    "KSADK_STATES_TABLE",
    "LocalSessionService",
    "create_local_session_service",
    "resolve_local_session_dir",
    "resolve_local_session_path",
]
