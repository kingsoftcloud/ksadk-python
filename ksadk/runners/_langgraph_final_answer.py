"""Complete explicit graph answers that have no model-message stream."""

import time
from collections.abc import Mapping

from ksadk.events.canonical import ItemCompleted, ItemStarted, OutputRef
from ksadk.events.content import ContentSnapshot, DataContent, TextContent
from ksadk.events.identity import stable_event_id, stable_item_id
from ksadk.runners._langgraph_output import extract_output


class AnswerWrites:
    """Track ownership before whole-message snapshots are made internal."""

    def __init__(self) -> None:
        self.fields: set[str] = set()
        self.has_root_updates = False
        self.private_ids: set[str | None] = set()
        self.child_scopes: set[str] = set()

    def observe(self, event) -> None:
        metadata = event.source.metadata
        if isinstance(event, ItemStarted) and event.item_kind == "message":
            if event.parent_scope_id or metadata.get("namespace"):
                self.child_scopes.add(event.scope_id)
            visibility = metadata.get("conversation_visibility", metadata.get("visibility"))
            if visibility in {"internal", "hidden"}:
                self.private_ids.add(event.source.native_item_id)
        if not (
            isinstance(event, ItemCompleted)
            and event.item_kind == "data"
            and metadata.get("channel") == "updates"
            and metadata.get("namespace") == []
        ):
            return
        # A node returning {} also emits an update. Values snapshots alone
        # cannot distinguish an inherited answer from an intentional repeat.
        self.has_root_updates = True
        self.fields.update(
            field
            for part in event.snapshot.parts
            if isinstance(part, DataContent) and isinstance(part.data, Mapping)
            for node, update in part.data.items()
            if node != "__metadata__" and isinstance(update, Mapping)
            for field in ("output", "answer", "messages")
            if field in update
        )

    def visible_state(self, state, *, needs_recovery: bool):
        if not isinstance(state, Mapping):
            return {} if needs_recovery else state
        # Keep output-only graph wrappers that provide no updates channel.
        fields = self.fields if self.has_root_updates or needs_recovery else state
        current = {key: state[key] for key in ("output", "answer", "messages")
                   if key in fields and key in state}
        messages = current.get("messages")
        if self.private_ids and isinstance(messages, (list, tuple)) and messages:
            last = messages[-1]
            message_id = last.get("id") if isinstance(last, Mapping) else getattr(last, "id", None)
            if not isinstance(message_id, str) or message_id in self.private_ids:
                del current["messages"]
        return current


def final_answer(
    state, projection, context, scope_id, source, *, writes, needs_recovery,
):
    """Return additional answer events and the authoritative final output refs."""
    completed = [
        item for item in projection.items
        if item.item_kind == "message"
        and item.phase == "final_answer"
        and item.status == "completed"
    ]
    root_refs = tuple(
        OutputRef(scope_id=item.scope_id, item_id=item.item_id)
        for item in completed if item.scope_id not in writes.child_scopes
    )
    if root_refs and not needs_recovery:
        return (), root_refs
    if completed and not writes.has_root_updates:
        return (), root_refs
    current = writes.visible_state(state, needs_recovery=needs_recovery)
    if needs_recovery:
        # A canceled internal model may coexist with a valid current answer.
        # The final state alone cannot tell an inherited output from a recovery
        # write (and an explicit write may legitimately repeat the old value).
        explicit = {key: current[key] for key in ("output", "answer") if key in current}
        text = extract_output(explicit)
        if not text and not root_refs:
            text = extract_output({"messages": current.get("messages")})
    else:
        text = extract_output(current)
    if not text:
        return (), root_refs
    # A child by itself is a trace. Only reuse a public child item when
    # the root wrote its exact answer. Otherwise publish the root's text.
    matches = [
        item for item in completed
        if item.scope_id in writes.child_scopes
        and "".join(p.text for p in item.parts if isinstance(p, TextContent)) == text
    ]
    if len(matches) == 1 and not root_refs:
        child = matches[0]
        return (), (OutputRef(scope_id=child.scope_id, item_id=child.item_id),)
    item_id = stable_item_id(
        "langgraph", context.run_id, "explicit-answer", context.publication_epoch or "initial"
    )
    content = ContentSnapshot(parts=(TextContent(part_id="answer", text=text),))
    common = dict(
        schema_version=2,
        timestamp=time.time(),
        run_id=context.run_id,
        scope_id=scope_id,
        source=source,
        item_id=item_id,
        item_kind="message",
    )
    events = (
        ItemStarted(
            **common,
            phase="final_answer",
            seq=context.allocate_placeholder_seq(),
            event_id=stable_event_id(
                "langgraph", scope_id, item_id, "item.started", "answer", item_id, 0
            ),
        ),
        ItemCompleted(
            **common,
            snapshot=content,
            seq=context.allocate_placeholder_seq(),
            event_id=stable_event_id(
                "langgraph", scope_id, item_id, "item.completed", "answer", item_id, 0
            ),
        ),
    )
    return events, (OutputRef(scope_id=scope_id, item_id=item_id),)
