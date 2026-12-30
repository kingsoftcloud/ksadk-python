"""SQLite journal for immutable collaboration facts and independent execution inventories."""

from __future__ import annotations

import hashlib
import json
import os
import secrets
import sqlite3
import time
import uuid
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .evidence_census import check_census
from .evidence_models import (
    EVENT_DATA,
    Coverage,
    DelegationContext,
    DelegationManifestItem,
    DelegationRef,
    ExecutionReceipt,
    Missing,
    Producer,
    SpanRef,
)

UNSET = object()
Wire = dict[str, Any]

_CONTENT_FIELDS = {
    "run.finished": ("output_ref", "output"),
    "a2a.delegation.started": ("input_ref", "input"),
    "a2a.result.received": ("output_ref", "output"),
    "a2a.result.consumed": ("consumer_input_ref", "input"),
}

_SCHEMA = """
CREATE TABLE IF NOT EXISTS ev_stream (
    stream_id TEXT PRIMARY KEY, run_id TEXT NOT NULL, source_id TEXT NOT NULL,
    project_id TEXT NOT NULL, receipt TEXT NOT NULL, producer TEXT NOT NULL,
    closed INTEGER NOT NULL DEFAULT 0, UNIQUE(source_id, project_id, run_id)
);
CREATE TABLE IF NOT EXISTS ev_fact (
    event_id TEXT PRIMARY KEY, stream_id TEXT NOT NULL REFERENCES ev_stream,
    seq INTEGER NOT NULL, event_type TEXT NOT NULL, fact_key TEXT NOT NULL, digest TEXT NOT NULL,
    event TEXT NOT NULL, content TEXT NOT NULL, timestamp_ns INTEGER NOT NULL,
    span_name TEXT NOT NULL DEFAULT 'ksadk.evidence',
    parent_span_id TEXT NOT NULL, delivery TEXT NOT NULL DEFAULT 'pending',
    detail TEXT NOT NULL DEFAULT '', attempts INTEGER NOT NULL DEFAULT 0,
    next_try REAL NOT NULL DEFAULT 0, lease TEXT, lease_until REAL NOT NULL DEFAULT 0,
    UNIQUE(stream_id, seq), UNIQUE(stream_id, fact_key)
);
CREATE INDEX IF NOT EXISTS ev_ready ON ev_fact(delivery, next_try, lease_until);
CREATE UNIQUE INDEX IF NOT EXISTS ev_run_singleton ON ev_fact(stream_id, event_type)
    WHERE event_type IN ('run.started','run.finished','run.evidence.closed');
CREATE UNIQUE INDEX IF NOT EXISTS ev_child_self_link ON ev_fact(stream_id)
    WHERE event_type='a2a.child_run.linked' AND json_extract(event,'$.producer.role')='child';
DROP INDEX IF EXISTS ev_singleton;
CREATE TABLE IF NOT EXISTS ev_peer_parent (
    stream_id TEXT PRIMARY KEY REFERENCES ev_stream, context TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS ev_attempt (
    stream_id TEXT NOT NULL REFERENCES ev_stream, ref TEXT NOT NULL,
    enumeration TEXT NOT NULL DEFAULT 'partial', children TEXT NOT NULL DEFAULT '[]',
    requires_peer_roots INTEGER NOT NULL DEFAULT 0, PRIMARY KEY(stream_id, ref)
);
CREATE TABLE IF NOT EXISTS ev_managed_call (
    stream_id TEXT NOT NULL REFERENCES ev_stream, call_id TEXT NOT NULL,
    PRIMARY KEY(stream_id, call_id)
);
CREATE TABLE IF NOT EXISTS ev_expected_output (
    stream_id TEXT NOT NULL REFERENCES ev_stream, ref TEXT NOT NULL, output_id TEXT NOT NULL,
    PRIMARY KEY(stream_id, ref, output_id)
);
CREATE TABLE IF NOT EXISTS ev_send (
    stream_id TEXT NOT NULL REFERENCES ev_stream, ref TEXT NOT NULL, message_id TEXT NOT NULL,
    PRIMARY KEY(stream_id, ref)
);
CREATE TABLE IF NOT EXISTS ev_close_intent (
    stream_id TEXT PRIMARY KEY REFERENCES ev_stream, coverage TEXT NOT NULL, deadline REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS ev_close_deadline ON ev_close_intent(deadline);
CREATE TABLE IF NOT EXISTS ev_model_input_hook (
    stream_id TEXT PRIMARY KEY REFERENCES ev_stream
);
CREATE TABLE IF NOT EXISTS ev_gap (
    stream_id TEXT NOT NULL REFERENCES ev_stream, gap TEXT NOT NULL, dimension TEXT NOT NULL,
    PRIMARY KEY(stream_id, gap, dimension)
);
CREATE TABLE IF NOT EXISTS ev_span (
    stream_id TEXT NOT NULL REFERENCES ev_stream, ref TEXT NOT NULL, PRIMARY KEY(stream_id, ref)
);
CREATE TABLE IF NOT EXISTS ev_child_task (
    scope TEXT PRIMARY KEY, context TEXT NOT NULL, ticket TEXT NOT NULL UNIQUE,
    task_id TEXT NOT NULL, conflicted INTEGER NOT NULL DEFAULT 0, sealed INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS ev_child_start (
    ticket TEXT NOT NULL REFERENCES ev_child_task(ticket), run_id TEXT NOT NULL,
    source_id TEXT NOT NULL, project_id TEXT NOT NULL,
    PRIMARY KEY(source_id, project_id, run_id)
);
CREATE INDEX IF NOT EXISTS ev_child_census ON ev_child_start(ticket,run_id);
"""


def _json(value: Any) -> str:
    return json.dumps(
        value, ensure_ascii=False, allow_nan=False, sort_keys=True, separators=(",", ":")
    )


def _reference(row: sqlite3.Row) -> Wire:
    return {"event_id": row["event_id"], "stream_id": row["stream_id"]}


def _same_project(stream: sqlite3.Row, span: Wire) -> None:
    if (span["source_id"], span["project_id"]) != (stream["source_id"], stream["project_id"]):
        raise ValueError("span source or project differs from the run receipt")


def _gap(gaps: list[Wire], code: str, path: str, detail: str) -> None:
    if not any(item["path"] == path for item in gaps):
        gaps.append({"code": code, "path": path, "detail": detail})


def authoritative_child_ledger_enabled() -> bool:
    """The operator asserts that all target admissions share this durable ledger."""
    return os.getenv("KSADK_EVIDENCE_AUTHORITATIVE_CHILD_LEDGER", "").lower() in {"1", "true"}


class EvidenceStore:
    def __init__(self, path: str | Path) -> None:
        if str(path) == ":memory:":
            raise ValueError("evidence journal requires a persistent SQLite file")
        self.path = Path(path).expanduser()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(self.path, os.O_CREAT | os.O_APPEND | os.O_WRONLY, 0o600)
        os.close(fd)
        with self._db() as db:
            db.execute("PRAGMA journal_mode=WAL")
            db.executescript(_SCHEMA)
        with self._db(write=True) as db:
            if "requires_peer_roots" not in {
                row["name"] for row in db.execute("PRAGMA table_info(ev_attempt)")
            }:
                db.execute(
                    "ALTER TABLE ev_attempt ADD COLUMN requires_peer_roots "
                    "INTEGER NOT NULL DEFAULT 0"
                )
            if "span_name" not in {row["name"] for row in db.execute("PRAGMA table_info(ev_fact)")}:
                # Old journals may contain requests already delivered with a lost acknowledgement.
                db.execute(
                    "ALTER TABLE ev_fact ADD COLUMN span_name TEXT NOT NULL "
                    "DEFAULT 'ksadk.evidence'"
                )

    @contextmanager
    def _db(self, *, write: bool = False) -> Iterator[sqlite3.Connection]:
        db = sqlite3.connect(self.path, timeout=10)
        db.row_factory = sqlite3.Row
        try:
            db.execute("PRAGMA foreign_keys=ON")
            if write:
                db.execute("BEGIN IMMEDIATE")
            yield db
            db.commit()
        finally:
            db.close()

    @staticmethod
    def _stream(db: sqlite3.Connection, stream_id: str, *, writable: bool = False) -> sqlite3.Row:
        row = db.execute("SELECT * FROM ev_stream WHERE stream_id=?", (stream_id,)).fetchone()
        if row is None:
            raise KeyError("unknown evidence stream")
        if writable and row["closed"]:
            raise ValueError("evidence stream is closed")
        return row

    def open_run(self, receipt: Wire, producer: Wire, *, peer_parent: Wire | None = None) -> str:
        root = ExecutionReceipt.model_validate(receipt)
        identity = Producer.model_validate(producer)
        if peer_parent is not None:
            parent = DelegationContext.model_validate(peer_parent)
            if (
                identity.role != "child"
                or identity.run_id != root.root_run_id
                or parent.root_run_id == identity.run_id
                or parent.root_trace_ref.source_id != root.root_trace_ref.source_id
                or parent.root_trace_ref.project_id == root.root_trace_ref.project_id
            ):
                raise ValueError("invalid local receipt for peer delegation")
        elif (identity.role == "main") != (identity.run_id == root.root_run_id):
            raise ValueError("producer role or run ID conflicts with receipt")
        trace = root.root_trace_ref
        with self._db(write=True) as db:
            row = db.execute(
                "SELECT * FROM ev_stream WHERE source_id=? AND project_id=? AND run_id=?",
                (trace.source_id, trace.project_id, identity.run_id),
            ).fetchone()
            if row:
                if row["producer"] != _json(producer) or row["receipt"] != _json(receipt):
                    raise ValueError("conflicting evidence stream identity")
                original = db.execute(
                    "SELECT context FROM ev_peer_parent WHERE stream_id=?", (row["stream_id"],)
                ).fetchone()
                if (json.loads(original["context"]) if original else None) != peer_parent:
                    raise ValueError("conflicting parent context for child execution")
                return row["stream_id"]
            stream_id = uuid.uuid4().hex
            db.execute(
                "INSERT INTO ev_stream(stream_id,run_id,source_id,project_id,receipt,producer) "
                "VALUES(?,?,?,?,?,?)",
                (
                    stream_id,
                    identity.run_id,
                    trace.source_id,
                    trace.project_id,
                    _json(receipt),
                    _json(producer),
                ),
            )
            if peer_parent is not None:
                db.execute(
                    "INSERT INTO ev_peer_parent VALUES(?,?)", (stream_id, _json(peer_parent))
                )
            return stream_id

    def local_child_run(self, source_id: str, project_id: str, run_id: str, context: Wire):
        """Return a cross-project child only from its immutable local start and link."""
        with self._db() as db:
            row = db.execute(
                "SELECT f.event FROM ev_stream s JOIN ev_peer_parent p ON p.stream_id=s.stream_id "
                "JOIN ev_fact f ON f.stream_id=s.stream_id AND f.fact_key='linked' "
                "WHERE s.source_id=? AND s.project_id=? AND s.run_id=? AND p.context=? "
                "AND EXISTS (SELECT 1 FROM ev_fact t WHERE t.stream_id=s.stream_id "
                "AND t.event_type='run.finished')",
                (source_id, project_id, run_id, _json(context)),
            ).fetchone()
        return json.loads(row["event"])["data"]["child_run"] if row else None

    def claim_message(self, stream_id: str, delegation_ref: Wire, message_id: str) -> bool:
        """A fresh standalone send cannot reuse a previous business attempt."""
        if not message_id:
            raise ValueError("a fresh wire send requires a message ID")
        ref = _json(DelegationRef.model_validate(delegation_ref).model_dump())
        with self._db(write=True) as db:
            self._stream(db, stream_id, writable=True)
            if db.execute(
                "SELECT 1 FROM ev_attempt WHERE stream_id=? AND ref=?", (stream_id, ref)
            ).fetchone():
                return False
            result = db.execute(
                "INSERT OR IGNORE INTO ev_send VALUES(?,?,?)", (stream_id, ref, message_id)
            )
            return result.rowcount == 1

    def register_attempt(self, stream_id: str, delegation_ref: Wire) -> None:
        """Register entry to actual delegation admission independently of emitted spans/events."""
        ref = DelegationRef.model_validate(delegation_ref)
        with self._db(write=True) as db:
            stream = self._stream(db, stream_id, writable=True)
            if ref.caller_run_id != stream["run_id"]:
                raise ValueError("attempt does not belong to the producer")
            db.execute(
                "INSERT OR IGNORE INTO ev_attempt(stream_id,ref) VALUES(?,?)",
                (stream_id, _json(delegation_ref)),
            )

    def register_tool_call(self, stream_id: str, call_id: str) -> None:
        with self._db(write=True) as db:
            self._stream(db, stream_id, writable=True)
            db.execute("INSERT OR IGNORE INTO ev_managed_call VALUES(?,?)", (stream_id, call_id))

    def register_output(self, stream_id: str, delegation_ref: Wire, output_id: str) -> None:
        """Persist the output identity only. Replayed items keep the same inventory entry."""
        ref = DelegationRef.model_validate(delegation_ref)
        with self._db(write=True) as db:
            stream = self._stream(db, stream_id, writable=True)
            if ref.caller_run_id != stream["run_id"]:
                raise ValueError("output does not belong to the producer")
            db.execute(
                "INSERT OR IGNORE INTO ev_expected_output VALUES(?,?,?)",
                (stream_id, _json(delegation_ref), output_id),
            )

    def record_children(
        self,
        stream_id: str,
        delegation_ref: Wire,
        child_run_ids: Sequence[str],
        *,
        status: str,
        requires_peer_roots: bool = False,
    ) -> None:
        """Merge observed IDs. A complete list must come from sealed remote execution state."""
        item = DelegationManifestItem.model_validate(
            {
                "delegation_ref": delegation_ref,
                "child_run_ids": list(child_run_ids),
                "child_enumeration": status,
            }
        )
        if isinstance(child_run_ids, (str, bytes)):
            raise ValueError("child_run_ids must be a list of run IDs")
        ref = _json(delegation_ref)
        with self._db(write=True) as db:
            self._stream(db, stream_id, writable=True)
            self._merge_children(db, stream_id, ref, item.child_run_ids, status)
            if requires_peer_roots:
                db.execute(
                    "UPDATE ev_attempt SET requires_peer_roots=1 WHERE stream_id=? AND ref=?",
                    (stream_id, ref),
                )

    @staticmethod
    def _merge_children(db, stream_id, ref, child_run_ids, status):
        row = db.execute(
            "SELECT * FROM ev_attempt WHERE stream_id=? AND ref=?", (stream_id, ref)
        ).fetchone()
        if not row:
            raise ValueError("unknown delegation attempt")
        known = set(json.loads(row["children"]))
        incoming = set(child_run_ids)
        if status == "complete" and not known <= incoming:
            raise ValueError("sealed enumeration omits a known child run")
        if row["enumeration"] == "complete":
            if incoming - known:
                raise ValueError("sealed enumeration cannot acquire another child")
            return
        db.execute(
            "UPDATE ev_attempt SET enumeration=?,children=? WHERE stream_id=? AND ref=?",
            (status, _json(sorted(known | incoming)), stream_id, ref),
        )

    def record_gap(self, stream_id: str, gap: Wire, dimensions: Sequence[str] = ()) -> None:
        """Persist why evidence is missing and which coverage claims this limits."""
        Missing.model_validate(gap)
        if isinstance(dimensions, str) or any(
            name not in Coverage.model_fields for name in dimensions
        ):
            raise ValueError("unknown coverage dimension")
        with self._db(write=True) as db:
            self._stream(db, stream_id, writable=True)
            encoded = _json(gap)
            db.executemany(
                "INSERT OR IGNORE INTO ev_gap(stream_id,gap,dimension) VALUES(?,?,?)",
                ((stream_id, encoded, name) for name in (dimensions or ("",))),
            )

    def admit_child_task(self, context: Wire, task_id: str) -> str | None:
        """Claim one trusted attempt before starting a target task. Persist the returned ticket
        in the private resume handle. A fresh admission, even for the same task ID, cannot
        inherit it: only the original handle may resume under the original association.
        """
        parent = DelegationContext.model_validate(context)
        trace = parent.root_trace_ref
        delegate = parent.delegation_span
        if (
            not task_id
            or parent.delegation_ref.caller_run_id != parent.root_run_id
            or (delegate.source_id, delegate.project_id) != (trace.source_id, trace.project_id)
        ):
            raise ValueError("invalid target admission identity")
        scope = _json([trace.source_id, trace.project_id, context["delegation_ref"]])
        with self._db(write=True) as db:
            ticket = uuid.uuid4().hex
            inserted = db.execute(
                "INSERT INTO ev_child_task(scope, context, ticket, task_id) VALUES(?,?,?,?) "
                "ON CONFLICT(scope) DO NOTHING",
                (scope, _json(context), ticket, task_id),
            )
            if inserted.rowcount:
                return ticket
            # An overlap before the terminal boundary makes the first admission ineligible
            # for a complete roster. After sealing, new admissions cannot join this context.
            db.execute("UPDATE ev_child_task SET conflicted=1 WHERE scope=? AND sealed=0", (scope,))
            return None

    def register_child_start(self, context: Wire, ticket: str, run_id: str) -> bool:
        """Claim the actual child run before emitting any facts bound to the parent."""
        if not run_id:
            raise ValueError("missing actual child run ID")
        with self._db(write=True) as db:
            owner = db.execute(
                "SELECT sealed FROM ev_child_task WHERE ticket=? AND context=?",
                (ticket, _json(context)),
            ).fetchone()
            if not owner:
                return False
            trace = context["root_trace_ref"]
            key = (trace["source_id"], trace["project_id"], run_id)
            existing = db.execute(
                "SELECT ticket FROM ev_child_start WHERE source_id=? AND project_id=? AND run_id=?",
                key,
            ).fetchone()
            if existing:
                if existing["ticket"] == ticket:
                    return True
                db.execute(
                    "UPDATE ev_child_task SET conflicted=1 WHERE ticket=? AND sealed=0", (ticket,)
                )
                return False
            if owner["sealed"]:
                return False
            db.execute(
                "INSERT INTO ev_child_start(source_id,project_id,run_id,ticket) VALUES(?,?,?,?)",
                (*key, ticket),
            )
            return True

    def seal_child_task(self, context: Wire, ticket: str, task_id: str) -> list[str] | None:
        """Seal terminal target execution. A missing or ambiguous start yields no proof."""
        with self._db(write=True) as db:
            row = db.execute(
                "UPDATE ev_child_task SET sealed=1 WHERE ticket=? AND context=? "
                "AND task_id=? RETURNING conflicted",
                (ticket, _json(context), task_id),
            ).fetchone()
            if not row or row["conflicted"]:
                return None
            runs = db.execute(
                "SELECT run_id FROM ev_child_start WHERE ticket=? ORDER BY run_id", (ticket,)
            )
            return [row["run_id"] for row in runs] or None

    def register_span(self, stream_id: str, span_ref: Wire) -> None:
        SpanRef.model_validate(span_ref)
        with self._db(write=True) as db:
            stream = self._stream(db, stream_id, writable=True)
            _same_project(stream, span_ref)
            db.execute("INSERT OR IGNORE INTO ev_span VALUES(?,?)", (stream_id, _json(span_ref)))

    def append(
        self,
        stream_id: str,
        event_type: str,
        data: Wire,
        *,
        fact_key: str,
        delegation_ref: Wire | None = None,
        missing_evidence: Sequence[Wire] = (),
        input_value: Any = UNSET,
        output_value: Any = UNSET,
        content_state: str = "complete",
    ) -> Wire:
        """Persist an immutable fact. Reusing a key with different content is an error."""
        if event_type not in EVENT_DATA or event_type == "run.evidence.closed":
            raise ValueError("invalid event type or fact key; seal streams with close_run")
        if not isinstance(data, dict):
            raise ValueError("event data must be an object")
        if event_type.startswith("a2a."):
            DelegationRef.model_validate(delegation_ref)
        elif delegation_ref is not None:
            raise ValueError("run events must have a null delegation_ref")
        content = {
            key: value
            for key, value in (("input", input_value), ("output", output_value))
            if value is not UNSET
        }
        with self._db(write=True) as db:
            stream = self._stream(db, stream_id)
            return self._append(
                db,
                stream,
                event_type,
                data,
                fact_key,
                delegation_ref,
                list(missing_evidence),
                content,
                content_state,
            )

    def append_child_receipt(self, stream_id, envelope, *, context, agent_id, message_id):
        """Verify the remote receipt against the immutable local attempt before projection."""
        from .evidence_transport import verify_child_receipt

        child = verify_child_receipt(envelope, context, agent_id=agent_id, message_id=message_id)
        if child is None:
            return None
        ref = context["delegation_ref"]
        with self._db(write=True) as db:
            stream = self._stream(db, stream_id)
            root = json.loads(stream["receipt"])
            if (
                stream["run_id"] != ref["caller_run_id"]
                or any(
                    context[k] != root[k] for k in ("root_run_id", "root_trace_ref", "root_span_id")
                )
                or json.loads(stream["producer"])["role"] != "main"
            ):
                raise ValueError("receipt conflicts with the caller stream")
            row = db.execute(
                "SELECT event FROM ev_fact WHERE stream_id=? "
                "AND event_type='a2a.delegation.started' "
                "AND json_extract(event,'$.delegation_ref')=?",
                (stream_id, _json(ref)),
            ).fetchone()
            if not row:
                raise ValueError("no matching recorded delegation")
            start = json.loads(row["event"])["data"]
            target = start["target"]
            if (
                start["delegation_span"] != context["delegation_span"]
                or agent_id != target["agent_id"]
                or target["version_id"] is not None
                and target["version_id"] != child["agent"]["version_id"]
            ):
                raise ValueError("receipt conflicts with the delegation target or span")
            result = self._append(
                db,
                stream,
                "a2a.child_run.linked",
                {"delegation_span": start["delegation_span"], "child_run": child},
                _json(["peer_child", ref, child["run_id"]]),
                ref,
                [],
                {},
                caller_projection=True,
            )
            self._merge_children(db, stream_id, _json(ref), [child["run_id"]], "partial")
            return result

    def _append(
        self,
        db: sqlite3.Connection,
        stream: sqlite3.Row,
        event_type: str,
        data: Wire,
        fact_key: str,
        delegation_ref: Wire | None,
        gaps: list[Wire],
        content: Wire,
        content_state: str = "complete",
        *,
        caller_projection: bool = False,
    ) -> Wire:
        stream_id = stream["stream_id"]
        if (
            not isinstance(fact_key, str)
            or not fact_key
            or (fact_key == "!close" and event_type != "run.evidence.closed")
        ):
            raise ValueError("invalid or reserved fact key")
        digest = hashlib.sha256(
            _json([event_type, data, delegation_ref, gaps, content, content_state]).encode()
        ).hexdigest()
        previous = db.execute(
            "SELECT * FROM ev_fact WHERE stream_id=? AND fact_key=?", (stream_id, fact_key)
        ).fetchone()
        if previous:
            if previous["digest"] != digest:
                raise ValueError("conflicting fact for existing idempotency key")
            return _reference(previous)
        if stream["closed"]:
            raise ValueError("evidence stream is closed")
        for gap in gaps:
            Missing.model_validate(gap)
        root = json.loads(stream["receipt"])
        producer = json.loads(stream["producer"])
        span_id = secrets.token_hex(8)
        while int(span_id, 16) == 0 or span_id == root["root_span_id"]:
            span_id = secrets.token_hex(8)
        evidence_span = {**root["root_trace_ref"], "span_id": span_id}
        data = dict(data)
        if event_type in _CONTENT_FIELDS:
            name, field = _CONTENT_FIELDS[event_type]
            if field in content:
                if data.get(name) is not None:
                    raise ValueError("use an external content ref or an evidence copy")
                data[name] = {"span_ref": evidence_span, "field": field, "state": content_state}
        EVENT_DATA[event_type].model_validate(data)
        self._validate_links(
            db, stream, event_type, data, delegation_ref, root, producer, caller_projection
        )
        if producer["agent"]["version_id"] is None:
            _gap(
                gaps,
                "version_unknown",
                "/producer/agent/version_id",
                "The runtime did not supply the producer version.",
            )
        if event_type in _CONTENT_FIELDS:
            name, _ = _CONTENT_FIELDS[event_type]
            ref = data[name]
            if ref is None or ref["state"] != "complete":
                state = "unavailable" if ref is None else ref["state"]
                _gap(gaps, f"content_{state}", f"/data/{name}", f"The recorded content is {state}.")
        seq = self._next_seq(db, stream_id)
        now_ns = time.time_ns()
        seconds, nanos = divmod(now_ns, 10**9)
        occurred_at = datetime.fromtimestamp(seconds, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%S")
        event = {
            "schema_version": "ksadk.collaboration.event/v2",
            "event_id": uuid.uuid4().hex,
            "stream_id": stream_id,
            "seq": seq,
            "occurred_at": f"{occurred_at}.{nanos:09d}Z",
            "root_run_id": root["root_run_id"],
            "root_trace_ref": root["root_trace_ref"],
            "producer": producer,
            "evidence_span": evidence_span,
            "delegation_ref": delegation_ref,
            "event_type": event_type,
            "data": data,
            "missing_evidence": gaps,
        }
        try:
            db.execute(
                "INSERT INTO ev_fact(event_id,stream_id,seq,event_type,fact_key,digest,event,"
                "content,timestamp_ns,parent_span_id,span_name) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                (
                    event["event_id"],
                    stream_id,
                    seq,
                    event_type,
                    fact_key,
                    digest,
                    _json(event),
                    _json(content),
                    now_ns,
                    root["root_span_id"],
                    event_type,
                ),
            )
        except sqlite3.IntegrityError as exc:
            raise ValueError("conflicting evidence event identity") from exc
        return {"event_id": event["event_id"], "stream_id": stream_id}

    @staticmethod
    def _next_seq(db: sqlite3.Connection, stream_id: str) -> int:
        return db.execute(
            "SELECT coalesce(max(seq),0)+1 FROM ev_fact WHERE stream_id=?", (stream_id,)
        ).fetchone()[0]

    @staticmethod
    def _validate_links(
        db: sqlite3.Connection,
        stream: sqlite3.Row,
        event_type: str,
        data: Wire,
        delegation: Wire | None,
        receipt: Wire,
        producer: Wire,
        caller_projection: bool,
    ) -> None:
        peer_parent = None
        if producer["role"] == "child" and producer["run_id"] == receipt["root_run_id"]:
            row = db.execute(
                "SELECT context FROM ev_peer_parent WHERE stream_id=?", (stream["stream_id"],)
            ).fetchone()
            peer_parent = json.loads(row["context"]) if row else None
        for name in ("root_span", "delegation_span", "consumer_span"):
            if name in data:
                if (
                    name == "delegation_span"
                    and event_type == "a2a.child_run.linked"
                    and peer_parent
                ):
                    if data[name] != peer_parent["delegation_span"]:
                        raise ValueError("child link conflicts with admitted parent span")
                    continue
                _same_project(stream, data[name])
        if event_type in _CONTENT_FIELDS:
            name, field = _CONTENT_FIELDS[event_type]
            if ref := data[name]:
                _same_project(stream, ref["span_ref"])
                if ref["field"] != field:
                    raise ValueError("content ref points to the wrong observation field")
        if event_type == "run.started":
            if (data["parent_delegation"] is None) != (producer["role"] == "main"):
                raise ValueError("run.started parent delegation conflicts with producer role")
            if peer_parent and data["parent_delegation"] != peer_parent["delegation_ref"]:
                raise ValueError("run.started conflicts with admitted parent delegation")
            if producer["role"] == "main" or peer_parent:
                expected_root = {**receipt["root_trace_ref"], "span_id": receipt["root_span_id"]}
                if data["root_span"] != expected_root:
                    raise ValueError("main run root span differs from its receipt")
            elif data["parent_delegation"]["caller_run_id"] != receipt["root_run_id"]:
                raise ValueError("parent delegation conflicts with root run")
        if event_type == "a2a.child_run.linked" and not caller_projection:
            child = data["child_run"]
            _same_project(stream, child["root_span"])
            row = db.execute(
                "SELECT event FROM ev_fact WHERE stream_id=? AND event_type='run.started'",
                (stream["stream_id"],),
            ).fetchone()
            start = json.loads(row["event"])["data"] if row else {}
            if (
                producer["role"] != "child"
                or start.get("parent_delegation") != delegation
                or child["root_span"] != start.get("root_span")
                or any(child[key] != producer[key] for key in ("run_id", "agent", "session_id"))
            ):
                raise ValueError("child link conflicts with actual run.started identity")
        elif delegation and delegation["caller_run_id"] != producer["run_id"]:
            raise ValueError("delegation caller conflicts with producer")
        if event_type == "a2a.result.consumed":
            ref = data["received_event"]
            row = db.execute(
                "SELECT event FROM ev_fact WHERE event_id=? AND stream_id=? "
                "AND event_type='a2a.result.received'",
                (ref["event_id"], stream["stream_id"]),
            ).fetchone()
            received = json.loads(row["event"]) if row else None
            if (
                not received
                or ref["stream_id"] != stream["stream_id"]
                or delegation != received["delegation_ref"]
                or data["output_id"] != received["data"]["output_id"]
            ):
                raise ValueError("consumed output does not match the received event")

    def close_run(
        self,
        stream_id: str,
        coverage: Wire,
        *,
        missing_evidence: Sequence[Wire] = (),
    ) -> Wire:
        """Atomically freeze fact collection and take an independent inventory snapshot."""
        with self._db(write=True) as db:
            return self._close(db, self._stream(db, stream_id), coverage, missing_evidence)

    def observe_model_inputs(self, stream_id: str) -> None:
        """Remember that a model-input hook covered part of this run."""
        with self._db(write=True) as db:
            self._stream(db, stream_id, writable=True)
            db.execute("INSERT OR IGNORE INTO ev_model_input_hook VALUES(?)", (stream_id,))

    def defer_close(
        self,
        stream_id: str,
        *,
        data: Wire,
        fact_key: str,
        coverage: Wire,
        missing_evidence: Sequence[Wire] = (),
        close_gaps: Sequence[Wire] = (),
        output_value: Any = UNSET,
        content_state: str = "complete",
        grace_seconds: float = 300,
    ) -> Wire:
        """Commit a terminal result with a recoverable deadline for outstanding local work."""
        if not 0 <= grace_seconds <= 300:
            raise ValueError("evidence close grace must be between 0 and 300 seconds")
        levels = Coverage.model_validate(coverage).model_dump()
        for gap in close_gaps:
            Missing.model_validate(gap)
        content = {} if output_value is UNSET else {"output": output_value}
        with self._db(write=True) as db:
            stream = self._stream(db, stream_id)
            ref = self._append(
                db,
                stream,
                "run.finished",
                data,
                fact_key,
                None,
                list(missing_evidence),
                content,
                content_state,
            )
            if not stream["closed"]:
                db.execute(
                    "INSERT OR IGNORE INTO ev_close_intent VALUES(?,?,?)",
                    (stream_id, _json(levels), time.time() + grace_seconds),
                )
                db.executemany(
                    "INSERT OR IGNORE INTO ev_gap VALUES(?,?, '')",
                    ((stream_id, _json(gap)) for gap in close_gaps),
                )
            return ref

    def close_expired(self, source_id: str, project_id: str) -> int:
        """Seal expired local collection windows, scoped to the active deployment."""
        with self._db() as db:
            expired = db.execute(
                "SELECT d.stream_id FROM ev_close_intent d JOIN ev_stream s USING(stream_id) "
                "WHERE d.deadline<=? AND s.source_id=? AND s.project_id=?",
                (time.time(), source_id, project_id),
            ).fetchall()
        count = 0
        for item in expired:
            stream_id = item["stream_id"]
            with self._db(write=True) as db:
                intent = db.execute(
                    "SELECT coverage FROM ev_close_intent WHERE stream_id=? AND deadline<=?",
                    (stream_id, time.time()),
                ).fetchone()
                if intent:
                    self._close(db, self._stream(db, stream_id), json.loads(intent["coverage"]), ())
                    count += 1
        return count

    def finish_and_close(
        self,
        stream_id: str,
        *,
        data: Wire,
        fact_key: str,
        coverage: Wire,
        missing_evidence: Sequence[Wire] = (),
        close_gaps: Sequence[Wire] = (),
        output_value: Any = UNSET,
        content_state: str = "complete",
    ) -> Wire:
        """Commit a terminal result and its close event as one durable transition."""
        content = {} if output_value is UNSET else {"output": output_value}
        with self._db(write=True) as db:
            stream = self._stream(db, stream_id)
            self._append(
                db,
                stream,
                "run.finished",
                data,
                fact_key,
                None,
                list(missing_evidence),
                content,
                content_state,
            )
            return self._close(db, stream, coverage, close_gaps)

    def _close(
        self,
        db: sqlite3.Connection,
        stream: sqlite3.Row,
        coverage: Wire,
        missing_evidence: Sequence[Wire],
    ) -> Wire:
        stream_id = stream["stream_id"]
        levels = Coverage.model_validate(coverage).model_dump()
        gaps = list(missing_evidence)
        if stream["closed"]:
            row = db.execute(
                "SELECT * FROM ev_fact WHERE stream_id=? AND event_type='run.evidence.closed'",
                (stream_id,),
            ).fetchone()
            return _reference(row)
        intent = db.execute(
            "SELECT coverage,deadline FROM ev_close_intent WHERE stream_id=?", (stream_id,)
        ).fetchone()
        if intent:
            saved = json.loads(intent["coverage"])
            for name, status in saved.items():
                if levels[name] == "complete" or status == "unsupported":
                    levels[name] = status
            if time.time() >= intent["deadline"]:
                for name, status in levels.items():
                    if status == "complete":
                        levels[name] = "partial"
                timeout_gap = {
                    "code": "close_window_expired",
                    "path": "/data/coverage",
                    "detail": "Local evidence collection exceeded its terminal grace period.",
                }
                if timeout_gap not in gaps:
                    gaps.append(timeout_gap)
        if db.execute(
            "SELECT 1 FROM ev_model_input_hook WHERE stream_id=?", (stream_id,)
        ).fetchone():
            levels["result_consumed"] = "partial"
        persisted = db.execute(
            "SELECT gap,dimension FROM ev_gap WHERE stream_id=? ORDER BY gap", (stream_id,)
        )
        known = {_json(gap) for gap in gaps}
        for row in persisted:
            if row["gap"] not in known:
                gaps.append(json.loads(row["gap"]))
                known.add(row["gap"])
            if levels.get(row["dimension"]) == "complete":
                levels[row["dimension"]] = "partial"
        manifest = [
            {
                "delegation_ref": json.loads(row["ref"]),
                "child_enumeration": row["enumeration"],
                "child_run_ids": json.loads(row["children"]),
            }
            for row in db.execute(
                "SELECT * FROM ev_attempt WHERE stream_id=? ORDER BY ref", (stream_id,)
            )
        ]
        spans = [
            json.loads(row["ref"])
            for row in db.execute(
                "SELECT ref FROM ev_span WHERE stream_id=? ORDER BY ref", (stream_id,)
            )
        ]

        def incomplete(dimension: str, code: str, path: str, detail: str) -> None:
            if levels[dimension] == "complete":
                levels[dimension] = "partial"
            _gap(gaps, code, path, detail)

        check_census(db, stream_id, manifest, incomplete)
        row = db.execute(
            "SELECT event FROM ev_fact WHERE stream_id=? AND event_type='run.started'",
            (stream_id,),
        ).fetchone()
        if not row or json.loads(row["event"])["data"]["root_span"] not in spans:
            incomplete(
                "business_spans",
                "root_span_inventory_missing",
                "/data/span_inventory",
                "The registered inventory does not establish the run root span.",
            )
        data = {
            "final_seq": self._next_seq(db, stream_id),
            "local_attempt_count": len(manifest),
            "delegation_manifest": manifest,
            "coverage": levels,
            "span_inventory": {"status": levels["business_spans"], "spans": spans},
        }
        ref = self._append(db, stream, "run.evidence.closed", data, "!close", None, gaps, {})
        db.execute("UPDATE ev_stream SET closed=1 WHERE stream_id=?", (stream_id,))
        db.execute("DELETE FROM ev_close_intent WHERE stream_id=?", (stream_id,))
        return ref

    def receipt_for_run(self, source_id: str, project_id: str, run_id: str) -> Wire | None:
        with self._db() as db:
            row = db.execute(
                "SELECT receipt FROM ev_stream WHERE source_id=? AND project_id=? AND run_id=?",
                (source_id, project_id, run_id),
            ).fetchone()
            return json.loads(row["receipt"]) if row else None

    def fact(self, stream_id: str, fact_key: str) -> Wire | None:
        with self._db() as db:
            row = db.execute(
                "SELECT event FROM ev_fact WHERE stream_id=? AND fact_key=?", (stream_id, fact_key)
            ).fetchone()
            return json.loads(row["event"]) if row else None

    def events(self, stream_id: str) -> list[Wire]:
        with self._db() as db:
            return [
                json.loads(row["event"])
                for row in db.execute(
                    "SELECT event FROM ev_fact WHERE stream_id=? ORDER BY seq", (stream_id,)
                )
            ]

    def delivery(self, event_ref: Wire) -> str:
        """Return pending, accepted or rejected. Accepted is the collector's acknowledgement."""
        return self.delivery_info(event_ref)["status"]

    def delivery_info(self, event_ref: Wire) -> Wire:
        with self._db() as db:
            row = db.execute(
                "SELECT delivery AS status,detail,attempts FROM ev_fact "
                "WHERE stream_id=? AND event_id=?",
                (event_ref["stream_id"], event_ref["event_id"]),
            ).fetchone()
            if not row:
                raise KeyError("unknown evidence event")
            return dict(row)

    def ready_ids(self, limit: int, source_id: str | None, project_id: str | None) -> list[str]:
        with self._db() as db:
            now = time.time()
            query = (
                "SELECT f.event_id FROM ev_fact f JOIN ev_stream s USING(stream_id) "
                "WHERE f.delivery='pending' AND f.next_try<=? AND f.lease_until<=?"
            )
            args: list[Any] = [now, now]
            if source_id is not None:
                query += " AND s.source_id=? AND s.project_id=?"
                args += [source_id, project_id]
            rows = db.execute(query + " ORDER BY f.attempts,f.rowid LIMIT ?", (*args, limit))
            return [row["event_id"] for row in rows]

    def claim(self, event_id: str, lease_seconds: float) -> sqlite3.Row | None:
        """Lease one request so other drainers skip it. A lost sender's lease expires."""
        with self._db(write=True) as db:
            now = time.time()
            return db.execute(
                "UPDATE ev_fact SET lease=?,lease_until=?,attempts=attempts+1 WHERE event_id=? "
                "AND delivery='pending' AND next_try<=? AND lease_until<=? RETURNING *",
                (uuid.uuid4().hex, now + lease_seconds, event_id, now, now),
            ).fetchone()

    def settle(self, row: sqlite3.Row, status: str, detail: str, delay: float = 0) -> None:
        with self._db(write=True) as db:
            db.execute(
                "UPDATE ev_fact SET delivery=?,detail=?,lease=NULL,lease_until=0,next_try=? "
                "WHERE event_id=? AND lease=?",
                (status, detail, time.time() + delay, row["event_id"], row["lease"]),
            )
