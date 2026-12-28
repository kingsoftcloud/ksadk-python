"""Bind hosted chat feedback to one durable, public assistant snapshot."""

from __future__ import annotations

import logging
from collections.abc import Mapping, Sequence
from typing import Any

from ksadk.events.canonical import ItemCompleted, ItemStarted, RunCompleted, RuntimeEvent
from ksadk.events.content import TextContent

_KEY = "ksadk_feedback"
logger = logging.getLogger(__name__)


def feedback_target(event: dict, seq: int) -> int | None:
    """Read only a versioned backward reference on a successful root terminal."""
    if (event.get("event_type") != "run.completed" or event.get("status") != "completed"
            or event.get("parent_scope_id") or not event.get("run_id")):
        return None
    source = event.get("source")
    meta = source.get("metadata") if isinstance(source, dict) else None
    mark = meta.get(_KEY) if isinstance(meta, dict) else None
    if not isinstance(mark, dict) or type(mark.get("version")) is not int or mark["version"] != 1:
        return None
    target = mark.get("assistant_seq")
    return target if type(target) is int and 0 < target < seq else None


def feedback_candidates(rows: Sequence[Mapping[str, Any]], session_id: str) -> tuple[dict, set]:
    """Find eligible rows and completed runs inside one authorized history window."""
    answers = {}
    finished = set()
    for i, row in enumerate(rows):
        run, seq = row.get("InvocationId"), row.get("SeqId")
        if not isinstance(run, str) or not run or type(seq) is not int or row.get("SessionId") != session_id:
            continue
        content = row.get("Content")
        frame = content.get("runtime_event") if isinstance(content, Mapping) else None
        if row.get("EventType") == "item.completed" and (
            (isinstance(frame, dict) and frame.get("item_kind") == "message" and frame.get("run_id") == run)
            or "Content" not in row
        ):
            answers[run, seq] = i
        elif (row.get("EventType") == "run.completed" and isinstance(frame, dict)
              and frame.get("run_id") == run and not frame.get("parent_scope_id")):
            finished.add(run)
    return answers, finished


def feedback_rows(rows: Sequence[Mapping[str, Any]], session_id: str) -> list[Mapping[str, Any]]:
    """Never assign an ID by proximity. Copy only the chosen assistant row."""
    answers, _ = feedback_candidates(rows, session_id)
    result = list(rows)
    for row in rows:
        if row.get("EventType") != "run.completed" or row.get("SessionId") != session_id:
            continue
        content = row.get("Content")
        frame = content.get("runtime_event") if isinstance(content, Mapping) else None
        run, seq = row.get("InvocationId"), row.get("SeqId")
        if not isinstance(frame, dict) or not isinstance(run, str) or frame.get("run_id") != run or type(seq) is not int:
            continue
        index = answers.get((run, feedback_target(frame, seq)))
        if index is not None:
            item = rows[index]
            metadata = item.get("Metadata") or {}
            if isinstance(metadata, Mapping) and not (metadata.get("response_id") or metadata.get("ResponseId")):
                result[index] = {**item, "Metadata": {**metadata, "response_id": run}}
    return result


def without_feedback(event: RuntimeEvent) -> RuntimeEvent:
    if _KEY not in event.source.metadata:
        return event
    metadata = dict(event.source.metadata)
    del metadata[_KEY]
    return event.model_copy(update={"source": event.source.model_copy(update={"metadata": metadata})})


class FeedbackTarget:
    """Per execution. Retain identities, never bodies, and trust only committed seqs."""

    def __init__(self, run_id: str, enabled: bool):
        self.run_id = run_id
        self.enabled = enabled
        self._excluded: set[tuple[str, str]] = set()
        self._answers: dict[tuple[str, str], tuple[int, set[str], bool]] = {}

    def observe(self, event: RuntimeEvent) -> None:
        if (not self.enabled or not isinstance(event, (ItemStarted, ItemCompleted))
                or event.run_id != self.run_id or event.item_kind != "message" or event.seq <= 0):
            return
        key = (event.scope_id, event.item_id)
        meta = event.source.metadata
        hidden = meta.get("conversation_visibility", meta.get("visibility")) in ("hidden", "internal", "private")
        self._answers.pop(key, None)
        if isinstance(event, ItemStarted):
            self._excluded.discard(key)
            if event.phase == "commentary" or hidden or meta.get("native_item_kind") == "userMessage":
                self._excluded.add(key)
            return
        if (key in self._excluded or hidden or meta.get("native_item_kind") not in (None, "", "agentMessage")
                or meta.get("role") in ("user", "tool", "system") or meta.get("phase") == "commentary"):
            return
        parts = {p.part_id for p in event.snapshot.parts if isinstance(p, TextContent) and p.text.strip()}
        if parts:
            self._answers[key] = (event.seq, parts, event.parent_scope_id is None)

    def prepare(self, event: RuntimeEvent) -> RuntimeEvent:
        event = without_feedback(event)
        if (not self.enabled or not isinstance(event, RunCompleted)
                or event.run_id != self.run_id or event.parent_scope_id):
            return event
        seq = None
        if event.output_refs:
            for ref in reversed(event.output_refs):
                hit = self._answers.get((ref.scope_id, ref.item_id))
                if hit and (ref.part_id is None or ref.part_id in hit[1]):
                    seq = hit[0]
                    break
        else:
            seq = max((n for n, _, root in self._answers.values() if root), default=None)
        if seq is None:
            logger.debug("No public completed assistant text for hosted feedback")
            return event
        metadata = {**event.source.metadata, _KEY: {"version": 1, "assistant_seq": seq}}
        return event.model_copy(update={"source": event.source.model_copy(update={"metadata": metadata})})
