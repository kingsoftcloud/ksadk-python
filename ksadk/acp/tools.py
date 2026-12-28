"""Expose public tool execution status independently of approval decisions."""

from __future__ import annotations

from collections.abc import Iterator
from uuid import uuid4

from acp.schema import ToolCallProgress, ToolCallStart

from ksadk.conversations.projector import project_conversation_item
from ksadk.events.canonical import ItemCompleted, ItemFailed, ItemStarted, parse_runtime_event
from ksadk.events.content import ToolResultContent
from ksadk.kernel.contracts import SessionEventEnvelope


class ToolExecutions:
    """Follow LangGraph's tools channel, never the model's proposed calls."""

    def __init__(self) -> None:
        self._seen: set[tuple[str, str]] = set()
        self._active: dict[tuple[str, str], tuple[str, str, str]] = {}

    def update(self, event: SessionEventEnvelope) -> ToolCallStart | ToolCallProgress | None:
        data = event.payload
        if (
            event.family != "runtime"
            or event.event_type not in ("item.started", "item.completed", "item.failed")
            or data.get("item_kind") != "tool_result"
            or data.get("parent_scope_id")
            or data.get("run_id") != event.run_id
        ):
            return None
        native = parse_runtime_event(data)
        source = native.source
        meta = source.metadata
        if (
            source.framework != "langgraph"
            or meta.get("channel") != "tools"
            or meta.get("namespace")
            or meta.get("parent_run_id")
            or not source.native_item_id
        ):
            return None
        # An interrupted call can resume with the same provider call ID but
        # a distinct execution item. Its arguments and output stay local.
        key = native.scope_id, native.item_id
        visible = (
            project_conversation_item(native, session_id=event.session_id).visibility == "public"
        )
        if isinstance(native, ItemStarted):
            if key in self._seen:
                return None
            self._seen.add(key)
            name = meta.get("tool_name")
            if not visible or not isinstance(name, str) or not name.strip():
                return None
            token = uuid4().hex
            self._active[key] = (token, source.native_item_id, name)
            return ToolCallStart(tool_call_id=token, title=name, status="in_progress", kind="other")

        if not visible or key not in self._active:
            return None
        token, call_id, _ = self._active[key]
        if source.native_item_id != call_id:
            return None
        if isinstance(native, ItemCompleted):
            result = next(
                (
                    part
                    for part in native.snapshot.parts
                    if isinstance(part, ToolResultContent) and part.call_id == call_id
                ),
                None,
            )
            if result is None:
                return None
            failed = result.is_error
        elif isinstance(native, ItemFailed):
            failed = True
        else:
            return None
        del self._active[key]
        return ToolCallProgress(tool_call_id=token, status="failed" if failed else "completed")

    def finish(self) -> Iterator[ToolCallProgress]:
        # ACP v1 has no cancelled tool status. A stopped run may already
        # have written data, so never claim the operation was rolled back.
        for token, _, name in self._active.values():
            yield ToolCallProgress(
                tool_call_id=token, title=f"{name} (outcome unconfirmed)", status="failed"
            )
        self._active.clear()
