from __future__ import annotations

import abc
import asyncio
import json
import math
import time
import uuid
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Literal, Optional, TypeAlias

SessionEventSeqBinding: TypeAlias = Literal["runtime_event.seq", "session_event.seq"]


@dataclass(frozen=True)
class SessionServiceStorageCapabilities:
    """Typed storage guarantees required by canonical event persistence."""

    atomic_seq_bindings: frozenset[SessionEventSeqBinding] = frozenset()
    indexed_event_lookup: bool = False
    indexed_invocation_lookup: bool = False


CANONICAL_EVENT_STORAGE_CAPABILITIES = SessionServiceStorageCapabilities(
    atomic_seq_bindings=frozenset({"runtime_event.seq", "session_event.seq"}),
    indexed_event_lookup=True,
    indexed_invocation_lookup=True,
)


@dataclass(frozen=True)
class ToolReceiptClaim:
    """Durable claim state for an approval-triggered builtin side effect.

    ``unknown`` is written before the builtin is called.  An unknown claim is
    therefore never eligible for automatic re-execution after a crash; callers
    must reconcile it explicitly.  ``acquired`` is true only for the process
    that created the claim.
    """

    session_id: str
    idempotency_key: str
    tool_name: str
    arguments_digest: str
    state: Literal["unknown", "completed", "failed"]
    claim_id: str
    output: Any = None
    acquired: bool = False


def generate_id() -> str:
    return uuid.uuid4().hex[:16]


def normalize_timestamp(value: Any, default: Optional[float] = None) -> float:
    if value is None:
        return default if default is not None else time.time()
    if isinstance(value, (int, float)):
        numeric = float(value)
        if numeric > 1_000_000_000_000:
            return numeric / 1000.0
        return numeric
    if isinstance(value, datetime):
        return value.timestamp()
    if isinstance(value, str):
        raw = value.strip()
        if not raw:
            return default if default is not None else time.time()
        try:
            numeric = float(raw)
            return normalize_timestamp(numeric, default=default)
        except ValueError:
            dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
            return dt.timestamp()
    return default if default is not None else time.time()


@dataclass
class SessionEvent:
    id: str = field(default_factory=generate_id)
    session_id: str = ""
    author: str = ""
    event_type: str = ""
    content: dict[str, Any] = field(default_factory=dict)
    timestamp: float = field(default_factory=time.time)
    state_delta: dict[str, Any] = field(default_factory=dict)
    seq_id: int = 0
    invocation_id: Optional[str] = None
    metadata: dict[str, Any] = field(default_factory=dict)
    seq_binding: SessionEventSeqBinding | None = None

    def bind_seq_id(self, seq_id: int) -> None:
        """Bind a store-assigned cursor into an explicitly declared content field.

        Most session events only need the physical ``seq_id`` column.  A typed
        event envelope may additionally declare ``runtime_event.seq`` through
        the transient ``seq_binding`` capability so the JSON fact and carrier
        are written atomically with the same cursor.  The binding is consumed
        before persistence and never appears in public metadata or content.
        """

        self.seq_id = int(seq_id)
        binding = self.seq_binding
        self.seq_binding = None
        if binding is None:
            return
        if binding == "session_event.seq":
            envelope = self.content.get("session_event")
            if not isinstance(envelope, dict):
                raise ValueError("session_event.seq binding requires session_event content")
            envelope = dict(envelope)
            envelope["seq"] = self.seq_id
            if (envelope.get("family") == "control"
                    and envelope.get("event_type") == "control.command_accepted"):
                envelope["payload"] = {**envelope.get("payload", {}), "accepted_seq": self.seq_id}
            self.content = {**self.content, "session_event": envelope}
            return
        if binding != "runtime_event.seq":
            raise ValueError(f"unsupported SessionEvent seq binding {binding!r}")
        runtime_event = self.content.get("runtime_event")
        if not isinstance(runtime_event, dict):
            raise ValueError("runtime_event.seq binding requires runtime_event content")
        runtime_event = dict(runtime_event)
        runtime_event["seq"] = self.seq_id
        content = {**self.content, "runtime_event": runtime_event}
        # Keep the embedded generic envelope dump consistent with the same
        # cursor when both carriers are present.
        envelope = content.get("session_event")
        if isinstance(envelope, dict):
            envelope = dict(envelope)
            envelope["seq"] = self.seq_id
            content["session_event"] = envelope
        self.content = content

    @classmethod
    def from_dict(
        cls,
        payload: dict[str, Any],
        *,
        session_id: str = "",
        seq_id: int = 0,
    ) -> "SessionEvent":
        base_keys = {
            "id",
            "session_id",
            "sessionId",
            "author",
            "event_type",
            "eventType",
            "content",
            "timestamp",
            "state_delta",
            "stateDelta",
            "seq_id",
            "seqId",
            "invocation_id",
            "invocationId",
            "metadata",
        }
        metadata = dict(payload.get("metadata") or {})
        metadata.update({key: value for key, value in payload.items() if key not in base_keys})
        return cls(
            id=str(payload.get("id") or generate_id()),
            session_id=str(
                payload.get("session_id") or payload.get("sessionId") or session_id or ""
            ),
            author=str(payload.get("author") or ""),
            event_type=str(
                payload.get("event_type") or payload.get("eventType") or _infer_event_type(payload)
            ),
            content=dict(payload.get("content") or {}),
            timestamp=normalize_timestamp(payload.get("timestamp")),
            state_delta=dict(payload.get("state_delta") or payload.get("stateDelta") or {}),
            seq_id=int(payload.get("seq_id") or payload.get("seqId") or seq_id or 0),
            invocation_id=payload.get("invocation_id") or payload.get("invocationId"),
            metadata=metadata,
        )

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "id": self.id,
            "session_id": self.session_id,
            "author": self.author,
            "event_type": self.event_type,
            "content": self.content,
            "timestamp": self.timestamp,
            "state_delta": self.state_delta,
            "seq_id": self.seq_id,
            "metadata": self.metadata,
        }
        if self.invocation_id:
            payload["invocation_id"] = self.invocation_id
        return payload

    def to_legacy_dict(self) -> dict[str, Any]:
        payload = dict(self.metadata)
        payload.update(
            {
                "id": self.id,
                "author": self.author,
                "invocationId": self.invocation_id,
                "content": self.content,
                "timestamp": int(self.timestamp * 1000),
            }
        )
        if self.state_delta:
            payload["stateDelta"] = self.state_delta
        if self.event_type:
            payload["eventType"] = self.event_type
        return payload


def checkpoint_resume_identity(event: SessionEvent) -> tuple[str, str, float] | None:
    """Return ``(run_id, checkpoint_id, timestamp)`` for resume audit facts.

    ``run_resume`` is the legacy carrier.  Canonical RuntimeEvent/v2 stores
    the same fact as ``continuation.resumed`` inside ``content.runtime_event``.
    Keeping the wire-shape check here lets every session backend apply the same
    idempotent checkpoint statistics without importing the canonical store.
    """

    metadata = event.metadata or {}
    # Session backends normalize carrier timestamps, but old rows and direct
    # imports can still contain non-finite values.  Treat those as missing so
    # one malformed audit row cannot poison ``MAX(last_resumed_at)``.
    try:
        timestamp = float(event.timestamp)
    except (TypeError, ValueError):
        timestamp = 0.0
    if not math.isfinite(timestamp):
        timestamp = 0.0
    if event.event_type in {"run_resume", "runtime_resume"}:
        run_id = str(metadata.get("run_id") or "").strip()
        checkpoint_id = str(metadata.get("checkpoint_id") or "").strip()
    elif event.event_type == "continuation.resumed":
        payload = _canonical_resume_payload(event)
        if payload is None:
            return None
        if payload.get("continuation_kind") != "graph_checkpoint":
            return None
        run_id = str(payload.get("run_id") or "").strip()
        checkpoint_id = str(payload.get("continuation_id") or "").strip()
        payload_timestamp = payload.get("timestamp")
        if not isinstance(payload_timestamp, bool):
            try:
                candidate = float(payload_timestamp)
            except (TypeError, ValueError):
                candidate = None
            if candidate is not None and math.isfinite(candidate):
                timestamp = candidate
    else:
        return None
    if not run_id or not checkpoint_id:
        return None
    return run_id, checkpoint_id, timestamp


def _canonical_resume_payload(event: SessionEvent) -> dict[str, Any] | None:
    """Validate a known canonical resume carrier and return its payload.

    REST projection and every storage backend share this fail-loud integrity
    policy.  Timestamp normalization remains deliberately lenient for legacy
    rows, while identity, sequence, type, and storage-id mismatches are
    corruption and must never be silently counted as zero resumes.
    """

    payload = (event.content or {}).get("runtime_event")
    if not isinstance(payload, dict):
        envelope = (event.content or {}).get("session_event")
        payload = envelope.get("payload") if isinstance(envelope, dict) else None
    if not isinstance(payload, dict):
        return None
    payload_event_type = payload.get("event_type")
    if not isinstance(payload_event_type, str) or not payload_event_type:
        raise ValueError("canonical SessionEvent event type is missing from content")
    if payload_event_type != event.event_type:
        raise ValueError("canonical SessionEvent event type does not match content")
    from ksadk.events.canonical import UnknownCanonicalEvent, parse_runtime_event_lenient
    from ksadk.events.canonical_store import canonical_storage_id

    def _finite(value: Any, fallback: float = 0.0) -> float:
        try:
            candidate = float(value)
        except (TypeError, ValueError):
            return fallback
        return candidate if math.isfinite(candidate) else fallback

    normalized = dict(payload)
    if "timestamp" in normalized:
        raw_timestamp = normalized.get("timestamp")
        candidate = _finite(raw_timestamp, _finite(event.timestamp))
        if isinstance(raw_timestamp, bool) or not math.isfinite(candidate):
            candidate = _finite(event.timestamp)
        normalized["timestamp"] = candidate
    canonical = parse_runtime_event_lenient(normalized)
    if isinstance(canonical, UnknownCanonicalEvent):
        return None
    if canonical.event_type != event.event_type:
        raise ValueError("canonical SessionEvent event type does not match content")
    if int(canonical.seq) != int(event.seq_id or 0):
        raise ValueError("canonical SessionEvent sequence does not match content")
    if event.invocation_id and canonical.run_id != event.invocation_id:
        raise ValueError("canonical SessionEvent invocation does not match content")
    metadata = event.metadata or {}
    canonical_event_id = str(metadata.get("canonical_event_id") or "")
    # Legacy RuntimeEvent carriers use the producer event id as both their
    # metadata identity and physical storage key. Typed SessionEvent
    # envelopes have a distinct envelope event id; validate that identity
    # independently instead of conflating it with the nested runtime payload.
    is_typed_runtime_envelope = bool(
        metadata.get("ksadk_session_event_envelope")
        and metadata.get("family") == "runtime"
    )
    if is_typed_runtime_envelope:
        envelope_content = (event.content or {}).get("session_event")
        if not isinstance(envelope_content, dict):
            raise ValueError("canonical SessionEvent is missing session_event content")
        envelope_event_id = str(envelope_content.get("event_id") or "")
        if not envelope_event_id:
            raise ValueError("canonical SessionEvent envelope is missing event id")
        if canonical_event_id != envelope_event_id:
            raise ValueError(
                "canonical SessionEvent event id metadata does not match envelope content"
            )
        storage_event_id = envelope_event_id
    else:
        if canonical_event_id and canonical_event_id != canonical.event_id:
            raise ValueError("canonical SessionEvent event id metadata does not match content")
        storage_event_id = canonical.event_id
    expected_storage_id = canonical_storage_id(event.session_id, storage_event_id)
    if event.id != expected_storage_id:
        raise ValueError("canonical SessionEvent storage id does not match content")
    return normalized


def validate_canonical_resume_payload(event: SessionEvent, payload: dict[str, Any]) -> Any:
    """Parse and validate a canonical payload for REST and backend callers."""

    # Reuse the same checks as checkpoint_resume_identity while preserving the
    # parsed RuntimeEvent object expected by projection code.
    event_copy = SessionEvent(
        id=event.id,
        session_id=event.session_id,
        event_type=event.event_type,
        content=dict(event.content),
        timestamp=event.timestamp,
        seq_id=event.seq_id,
        invocation_id=event.invocation_id,
        metadata=event.metadata,
    )
    _canonical_resume_payload(event_copy)
    from ksadk.events.canonical import parse_runtime_event_lenient

    normalized = dict(payload)
    if "timestamp" in normalized:
        raw_timestamp = normalized.get("timestamp")
        try:
            candidate = float(raw_timestamp)
        except (TypeError, ValueError):
            try:
                candidate = float(event.timestamp)
            except (TypeError, ValueError):
                candidate = 0.0
        if isinstance(raw_timestamp, bool) or not math.isfinite(candidate):
            try:
                candidate = float(event.timestamp)
            except (TypeError, ValueError):
                candidate = 0.0
            if not math.isfinite(candidate):
                candidate = 0.0
        normalized["timestamp"] = candidate
    return parse_runtime_event_lenient(normalized)


def checkpoint_creation_identity(event: SessionEvent) -> tuple[str, str] | None:
    """Return ``(run_id, checkpoint_id)`` for checkpoint creation facts."""

    metadata = event.metadata or {}
    if event.event_type == "run_checkpoint":
        run_id = str(metadata.get("run_id") or "").strip()
        checkpoint_id = str(metadata.get("checkpoint_id") or "").strip()
    elif event.event_type == "continuation.created":
        payload = (event.content or {}).get("runtime_event")
        if not isinstance(payload, dict):
            envelope = (event.content or {}).get("session_event")
            payload = envelope.get("payload") if isinstance(envelope, dict) else None
        if not isinstance(payload, dict):
            return None
        canonical = validate_canonical_resume_payload(event, payload)
        if getattr(canonical, "continuation_kind", None) != "graph_checkpoint":
            return None
        run_id = str(getattr(canonical, "run_id", "") or "").strip()
        checkpoint_id = str(getattr(canonical, "continuation_id", "") or "").strip()
    else:
        return None
    if not run_id or not checkpoint_id:
        return None
    return run_id, checkpoint_id


@dataclass(frozen=True)
class SessionEventQuery:
    """Bounded, storage-pushdown event query used by runtime list/resume paths."""

    session_ids: list[str] | None = None
    agent_id: str | None = None
    offset: int = 0
    limit: int = 1000
    after_seq_id: int | None = None
    before_seq_id: int | None = None
    event_types: list[str] | None = None
    invocation_id: str | None = None
    run_id: str | None = None
    checkpoint_id: str | None = None
    checkpoint_ids: list[str] | None = None
    from_start: bool = False
    order_by_seq: bool = False
    receipt_only: bool = False
    history_timeline: bool = False
    history_snapshot_seq_id: int | None = None


@dataclass(frozen=True)
class CheckpointEventQuery:
    """Bounded, ascending checkpoint scan with storage-level filters."""

    session_ids: list[str] | None = None
    agent_id: str | None = None
    checkpoint_ids: list[str] | None = None
    run_id: str | None = None
    framework: str | None = None
    offset: int = 0
    limit: int = 50


@dataclass
class SessionState:
    scope: str
    agent_id: str
    user_id: str = ""
    session_id: str = ""
    state: dict[str, Any] = field(default_factory=dict)
    version: int = 0
    updated_at: float = field(default_factory=time.time)

    @classmethod
    def from_dict(cls, payload: dict[str, Any]) -> "SessionState":
        return cls(
            scope=str(payload.get("scope") or "session"),
            agent_id=str(payload.get("agent_id") or ""),
            user_id=str(payload.get("user_id") or ""),
            session_id=str(payload.get("session_id") or ""),
            state=dict(payload.get("state") or {}),
            version=int(payload.get("version") or 0),
            updated_at=normalize_timestamp(payload.get("updated_at")),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "scope": self.scope,
            "agent_id": self.agent_id,
            "user_id": self.user_id,
            "session_id": self.session_id,
            "state": self.state,
            "version": self.version,
            "updated_at": self.updated_at,
        }


@dataclass
class Session:
    id: str = field(default_factory=generate_id)
    agent_id: str = ""
    user_id: str = ""
    title: str = ""
    title_source: str = ""
    summary: str = ""
    first_prompt: str = ""
    last_prompt: str = ""
    state: dict[str, Any] = field(default_factory=dict)
    events: list[SessionEvent] = field(default_factory=list)
    created_at: float = field(default_factory=time.time)
    updated_at: float = field(default_factory=time.time)
    version: int = 0

    @classmethod
    def from_dict(cls, payload: dict[str, Any]) -> "Session":
        events = [
            item if isinstance(item, SessionEvent) else SessionEvent.from_dict(item)
            for item in payload.get("events", [])
        ]
        return cls(
            id=str(payload.get("id") or generate_id()),
            agent_id=str(
                payload.get("agent_id") or payload.get("app_name") or payload.get("appName") or ""
            ),
            user_id=str(payload.get("user_id") or payload.get("userId") or ""),
            title=str(payload.get("title") or payload.get("Title") or ""),
            title_source=str(payload.get("title_source") or payload.get("TitleSource") or ""),
            summary=str(payload.get("summary") or payload.get("Summary") or ""),
            first_prompt=str(payload.get("first_prompt") or payload.get("FirstPrompt") or ""),
            last_prompt=str(payload.get("last_prompt") or payload.get("LastPrompt") or ""),
            state=dict(payload.get("state") or {}),
            events=events,
            created_at=normalize_timestamp(payload.get("created_at") or payload.get("createdAt")),
            updated_at=normalize_timestamp(payload.get("updated_at") or payload.get("updatedAt")),
            version=int(payload.get("version") or 0),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "agent_id": self.agent_id,
            "user_id": self.user_id,
            "title": self.title,
            "title_source": self.title_source,
            "summary": self.summary,
            "first_prompt": self.first_prompt,
            "last_prompt": self.last_prompt,
            "state": self.state,
            "events": [event.to_dict() for event in self.events],
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "version": self.version,
        }

    def to_legacy_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "appName": self.agent_id,
            "userId": self.user_id,
            "title": self.title,
            "summary": self.summary,
            "events": [event.to_legacy_dict() for event in self.events],
            "state": self.state,
            "createdAt": self.created_at,
            "updatedAt": self.updated_at,
        }


def _infer_event_type(payload: dict[str, Any]) -> str:
    content = payload.get("content") or {}
    role = str(content.get("role") or "")
    author = str(payload.get("author") or "")
    parts = content.get("parts") or []
    for part in parts:
        if isinstance(part, dict) and part.get("functionCall"):
            return "tool_call"
        if isinstance(part, dict) and part.get("functionResponse"):
            return "tool_result"
    try:
        from ksadk.conversations.context import canonical_event_type
    except Exception:
        if role in {"assistant", "model"} or author in {"assistant", "model"}:
            return "assistant_message"
        return "user_message"
    return canonical_event_type(None, author=author, role=role)


class BaseSessionService(abc.ABC):
    storage_capabilities = SessionServiceStorageCapabilities()

    @abc.abstractmethod
    async def create_session(
        self,
        agent_id: str,
        user_id: str,
        session_id: Optional[str] = None,
    ) -> Session:
        raise NotImplementedError

    @abc.abstractmethod
    async def get_session(self, session_id: str) -> Optional[Session]:
        raise NotImplementedError

    async def get_session_metadata(self, session_id: str) -> Optional[Session]:
        """Return session ownership/state without requiring the event transcript."""

        session = await self.get_session(session_id)
        if session is not None:
            session.events = []
        return session

    async def get_history_item_manifest_window(
        self, query: SessionEventQuery, *, byte_limit: int,
    ) -> list[tuple[SessionEvent, bool]]:
        """Compatibility reader for backends without a native manifest query."""
        from ksadk.sessions.history_state import compact_history_state

        events = [compact_history_state(e) for e in await self.query_events(query)]
        return [(event, len(json.dumps([event.content, event.metadata],
                                       ensure_ascii=False).encode()) > byte_limit)
                for event in events]

    async def get_history_item_content(
        self, session_id: str, seq_id: int, offset: int, limit: int,
    ) -> tuple[str, int | None] | None:
        events = await self.query_events(SessionEventQuery(
            session_ids=[session_id], after_seq_id=seq_id - 1, before_seq_id=seq_id + 1,
            limit=1, order_by_seq=True,
        ))
        if not events:
            return None
        text = json.dumps([events[0].content, events[0].metadata], ensure_ascii=False,
                          separators=(",", ":"))
        end = offset + limit
        return text[offset:end], end if end < len(text) else None

    async def has_events(
        self, session_id: str, *, after_seq_id: int | None = None,
        before_seq_id: int | None = None,
    ) -> bool:
        """Compatibility fallback for stores without a lightweight boundary probe."""
        return bool(await self.get_events(
            session_id, limit=1, after_seq_id=after_seq_id,
            before_seq_id=before_seq_id,
        ))

    @abc.abstractmethod
    async def list_sessions(
        self,
        agent_id: str,
        user_id: Optional[str] = None,
        offset: Optional[int] = None,
        limit: Optional[int] = None,
    ) -> list[Session]:
        raise NotImplementedError

    @abc.abstractmethod
    async def count_sessions(
        self,
        agent_id: str,
        user_id: Optional[str] = None,
    ) -> int:
        raise NotImplementedError

    @abc.abstractmethod
    async def delete_session(self, session_id: str) -> bool:
        raise NotImplementedError

    @abc.abstractmethod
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
        raise NotImplementedError

    @abc.abstractmethod
    async def append_event(self, session_id: str, event: SessionEvent) -> SessionEvent:
        """Append an event with a backend-unique ID and session-unique cursor."""
        raise NotImplementedError

    async def get_event_by_id(self, session_id: str, event_id: str) -> Optional[SessionEvent]:
        """Indexed physical-id lookup for idempotent event insertion."""

        raise NotImplementedError("session backend does not support indexed event lookup")

    async def claim_tool_receipt(
        self,
        session_id: str,
        *,
        idempotency_key: str,
        tool_name: str,
        arguments_digest: str,
        claim_id: str,
    ) -> ToolReceiptClaim:
        """Atomically claim a builtin side-effect key before invoking it."""

        raise NotImplementedError("session backend does not support durable tool receipt claims")

    async def get_tool_receipt_claim(
        self, session_id: str, *, idempotency_key: str
    ) -> ToolReceiptClaim | None:
        """Read a durable claim for operator reconciliation/status checks."""

        raise NotImplementedError("session backend does not support durable tool receipt claims")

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
        """Persist a terminal builtin result for later replay."""

        raise NotImplementedError("session backend does not support durable tool receipt claims")

    async def get_events_by_invocation_id(
        self,
        session_id: str,
        invocation_id: str,
        *,
        after_seq_id: Optional[int] = None,
        before_seq_id: Optional[int] = None,
    ) -> list[SessionEvent]:
        """Indexed invocation read used by canonical run replay/recovery."""

        raise NotImplementedError("session backend does not support indexed invocation lookup")

    @abc.abstractmethod
    async def get_events(
        self,
        session_id: str,
        offset: Optional[int] = None,
        limit: Optional[int] = None,
        after_seq_id: Optional[int] = None,
        before_seq_id: Optional[int] = None,
    ) -> list[SessionEvent]:
        raise NotImplementedError

    @abc.abstractmethod
    async def count_events(
        self,
        session_id: str,
        after_seq_id: Optional[int] = None,
        before_seq_id: Optional[int] = None,
    ) -> int:
        raise NotImplementedError

    async def get_sessions_by_ids(self, session_ids: list[str]) -> list[Session]:
        sessions = await asyncio.gather(
            *(self.get_session_metadata(session_id) for session_id in session_ids)
        )
        return [session for session in sessions if session is not None]

    async def list_session_metadata(
        self, agent_id: Optional[str] = None, user_id: Optional[str] = None
    ) -> list[Session]:
        raise NotImplementedError("Backend must implement list_session_metadata for batch queries")

    async def query_events(self, query: SessionEventQuery) -> list[SessionEvent]:
        if (
            query.session_ids is not None
            and len(query.session_ids) == 1
            and not query.event_types
            and query.invocation_id is None
            and query.run_id is None
            and query.checkpoint_id is None
            and not query.checkpoint_ids
            and not query.from_start
            and not query.receipt_only
        ):
            return await self.get_events(
                query.session_ids[0],
                offset=query.offset,
                limit=query.limit,
                after_seq_id=query.after_seq_id,
                before_seq_id=query.before_seq_id,
            )
        raise NotImplementedError("Backend does not support batch event queries")

    async def count_event_query(self, query: SessionEventQuery) -> int:
        if (
            query.session_ids is not None
            and len(query.session_ids) == 1
            and not query.event_types
            and query.invocation_id is None
            and query.run_id is None
            and query.checkpoint_id is None
            and not query.checkpoint_ids
        ):
            return await self.count_events(
                query.session_ids[0],
                after_seq_id=query.after_seq_id,
                before_seq_id=query.before_seq_id,
            )
        raise NotImplementedError("Backend does not support batch event counts")

    async def get_checkpoint_lookup_stats(
        self, session_id: str, run_id: str, checkpoint_id: str
    ) -> dict[str, Any]:
        raise NotImplementedError("Backend must implement checkpoint lookup stats")

    async def iter_resume_related_event_pages(
        self, session_id: str, *, page_size: int = 256,
        expected_session: Session | None = None,
    ) -> AsyncIterator[list[SessionEvent]]:
        """Internal fixed-view resume scan. Custom backends retain a compatible fallback."""
        if expected_session is not None:
            from ksadk.sessions.errors import HistoryReloadRequired

            current = await self.get_session_metadata(session_id)
            if (current is None or current.agent_id != expected_session.agent_id
                    or current.user_id != expected_session.user_id
                    or current.created_at != expected_session.created_at):
                raise HistoryReloadRequired("Checkpoint session changed during lookup")
        events = await self.get_events(session_id)
        related = sorted(
            (event for event in events if event.event_type in
             {"run_checkpoint", "run_resume", "runtime_resume", "continuation.created", "continuation.resumed"}),
            key=lambda event: (event.seq_id, event.id),
        )
        for start in range(0, len(related), page_size):
            yield related[start : start + page_size]

    async def scan_checkpoint_events(
        self, query: CheckpointEventQuery
    ) -> list[SessionEvent]:
        if query.limit < 1 or query.limit > 50:
            raise ValueError("checkpoint scan limit must be between 1 and 50")
        if query.checkpoint_ids or query.framework is not None:
            raise NotImplementedError(
                "Backend must push down checkpoint id and framework filters"
            )
        if query.session_ids is not None and len(query.session_ids) == 1:
            return await self.query_events(
                SessionEventQuery(
                    session_ids=query.session_ids,
                    agent_id=query.agent_id,
                    offset=query.offset,
                    limit=query.limit,
                    event_types=["run_checkpoint"],
                    run_id=query.run_id,
                    from_start=True,
                )
            )
        raise NotImplementedError("Backend does not support checkpoint scans")

    async def iter_checkpoint_event_chunks(
        self, query: CheckpointEventQuery
    ) -> AsyncIterator[list[SessionEvent]]:
        offset = query.offset
        while True:
            batch = await self.scan_checkpoint_events(
                CheckpointEventQuery(**{**query.__dict__, "offset": offset})
            )
            if not batch:
                break
            yield batch
            offset += len(batch)
            if len(batch) < query.limit:
                break

    async def get_checkpoint_stats(
        self, keys: list[tuple[str, str, str]]
    ) -> dict[str, object]:
        if len(keys) > 50:
            raise ValueError("checkpoint stats batch cannot exceed 50 keys")
        raise NotImplementedError("Backend does not support checkpoint stats batches")

    async def get_events_batch(
        self,
        session_ids: list[str] | None = None,
        *,
        agent_id: str | None = None,
        offset: int = 0,
        limit: int = 1000,
        after_seq_id: int | None = None,
        before_seq_id: int | None = None,
        event_types: list[str] | None = None,
        from_start: bool = False,
    ) -> list[SessionEvent]:
        return await self.query_events(
            SessionEventQuery(
                session_ids=session_ids,
                agent_id=agent_id,
                offset=offset,
                limit=limit,
                after_seq_id=after_seq_id,
                before_seq_id=before_seq_id,
                event_types=event_types,
                from_start=from_start,
            )
        )

    async def count_events_batch(
        self,
        session_ids: list[str] | None = None,
        *,
        agent_id: str | None = None,
        after_seq_id: int | None = None,
        before_seq_id: int | None = None,
        event_types: list[str] | None = None,
    ) -> int:
        return await self.count_event_query(
            SessionEventQuery(
                session_ids=session_ids,
                agent_id=agent_id,
                after_seq_id=after_seq_id,
                before_seq_id=before_seq_id,
                event_types=event_types,
            )
        )

    @abc.abstractmethod
    async def get_events_for_agent(
        self,
        agent_id: str,
        user_id: Optional[str] = None,
        offset: Optional[int] = None,
        limit: Optional[int] = None,
    ) -> list[SessionEvent]:
        """跨会话事件查询，必须由存储后端提供无截断实现。"""
        raise NotImplementedError

    @abc.abstractmethod
    async def count_events_for_agent(
        self,
        agent_id: str,
        user_id: Optional[str] = None,
    ) -> int:
        """跨会话事件计数，必须由存储后端提供无截断实现。"""
        raise NotImplementedError

    @abc.abstractmethod
    async def get_state(
        self,
        agent_id: str,
        user_id: Optional[str],
        session_id: Optional[str],
        scope: str = "session",
    ) -> Optional[SessionState]:
        raise NotImplementedError

    @abc.abstractmethod
    async def update_state(
        self,
        *,
        agent_id: str,
        user_id: Optional[str],
        session_id: Optional[str],
        scope: str,
        state_delta: dict[str, Any],
    ) -> SessionState:
        raise NotImplementedError
