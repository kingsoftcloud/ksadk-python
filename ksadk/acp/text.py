"""Adapt public canonical messages to ACP's append-only text chunks."""

from __future__ import annotations

from uuid import uuid4

from ksadk.conversations.projector import project_conversation_item
from ksadk.events.canonical import (
    ItemCompleted,
    ItemFailed,
    ItemStarted,
    ItemUpdated,
    RunCompleted,
    parse_runtime_event,
)
from ksadk.events.content import TextContent
from ksadk.kernel.contracts import SessionEventEnvelope


class ReplyText:
    """Keep delta/snapshot reconciliation local to a single prompt."""

    def __init__(self) -> None:
        self.sent: dict[tuple[str, str], list[str]] = {}
        self.replacing: set[tuple[str, str]] = set()
        self.closed: set[tuple[str, str]] = set()
        self.seen: set[str] = set()
        self.last: tuple[str, str] | None = None
        self._ids: dict[tuple[str, str], str] = {}
        self._children: dict[tuple[str, str, str, str], tuple[TextContent, ...]] = {}

    @property
    def message_id(self) -> str:
        """Use one opaque ACP ID for all chunks of a visible message."""
        assert self.last is not None
        if self.last not in self._ids:
            self._ids[self.last] = uuid4().hex
        return self._ids[self.last]

    def _delegated_answer(self, event: SessionEventEnvelope) -> str:
        """Only a completed root can select a public child snapshot for delivery."""
        if self.last is not None or not self._children:
            return ""
        final = parse_runtime_event(event.payload)
        if (
            not isinstance(final, RunCompleted)
            or final.source.framework != "langgraph"
            or final.parent_scope_id
            or final.source.metadata.get("namespace")
            or final.source.metadata.get("parent_run_id")
            or len(final.output_refs) != 1
            or project_conversation_item(final, session_id=event.session_id).visibility != "public"
        ):
            return ""
        ref = final.output_refs[0]
        key = event.session_id, final.run_id, ref.scope_id, ref.item_id
        parts = self._children.get(key, ())
        text = "".join(p.text for p in parts if ref.part_id is None or p.part_id == ref.part_id)
        if text:
            self.last = ref.scope_id, ref.item_id
        return text

    def append(self, event: SessionEventEnvelope) -> str:
        payload = event.payload
        if event.family != "runtime" or payload.get("run_id") != event.run_id:
            return ""
        if event.event_type == "run.completed":
            return self._delegated_answer(event)
        if payload.get("item_kind") != "message":
            return ""
        native = parse_runtime_event(payload)
        key = native.scope_id, native.item_id
        if key in self.closed or native.event_id in self.seen:
            return ""
        self.seen.add(native.event_id)
        item = project_conversation_item(native, session_id=event.session_id)
        metadata = native.source.metadata
        if (
            item.visibility != "public"
            or metadata.get("parent_run_id")
            or metadata.get("native_item_kind") == "userMessage"
            or metadata.get("role") not in (None, "assistant", "model", "ai")
            or payload.get("phase") not in (None, "final_answer")
        ):
            self.closed.add(key)
            return ""
        child = event.session_id, native.run_id, native.scope_id, native.item_id
        if native.parent_scope_id or metadata.get("namespace") or child in self._children:
            # Never forward subgraph deltas. Retain only text from a public
            # final-answer lane with a matching start and completed snapshot.
            if (
                not native.parent_scope_id
                or not metadata.get("namespace")
                or native.source.framework != "langgraph"
                or item.kind != "assistant_text"
            ):
                self.closed.add(key)
            elif isinstance(native, ItemStarted) and native.phase == "final_answer":
                self._children[child] = ()
            elif isinstance(native, ItemCompleted) and child in self._children:
                self.closed.add(key)
                self._children[child] = tuple(
                    p for p in native.snapshot.parts if isinstance(p, TextContent)
                )
            return ""
        if isinstance(native, ItemFailed):
            self.closed.add(key)
            self.replacing.discard(key)
            # A local model can fail after a visible prefix and the graph can
            # recover. ACP cannot retract that prefix. Never send error details.
            if self.sent.pop(key, None):
                self.last = key
                return "\n\n[Response interrupted.]"
            return ""
        if item.kind != "assistant_text":
            self.closed.add(key)
            return ""
        if item.operation == "replace":
            # LangGraph allocates an empty text part before the first token.
            # It replaces no visible content. Later clears are real revisions.
            if (
                key not in self.sent
                and isinstance(native, ItemUpdated)
                and native.source.framework == "langgraph"
                and metadata.get("channel") == "messages"
                and isinstance(native.update, TextContent)
                and not native.update.text
            ):
                return ""
            # Replacements are mutable until the completed snapshot. ACP v1
            # has no message-replace primitive, so don't replay every rewrite.
            self.replacing.add(key)
            return ""
        text = item.payload.get("text")
        if isinstance(native, (ItemStarted, ItemCompleted)):
            snapshot = native.initial if isinstance(native, ItemStarted) else native.snapshot
            if snapshot:
                text = "".join(p.text for p in snapshot.parts if isinstance(p, TextContent))
        if isinstance(native, ItemCompleted):
            self.closed.add(key)
            self.replacing.discard(key)
            previous = "".join(self.sent.pop(key, []))
            if not text:
                return ""
            if previous and not text.startswith(previous):
                self.last = key
                return "\n\n" + text
            text = text[len(previous) :]
        else:
            if key in self.replacing or not text:
                return ""
            self.sent.setdefault(key, []).append(text)
        if not text:
            return ""
        prefix = "\n\n" if self.last is not None and self.last != key else ""
        self.last = key
        return prefix + text
