from __future__ import annotations

import asyncio
import bisect
import copy
import json
import time
from dataclasses import replace
from operator import attrgetter
from weakref import WeakMethod, WeakValueDictionary
from typing import Any, AsyncIterator, Literal, Optional

from ksadk.ids import new_session_id
from ksadk.sessions.errors import HistoryProjectionBudgetExceeded
from ksadk.sessions._checkpoint_resume_audit import CheckpointResumeAudit
from ksadk.sessions.base import (
    CANONICAL_EVENT_STORAGE_CAPABILITIES,
    BaseSessionService,
    CheckpointEventQuery,
    Session,
    SessionEvent,
    SessionEventQuery,
    SessionState,
    ToolReceiptClaim,
    checkpoint_creation_identity,
    checkpoint_resume_identity,
    generate_id,
)
from ksadk.sessions.history_state import compact_history_state
from ksadk.sessions.history_tool_refs import tool_facts, with_tool_ref


class _CheckpointSnapshotView:
    """Compatibility view over task-scoped checkpoint snapshots."""

    def __init__(self, snapshots: dict[asyncio.Task[object], int]) -> None:
        self._snapshots = snapshots

    def get(self) -> int | None:
        task = asyncio.current_task()
        return self._snapshots.get(task) if task is not None else None


class InMemorySessionService(BaseSessionService):
    storage_capabilities = CANONICAL_EVENT_STORAGE_CAPABILITIES

    def __init__(self):
        self._sessions: dict[str, Session] = {}
        self._events_by_id: dict[str, SessionEvent] = {}
        self._events_by_invocation: dict[tuple[str, str], list[SessionEvent]] = {}
        self._states: dict[tuple[str, str, str, str], SessionState] = {}
        self._tool_receipts: dict[tuple[str, str], ToolReceiptClaim] = {}
        self._event_order: list[tuple[float, str, int, str, int, SessionEvent]] = []
        self._event_generation = 0
        self._checkpoint_snapshot_by_task: dict[asyncio.Task[object], int] = {}
        self._checkpoint_snapshot_generation = _CheckpointSnapshotView(
            self._checkpoint_snapshot_by_task
        )
        self._lock = asyncio.Lock()
        self._checkpoint_scan_lock = asyncio.Lock()
        self._kernel_session_locks: WeakValueDictionary[str, asyncio.Lock] = WeakValueDictionary()
        self._delete_listeners: set[WeakMethod] = set()

    def _kernel_session_lock(self, session_id: str) -> asyncio.Lock:
        # The lock lives as long as a Kernel write or a deletion is using it.
        return self._kernel_session_locks.setdefault(session_id, asyncio.Lock())

    def _on_session_delete(self, callback) -> None:
        # The Session service can outlive multiple ephemeral Kernel instances.
        self._delete_listeners.add(WeakMethod(callback, self._delete_listeners.discard))

    async def create_session(
        self,
        agent_id: str,
        user_id: str,
        session_id: Optional[str] = None,
    ) -> Session:
        async with self._lock:
            if session_id and session_id in self._sessions:
                return copy.deepcopy(self._sessions[session_id])

            session = Session(
                id=session_id or new_session_id(),
                agent_id=agent_id,
                user_id=user_id,
            )
            self._sessions[session.id] = session
            self._states[self._state_key("session", agent_id, user_id, session.id)] = SessionState(
                scope="session",
                agent_id=agent_id,
                user_id=user_id,
                session_id=session.id,
            )
            return copy.deepcopy(session)

    async def get_session(self, session_id: str) -> Optional[Session]:
        async with self._lock:
            session = self._sessions.get(session_id)
            return copy.deepcopy(session) if session else None

    async def get_session_event_ids(self, session_id: str) -> set[str]:
        """Recovery membership check without copying event payloads."""
        async with self._lock:
            session = self._sessions.get(session_id)
            return {event.id for event in session.events} if session else set()

    async def align_session_created_at(self, session_id: str, created_at: float) -> None:
        """Keep a clean recovery mirror on the durable session incarnation."""
        async with self._lock:
            session = self._sessions.get(session_id)
            if session is not None:
                session.created_at = created_at

    async def get_adk_session_snapshot(
        self, session_id: str, expected_session: Session | None = None
    ) -> Optional[Session]:
        async with self._lock:
            session = self._sessions.get(session_id)
            if expected_session is not None and (
                session is None or session.agent_id != expected_session.agent_id
                or session.user_id != expected_session.user_id
                or session.created_at != expected_session.created_at
            ):
                from ksadk.sessions.errors import HistoryReloadRequired

                raise HistoryReloadRequired("Session changed during legacy read")
            return copy.deepcopy(session) if session else None

    async def get_event_by_id_if_session_matches(
        self, session_id: str, event_id: str, expected_session: Session
    ) -> Optional[SessionEvent]:
        async with self._lock:
            session = self._sessions.get(session_id)
            if (session is None or session.agent_id != expected_session.agent_id
                    or session.user_id != expected_session.user_id
                    or session.created_at != expected_session.created_at):
                from ksadk.sessions.errors import HistoryReloadRequired

                raise HistoryReloadRequired("Session changed during legacy import")
            event = self._events_by_id.get(event_id)
            return copy.deepcopy(event) if event is not None and event.session_id == session_id else None

    async def get_session_metadata(self, session_id: str) -> Optional[Session]:
        async with self._lock:
            session = self._sessions.get(session_id)
            if session is None:
                return None
            return self._session_metadata(session)

    async def get_session_header(self, session_id: str) -> Optional[Session]:
        async with self._lock:
            session = self._sessions.get(session_id)
            if session is None:
                return None
            return Session(
                id=session.id, agent_id=session.agent_id, user_id=session.user_id,
                created_at=session.created_at, updated_at=session.updated_at,
                version=session.version,
            )

    async def ensure_session_header(
        self, agent_id: str, user_id: str, session_id: str
    ) -> Session:
        async with self._lock:
            session = self._sessions.get(session_id)
            if session is None:
                session = Session(id=session_id, agent_id=agent_id, user_id=user_id)
                self._sessions[session_id] = session
                self._states[self._state_key("session", agent_id, user_id, session_id)] = (
                    SessionState(scope="session", agent_id=agent_id,
                                 user_id=user_id, session_id=session_id)
                )
            return Session(
                id=session.id, agent_id=session.agent_id, user_id=session.user_id,
                created_at=session.created_at, updated_at=session.updated_at,
                version=session.version,
            )

    async def get_session_summary_events(self, session_id: str) -> list[SessionEvent]:
        """Copy prompt endpoints and the exact active/latest invocation fact."""
        from ksadk.conversations.run_status import RUN_STATUS_ACTIVE, RUN_STATUS_TERMINAL

        canonical_status = {
            "run.started": "in_progress", "run.progress": "in_progress",
            "run.interrupted": "interrupted", "run.completed": "completed",
            "run.failed": "failed", "run.canceled": "cancelled",
        }
        lifecycle_types = {"run_status", *canonical_status}

        def run_id(event: SessionEvent) -> str:
            metadata = event.metadata or {}
            return str(metadata.get("run_id") or metadata.get("invocation_id")
                       or event.invocation_id or "").strip()

        def status(event: SessionEvent) -> str:
            metadata = event.metadata or {}
            content = event.content or {}
            payload = content.get("payload")
            return str(metadata.get("status") or metadata.get("run_status")
                       or content.get("status")
                       or (payload.get("status") if isinstance(payload, dict) else "")
                       or canonical_status.get(event.event_type, "")).strip()

        async with self._lock:
            session = self._sessions.get(session_id)
            if session is None:
                return []
            events = session.events
            first = next((e for e in events if e.event_type == "user_message"), None)
            last = next((e for e in reversed(events) if e.event_type == "user_message"), None)
            latest: dict[str, SessionEvent] = {}
            for event in reversed(events):
                if event.event_type in lifecycle_types:
                    latest.setdefault(run_id(event), event)
            chosen = next((e for e in latest.values() if status(e) in RUN_STATUS_ACTIVE), None)
            if chosen is None:
                chosen = next((e for e in latest.values()
                               if status(e) not in RUN_STATUS_TERMINAL), None)
            if chosen is None:
                chosen = next(iter(latest.values()), None)
            selected = {e.id: copy.deepcopy(e) for e in (first, last) if e is not None}
            if chosen is not None:
                chosen_run_id = run_id(chosen)
                classification = next((e.metadata for e in reversed(events)
                                       if e.event_type in lifecycle_types
                                       and run_id(e) == chosen_run_id
                                       and ((e.metadata or {}).get("run_mode") not in (None, "unknown")
                                            or (e.metadata or {}).get("run_trigger") not in (None, "unknown"))), {})
                selected[chosen.id] = SessionEvent(
                    id=chosen.id, session_id=session_id, author=chosen.author,
                    event_type=chosen.event_type, timestamp=chosen.timestamp,
                    seq_id=chosen.seq_id, invocation_id=chosen_run_id,
                    content={"status": status(chosen)},
                    metadata={"run_id": chosen_run_id, "status": status(chosen),
                              "run_mode": classification.get("run_mode", "unknown"),
                              "run_trigger": classification.get("run_trigger", "unknown")},
                )
            return sorted(selected.values(), key=lambda e: e.seq_id)

    async def get_history_item_manifest_window(self, query: SessionEventQuery, *, byte_limit: int):
        session_id, = query.session_ids or ()
        async with self._lock:
            session = self._sessions.get(session_id)
            if session is None:
                return []
            events = session.events
            seq = attrgetter("seq_id")
            start = bisect.bisect_right(events, query.after_seq_id or 0, key=seq)
            end = bisect.bisect_left(events, query.before_seq_id or 2**63 - 1, key=seq)
            indices = (range(start, min(end, start + query.limit)) if query.from_start
                       else range(end - 1, max(start, end - query.limit) - 1, -1))
            result = []
            used = 0
            for idx in indices:
                event = compact_history_state(events[idx])
                size = len(json.dumps([event.content, event.metadata], ensure_ascii=False).encode())
                deferred = size > byte_limit
                inline_bytes = 1024 if deferred else size + 1024
                if result and used + inline_bytes > byte_limit:
                    break
                item = replace(event, state_delta={})
                if deferred:
                    item.content, item.metadata = {}, {}
                    item = with_tool_ref(item, tool_facts(event.event_type, event.content, event.metadata))
                result.append((copy.deepcopy(item), deferred))
                used += inline_bytes
            return result if query.from_start else result[::-1]

    async def has_events(self, session_id: str, *, after_seq_id=None, before_seq_id=None) -> bool:
        async with self._lock:
            session = self._sessions.get(session_id)
            if session is None:
                return False
            idx = bisect.bisect_right(session.events, after_seq_id or 0, key=attrgetter("seq_id"))
            return idx < len(session.events) and (
                before_seq_id is None or session.events[idx].seq_id < before_seq_id
            )

    async def get_max_seq_id(self, session_id: str) -> int:
        async with self._lock:
            session = self._sessions.get(session_id)
            return int(session.events[-1].seq_id) if session and session.events else 0

    async def list_sessions(
        self,
        agent_id: str,
        user_id: Optional[str] = None,
        offset: Optional[int] = None,
        limit: Optional[int] = None,
    ) -> list[Session]:
        async with self._lock:
            sessions = [
                self._session_metadata(session)
                for session in self._sessions.values()
                if session.agent_id == agent_id and (user_id is None or session.user_id == user_id)
            ]
            sessions.sort(
                key=lambda item: (item.updated_at, item.created_at, item.id),
                reverse=True,
            )
            start = offset or 0
            end = None if limit is None else start + limit
            return sessions[start:end]

    async def count_sessions(
        self,
        agent_id: str,
        user_id: Optional[str] = None,
    ) -> int:
        async with self._lock:
            return sum(
                1
                for session in self._sessions.values()
                if session.agent_id == agent_id and (user_id is None or session.user_id == user_id)
            )

    async def list_session_metadata(
        self, agent_id: Optional[str] = None, user_id: Optional[str] = None
    ) -> list[Session]:
        async with self._lock:
            sessions = [
                self._session_metadata(session)
                for session in self._sessions.values()
                if (agent_id is None or session.agent_id == agent_id)
                and (user_id is None or session.user_id == user_id)
            ]
            sessions.sort(key=lambda item: (item.updated_at, item.created_at), reverse=True)
            return sessions

    async def delete_session(self, session_id: str) -> bool:
        async with self._kernel_session_lock(session_id), self._checkpoint_scan_lock:
            async with self._lock:
                session = self._sessions.get(session_id)
                if not session:
                    return False
                if any(
                    key[0] == session_id and claim.state == "unknown"
                    for key, claim in self._tool_receipts.items()
                ):
                    raise ValueError("session has durable tool receipt claims")
                self._sessions.pop(session_id, None)
                for event in session.events:
                    self._events_by_id.pop(event.id, None)
                    if event.invocation_id is not None:
                        self._events_by_invocation.pop((session_id, event.invocation_id), None)
                self._event_order = [item for item in self._event_order if item[1] != session_id]
                self._states.pop(
                    self._state_key(
                        "session", session.agent_id, session.user_id, session_id
                    ),
                    None,
                )
                for key in [key for key in self._tool_receipts if key[0] == session_id]:
                    self._tool_receipts.pop(key, None)
                for listener in tuple(self._delete_listeners):
                    callback = listener()
                    if callback is not None:
                        callback(session_id)
                return True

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
            session = self._sessions.get(session_id)
            if not session:
                raise ValueError(f"Session {session_id} not found")
            if title is not None:
                session.title = title
            if title_source is not None:
                session.title_source = title_source
            if summary is not None:
                session.summary = summary
            if first_prompt is not None:
                session.first_prompt = first_prompt
            if last_prompt is not None:
                session.last_prompt = last_prompt
            session.updated_at = time.time()
            return self._session_metadata(session)

    async def append_event(self, session_id: str, event: SessionEvent) -> SessionEvent:
        return await self._append_event_with_expected(session_id, event, None)

    async def append_event_if_session_matches(
        self, session_id: str, event: SessionEvent, expected_session: Session
    ) -> SessionEvent:
        return await self._append_event_with_expected(session_id, event, expected_session)

    async def _append_event_with_expected(
        self, session_id: str, event: SessionEvent, expected_session: Session | None
    ) -> SessionEvent:
        async with self._lock:
            session = self._sessions.get(session_id)
            if not session:
                raise ValueError(f"Session {session_id} not found")
            if expected_session is not None and (
                session.agent_id != expected_session.agent_id
                or session.user_id != expected_session.user_id
                or session.created_at != expected_session.created_at
            ):
                from ksadk.sessions.errors import HistoryReloadRequired

                raise HistoryReloadRequired("Session changed during legacy import")

            # Match the durable Local/Postgres physical primary-key contract.
            # Canonical RuntimeEvent storage relies on a deterministic
            # session+event storage id so concurrent insert losers cannot
            # allocate another seq.  Auto-generated ids retain their existing
            # behavior because SessionEvent always supplies a fresh id.
            if event.id in self._events_by_id:
                raise ValueError(f"SessionEvent id {event.id!r} already exists")

            stored = copy.deepcopy(event)
            stored.session_id = session_id
            stored.bind_seq_id(len(session.events) + 1)
            if not stored.id:
                stored.id = generate_id()
            session.events.append(stored)
            self._event_generation += 1
            bisect.insort(
                self._event_order,
                (
                    stored.timestamp,
                    stored.session_id,
                    stored.seq_id,
                    stored.id,
                    self._event_generation,
                    stored,
                ),
            )
            self._events_by_id[stored.id] = stored
            if stored.invocation_id is not None:
                self._events_by_invocation.setdefault(
                    (session_id, stored.invocation_id), []
                ).append(stored)
            session.updated_at = time.time()

            if stored.state_delta:
                session.state.update(stored.state_delta)
                session.version += 1
                self._states[
                    self._state_key(
                        "session",
                        session.agent_id,
                        session.user_id,
                        session.id,
                    )
                ] = SessionState(
                    scope="session",
                    agent_id=session.agent_id,
                    user_id=session.user_id,
                    session_id=session.id,
                    state=copy.deepcopy(session.state),
                    version=session.version,
                    updated_at=session.updated_at,
                )

            return copy.deepcopy(stored)

    async def claim_tool_receipt(
        self,
        session_id: str,
        *,
        idempotency_key: str,
        tool_name: str,
        arguments_digest: str,
        claim_id: str,
    ) -> ToolReceiptClaim:
        async with self._lock:
            if session_id not in self._sessions:
                raise ValueError(f"Session {session_id} not found")
            key = (session_id, idempotency_key)
            existing = self._tool_receipts.get(key)
            if existing is not None:
                if (
                    existing.tool_name != tool_name
                    or existing.arguments_digest != arguments_digest
                ):
                    raise ValueError("tool receipt idempotency key conflict")
                if existing.state not in {"unknown", "completed", "failed"}:
                    raise ValueError("tool receipt state is invalid")
                return ToolReceiptClaim(
                    session_id=existing.session_id,
                    idempotency_key=existing.idempotency_key,
                    tool_name=existing.tool_name,
                    arguments_digest=existing.arguments_digest,
                    state=existing.state,
                    claim_id=existing.claim_id,
                    output=copy.deepcopy(existing.output),
                    acquired=False,
                )
            claim = ToolReceiptClaim(
                session_id=session_id,
                idempotency_key=idempotency_key,
                tool_name=tool_name,
                arguments_digest=arguments_digest,
                state="unknown",
                claim_id=claim_id,
                acquired=True,
            )
            self._tool_receipts[key] = claim
            return copy.deepcopy(claim)

    async def settle_tool_receipt(
        self,
        session_id: str,
        *,
        idempotency_key: str,
        tool_name: str,
        arguments_digest: str,
        claim_id: str,
        state: Literal["completed", "failed"],
        output: Any,
    ) -> ToolReceiptClaim:
        async with self._lock:
            key = (session_id, idempotency_key)
            existing = self._tool_receipts.get(key)
            if existing is None:
                raise ValueError("tool receipt claim not found")
            if (
                existing.tool_name != tool_name
                or existing.arguments_digest != arguments_digest
            ):
                raise ValueError("tool receipt idempotency key conflict")
            if existing.claim_id != claim_id:
                return copy.deepcopy(existing)
            if existing.state != "unknown":
                if existing.state != state or existing.output != output:
                    raise ValueError("tool receipt terminal result conflict")
                return copy.deepcopy(existing)
            settled = ToolReceiptClaim(
                session_id=session_id,
                idempotency_key=idempotency_key,
                tool_name=tool_name,
                arguments_digest=arguments_digest,
                state=state,
                claim_id=claim_id,
                output=copy.deepcopy(output),
                acquired=False,
            )
            self._tool_receipts[key] = settled
            return copy.deepcopy(settled)

    async def get_tool_receipt_claim(
        self, session_id: str, *, idempotency_key: str
    ) -> ToolReceiptClaim | None:
        async with self._lock:
            claim = self._tool_receipts.get((session_id, idempotency_key))
            return copy.deepcopy(claim) if claim is not None else None

    async def get_event_by_id(self, session_id: str, event_id: str) -> Optional[SessionEvent]:
        async with self._lock:
            event = self._events_by_id.get(event_id)
            if event is None or event.session_id != session_id:
                return None
            return copy.deepcopy(event)

    async def get_events_by_invocation_id(
        self,
        session_id: str,
        invocation_id: str,
        *,
        after_seq_id: Optional[int] = None,
        before_seq_id: Optional[int] = None,
    ) -> list[SessionEvent]:
        async with self._lock:
            events = list(self._events_by_invocation.get((session_id, invocation_id), ()))
            if after_seq_id is not None:
                events = [event for event in events if event.seq_id > after_seq_id]
            if before_seq_id is not None:
                events = [event for event in events if event.seq_id < before_seq_id]
            return copy.deepcopy(events)

    async def get_events(
        self,
        session_id: str,
        offset: Optional[int] = None,
        limit: Optional[int] = None,
        after_seq_id: Optional[int] = None,
        before_seq_id: Optional[int] = None,
    ) -> list[SessionEvent]:
        async with self._lock:
            session = self._sessions.get(session_id)
            if not session:
                return []
            events = list(session.events)
            if after_seq_id is not None:
                events = [event for event in events if event.seq_id > after_seq_id]
            if before_seq_id is not None:
                events = [event for event in events if event.seq_id < before_seq_id]
            end = max(len(events) - (offset or 0), 0)
            start = 0 if limit is None else max(end - limit, 0)
            sliced = events[start:end]
            return copy.deepcopy(sliced)

    async def count_events(
        self,
        session_id: str,
        after_seq_id: Optional[int] = None,
        before_seq_id: Optional[int] = None,
    ) -> int:
        async with self._lock:
            session = self._sessions.get(session_id)
            if not session:
                return 0
            if after_seq_id is None and before_seq_id is None:
                return len(session.events)
            events = list(session.events)
            if after_seq_id is not None:
                events = [event for event in events if event.seq_id > after_seq_id]
            if before_seq_id is not None:
                events = [event for event in events if event.seq_id < before_seq_id]
            return len(events)

    async def get_sessions_by_ids(self, session_ids: list[str]) -> list[Session]:
        async with self._lock:
            return [
                self._session_metadata(self._sessions[session_id])
                for session_id in session_ids
                if session_id in self._sessions
            ]

    async def get_session_ids_by_ids(
        self, session_ids: list[str], agent_id: str | None = None,
    ) -> list[str]:
        async with self._lock:
            return [sid for sid in session_ids if (session := self._sessions.get(sid))
                    is not None and (agent_id is None or session.agent_id == agent_id)]

    async def list_session_ids(
        self, agent_id: str | None = None, user_id: str | None = None,
    ) -> list[str]:
        async with self._lock:
            return [sid for sid, session in self._sessions.items()
                    if (agent_id is None or session.agent_id == agent_id)
                    and (user_id is None or session.user_id == user_id)]

    @staticmethod
    def _session_metadata(session: Session) -> Session:
        return Session(
            id=session.id, agent_id=session.agent_id, user_id=session.user_id,
            title=session.title, title_source=session.title_source,
            summary=session.summary, first_prompt=session.first_prompt,
            last_prompt=session.last_prompt, state=copy.deepcopy(session.state),
            created_at=session.created_at, updated_at=session.updated_at,
            version=session.version,
        )

    async def query_events(self, query: SessionEventQuery) -> list[SessionEvent]:
        return await self._query_events(query, count_only=False)

    async def count_event_query(self, query: SessionEventQuery) -> int:
        return int(await self._query_events(query, count_only=True))

    async def _query_events(
        self, query: SessionEventQuery, *, count_only: bool
    ) -> list[SessionEvent] | int:
        async with self._lock:
            selected_ids = (
                list(dict.fromkeys(query.session_ids))
                if query.session_ids is not None
                else list(self._sessions)
            )
            allowed_types = set(query.event_types or [])
            allowed_checkpoint_ids = set(query.checkpoint_ids or [])
            events = [
                event
                for session_id in selected_ids
                for session in [self._sessions.get(session_id)]
                if session is not None
                and (query.agent_id is None or session.agent_id == query.agent_id)
                for event in session.events
                if (query.after_seq_id is None or event.seq_id > query.after_seq_id)
                and (query.before_seq_id is None or event.seq_id < query.before_seq_id)
                and (not allowed_types or event.event_type in allowed_types)
                and (
                    not query.receipt_only or (
                        event.event_type == "tool_result"
                        and isinstance((event.metadata or {}).get("tool_receipt"), dict)
                        and bool(str((event.metadata or {}).get("tool_receipt", {}).get("tool_name")
                                     or (event.metadata or {}).get("tool_name") or "").strip())
                    )
                )
                and (query.invocation_id is None or event.invocation_id == query.invocation_id)
                and (
                    query.run_id is None
                    or str((event.metadata or {}).get("run_id") or "") == query.run_id
                    or str(((event.metadata or {}).get("tool_receipt") or {}).get("run_id") or "") == query.run_id
                    or (
                        event.event_type == "continuation.created"
                        and str(
                            ((event.content or {}).get("runtime_event") or {}).get(
                                "run_id", ""
                            )
                            or ""
                        )
                        == query.run_id
                    )
                )
                and (
                    query.checkpoint_id is None
                    or str((event.metadata or {}).get("checkpoint_id") or "")
                    == query.checkpoint_id
                    or str(((event.metadata or {}).get("tool_receipt") or {}).get("checkpoint_id") or "")
                    == query.checkpoint_id
                    or (
                        event.event_type == "continuation.created"
                        and str(
                            ((event.content or {}).get("runtime_event") or {}).get(
                                "continuation_id", ""
                            )
                            or ""
                        )
                        == query.checkpoint_id
                    )
                )
                and (
                    not allowed_checkpoint_ids
                    or str((event.metadata or {}).get("checkpoint_id") or "")
                    in allowed_checkpoint_ids
                    or (
                        event.event_type == "continuation.created"
                        and str(
                            ((event.content or {}).get("runtime_event") or {}).get(
                                "continuation_id", ""
                            )
                            or ""
                        )
                        in allowed_checkpoint_ids
                    )
                )
            ]
            if count_only:
                return len(events)
            if query.order_by_seq:
                events.sort(key=lambda event: (event.session_id, event.seq_id, event.id))
            else:
                events.sort(
                    key=lambda event: (
                        event.timestamp,
                        event.session_id,
                        event.seq_id,
                        event.id,
                    )
                )
            if query.from_start:
                return copy.deepcopy(events[query.offset : query.offset + query.limit])
            end = max(len(events) - query.offset, 0)
            return copy.deepcopy(events[max(end - query.limit, 0) : end])

    async def get_checkpoint_lookup_stats(
        self, session_id: str, run_id: str, checkpoint_id: str
    ) -> dict[str, object]:
        async with self._lock:
            session = self._sessions.get(session_id)
            candidate = None
            max_seq_id = 0
            resume_audit = CheckpointResumeAudit()
            last_resumed_at = None
            for event in session.events if session else []:
                metadata = event.metadata or {}
                if event.event_type == "run_checkpoint":
                    if str(metadata.get("run_id") or "") != run_id:
                        continue
                    max_seq_id = max(max_seq_id, int(event.seq_id or 0))
                    if str(metadata.get("checkpoint_id") or "") == checkpoint_id and (
                        candidate is None or event.seq_id > candidate.seq_id
                    ):
                        candidate = copy.deepcopy(event)
                elif (creation := checkpoint_creation_identity(event)) is not None:
                    if creation == (run_id, checkpoint_id):
                        max_seq_id = max(max_seq_id, int(event.seq_id or 0))
                        if candidate is None or event.seq_id > candidate.seq_id:
                            candidate = copy.deepcopy(event)
                else:
                    identity = checkpoint_resume_identity(event)
                    if identity is None or identity[:2] != (run_id, checkpoint_id):
                        continue
                    resume_audit.record(event, identity)
                    last_resumed_at = resume_audit["last_resumed_at"]
            return {
                "candidate": candidate,
                "max_seq_id": max_seq_id,
                "resume_count": resume_audit["resume_count"],
                "last_resumed_at": last_resumed_at,
            }

    async def scan_checkpoint_events(
        self, query: CheckpointEventQuery
    ) -> list[SessionEvent]:
        if query.limit < 1 or query.limit > 50:
            raise ValueError("checkpoint scan limit must be between 1 and 50")
        async with self._lock:
            return self._scan_checkpoint_events_locked(query)

    def _scan_checkpoint_events_locked(
        self, query: CheckpointEventQuery, snapshot_generation: int | None = None
    ) -> list[SessionEvent]:
        selected_ids = None if query.session_ids is None else set(query.session_ids)
        checkpoint_ids = set(query.checkpoint_ids or [])
        framework = str(query.framework or "").lower()
        matches: list[SessionEvent] = []
        for _, session_id, _, _, generation, event in self._event_order:
            session = self._sessions.get(session_id)
            metadata = event.metadata or {}
            if (
                session is None
                or (snapshot_generation is not None and generation > snapshot_generation)
                or event.event_type not in {"run_checkpoint", "continuation.created"}
                or (selected_ids is not None and session_id not in selected_ids)
                or (query.agent_id is not None and session.agent_id != query.agent_id)
                or (
                    event.event_type == "run_checkpoint"
                    and checkpoint_ids
                    and str(metadata.get("checkpoint_id") or "") not in checkpoint_ids
                )
                or (
                    event.event_type == "run_checkpoint"
                    and query.run_id is not None
                    and str(metadata.get("run_id") or "") != query.run_id
                )
                or (
                    event.event_type == "run_checkpoint"
                    and framework
                    and str(metadata.get("framework") or "").lower() != framework
                )
            ):
                continue
            matches.append(event)
        return copy.deepcopy(matches[query.offset : query.offset + query.limit])

    async def iter_checkpoint_event_chunks(
        self, query: CheckpointEventQuery
    ) -> AsyncIterator[list[SessionEvent]]:
        if query.limit < 1 or query.limit > 50:
            raise ValueError("checkpoint scan limit must be between 1 and 50")
        async with self._checkpoint_scan_lock:
            async with self._lock:
                snapshot_generation = self._event_generation
            task = asyncio.current_task()
            if task is not None:
                self._checkpoint_snapshot_by_task[task] = snapshot_generation
            try:
                offset = query.offset
                while True:
                    async with self._lock:
                        batch = self._scan_checkpoint_events_locked(
                            CheckpointEventQuery(**{**query.__dict__, "offset": offset}),
                            snapshot_generation,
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

    async def iter_resume_related_event_pages(
        self, session_id: str, *, page_size: int = 256,
        expected_session: Session | None = None,
    ) -> AsyncIterator[list[SessionEvent]]:
        async with self._lock:
            session = self._sessions.get(session_id)
            if expected_session is not None:
                from ksadk.sessions.errors import HistoryReloadRequired

                if (session is None or session.agent_id != expected_session.agent_id
                        or session.user_id != expected_session.user_id
                        or session.created_at != expected_session.created_at):
                    raise HistoryReloadRequired("Checkpoint session changed during lookup")
            events = session.events if session is not None else []
            fixed_length = len(events)
        index = 0
        count = 0
        size = 0
        while index < fixed_length:
            async with self._lock:
                page: list[SessionEvent] = []
                while index < fixed_length and len(page) < page_size:
                    event = events[index]
                    index += 1
                    if event.event_type not in {
                        "run_checkpoint", "run_resume", "runtime_resume", "continuation.created", "continuation.resumed"
                    }:
                        continue
                    count += 1
                    size += len(json.dumps(event.to_dict(), ensure_ascii=False).encode())
                    if count > 8192 or size > 16 * 1024 * 1024:
                        raise HistoryProjectionBudgetExceeded(
                            "Checkpoint lookup exceeds 8192 related events or 16 MiB"
                        )
                    page.append(copy.deepcopy(event))
            if page:
                yield page

    async def get_checkpoint_stats(
        self, keys: list[tuple[str, str, str]]
    ) -> dict[str, object]:
        if len(keys) > 50:
            raise ValueError("checkpoint stats batch cannot exceed 50 keys")
        unique_keys = list(dict.fromkeys(keys))
        audits = {key: CheckpointResumeAudit() for key in unique_keys}
        run_keys = {(session_id, run_id) for session_id, run_id, _ in unique_keys}
        latest_seq_ids = {key: 0 for key in run_keys}
        async with self._lock:
            task = asyncio.current_task()
            snapshot_generation = (
                self._checkpoint_snapshot_by_task.get(task) if task is not None else None
            )
            for _, session_id, _, _, generation, event in self._event_order:
                if snapshot_generation is not None and generation > snapshot_generation:
                    continue
                metadata = event.metadata or {}
                identity = checkpoint_resume_identity(event)
                creation = checkpoint_creation_identity(event)
                run_id = str(metadata.get("run_id") or "") or (
                    identity[0]
                    if identity is not None
                    else (creation[0] if creation is not None else "")
                )
                run_key = (session_id, run_id)
                if run_key not in run_keys:
                    continue
                if creation is not None:
                    latest_seq_ids[(session_id, creation[0])] = max(
                        latest_seq_ids[(session_id, creation[0])], int(event.seq_id or 0)
                    )
                if event.event_type == "run_checkpoint":
                    latest_seq_ids[run_key] = max(
                        latest_seq_ids[run_key], int(event.seq_id or 0)
                    )
                elif identity is not None:
                    key = (session_id, identity[0], identity[1])
                    if key in audits:
                        audit = audits[key]
                        audit.record(event, identity)
        return {"audits": audits, "latest_seq_ids": latest_seq_ids}

    async def get_events_for_agent(
        self,
        agent_id: str,
        user_id: Optional[str] = None,
        offset: Optional[int] = None,
        limit: Optional[int] = None,
    ) -> list[SessionEvent]:
        async with self._lock:
            merged = [
                copy.deepcopy(event)
                for session in self._sessions.values()
                if session.agent_id == agent_id and (user_id is None or session.user_id == user_id)
                for event in session.events
            ]
            merged.sort(key=lambda event: (event.timestamp, event.seq_id, event.id))
            end = max(len(merged) - (offset or 0), 0)
            start = 0 if limit is None else max(end - limit, 0)
            return merged[start:end]

    async def count_events_for_agent(
        self,
        agent_id: str,
        user_id: Optional[str] = None,
    ) -> int:
        async with self._lock:
            return sum(
                len(session.events)
                for session in self._sessions.values()
                if session.agent_id == agent_id and (user_id is None or session.user_id == user_id)
            )

    async def get_state(
        self,
        agent_id: str,
        user_id: Optional[str],
        session_id: Optional[str],
        scope: str = "session",
    ) -> Optional[SessionState]:
        async with self._lock:
            if scope == "session" and session_id:
                session = self._sessions.get(session_id)
                if session:
                    return SessionState(
                        scope="session",
                        agent_id=session.agent_id,
                        user_id=session.user_id,
                        session_id=session.id,
                        state=copy.deepcopy(session.state),
                        version=session.version,
                        updated_at=session.updated_at,
                    )
            state = self._states.get(
                self._state_key(scope, agent_id, user_id or "", session_id or "")
            )
            return copy.deepcopy(state) if state else None

    async def mirror_state_snapshot(self, state: SessionState) -> None:
        """Replace a clean durable state mirror without replaying history."""
        async with self._lock:
            snapshot = copy.deepcopy(state)
            key = self._state_key(
                snapshot.scope, snapshot.agent_id, snapshot.user_id, snapshot.session_id,
            )
            if snapshot.scope == "session" and snapshot.session_id in self._sessions:
                session = self._sessions[snapshot.session_id]
                session.state = copy.deepcopy(snapshot.state)
                session.version = snapshot.version
                session.updated_at = snapshot.updated_at
            self._states[key] = snapshot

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
            user_key = user_id or ""
            session_key = session_id or ""
            state_key = self._state_key(scope, agent_id, user_key, session_key)
            current = self._states.get(state_key)

            if scope == "session":
                session = self._sessions.get(session_key)
                if not session:
                    raise ValueError(f"Session {session_key} not found")
                session.state.update(state_delta)
                session.version += 1
                session.updated_at = time.time()
                updated = SessionState(
                    scope="session",
                    agent_id=session.agent_id,
                    user_id=session.user_id,
                    session_id=session.id,
                    state=copy.deepcopy(session.state),
                    version=session.version,
                    updated_at=session.updated_at,
                )
            else:
                next_state = copy.deepcopy(current.state) if current else {}
                next_state.update(state_delta)
                updated = SessionState(
                    scope=scope,
                    agent_id=agent_id,
                    user_id=user_key,
                    session_id=session_key,
                    state=next_state,
                    version=(current.version if current else 0) + 1,
                    updated_at=time.time(),
                )

            self._states[state_key] = updated
            return copy.deepcopy(updated)

    @staticmethod
    def _state_key(
        scope: str,
        agent_id: str,
        user_id: str,
        session_id: str,
    ) -> tuple[str, str, str, str]:
        return (scope, agent_id, user_id, session_id)
