"""Compact opaque LangGraph snapshots only on the chat item manifest path."""
from __future__ import annotations

from dataclasses import replace

from ksadk.sessions.base import SessionEvent

_SNAPSHOTS = ("item.completed", "item.snapshot_replaced")
_HEADER = ("schema_version", "event_type", "event_id", "seq", "timestamp", "run_id",
           "run_seq", "scope_id", "parent_scope_id", "item_id", "item_kind")


def compact_history_state(event: SessionEvent) -> SessionEvent:
    if event.event_type not in _SNAPSHOTS:
        return event
    content = event.content
    if not isinstance(content, dict):
        return event
    envelope = content.get("session_event") or {}
    if isinstance(envelope, dict) and envelope.get("family") == "workflow":
        payload = envelope.get("payload")
        frozen = payload.get("legacy_history_event") if isinstance(payload, dict) else None
        if not isinstance(frozen, dict) or frozen.get("EventType") != event.event_type:
            return event
        content = frozen.get("Content")
    if not isinstance(content, dict):
        return event
    frame = content.get("runtime_event")
    envelope = content.get("session_event")
    if frame is None and isinstance(envelope, dict) and envelope.get("family") == "runtime":
        frame = envelope.get("payload")
    if not isinstance(frame, dict):
        return event
    source = frame.get("source")
    meta = source.get("metadata") if isinstance(source, dict) else None
    if not isinstance(meta, dict):
        return event
    visibility = meta.get("conversation_visibility")
    if visibility is None:
        visibility = meta.get("visibility")
    if (frame.get("schema_version") != 2 or frame.get("event_type") != event.event_type
            or frame.get("item_kind") != "data" or source.get("framework") != "langgraph"
            or meta.get("channel") not in ("values", "updates") or visibility not in ("internal", "hidden")
            or source.get("protocol") not in (None, "") or meta.get("protocol") not in (None, "")):
        return event
    light = {key: frame[key] for key in _HEADER if key in frame}
    light.update(source={"framework": "langgraph", "metadata": {
        "channel": meta["channel"], "conversation_visibility": visibility}}, snapshot={"parts": []})
    return replace(event, content={"runtime_event": light}, metadata={}, state_delta={})


def history_state_sql(*, postgres: bool) -> str:
    """Return a small canonical envelope or NULL, before charging the page budget.

    Input is a bounded candidate row. A workflow import keeps its original
    event type and nests the canonical body inside the frozen legacy record.
    """
    obj = "jsonb_build_object" if postgres else "json_object"

    def field(expr: str, path: str, *, text: bool = False) -> str:
        if postgres:
            op = "#>>" if text else "#>"
            return f"{expr}{op}'{{{path.replace('.', ',')}}}'"
        return f"json_extract({expr}, '$.{path}')"

    def object_at(expr: str, path: str) -> str:
        value = field(expr, path)
        if postgres:
            return value
        # SQLite decodes string scalars. Feeding one back to json_extract
        # would parse arbitrary extension text as JSON and fail the page.
        return f"CASE WHEN json_type({expr}, '$.{path}')='object' THEN {value} END"

    def scalar(path: str) -> str:
        return field("frame", path, text=True)

    imported = "session_event.payload.legacy_history_event"
    body = f"""CASE WHEN {field("content_json", "session_event.family", text=True)}='workflow'
               THEN CASE WHEN {field("content_json", imported + ".EventType", text=True)}=event_type
                         THEN {object_at("content_json", imported + ".Content")} END
               ELSE content_json END"""
    frame = f"""coalesce({object_at("body", "runtime_event")},
                    CASE WHEN {field("body", "session_event.family", text=True)}='runtime'
                         THEN {object_at("body", "session_event.payload")} END)"""
    visibility = f"coalesce({scalar('source.metadata.conversation_visibility')}, {scalar('source.metadata.visibility')})"
    fields = ", ".join(f"'{key}', {field('frame', key)}" for key in _HEADER)
    channel = scalar("source.metadata.channel")
    source = f"{obj}('framework','langgraph','metadata',{obj}('channel',{channel},'conversation_visibility',{visibility}))"
    empty = "'[]'::jsonb" if postgres else "json('[]')"
    light = f"{obj}('runtime_event',{obj}({fields},'source',{source},'snapshot',{obj}('parts',{empty})))"
    barrier = "OFFSET 0" if postgres else "LIMIT -1 OFFSET 0"
    version = "'2'::jsonb" if postgres else "2"
    return f"""CASE WHEN event_type IN ('item.completed','item.snapshot_replaced') THEN (
        SELECT CASE WHEN {field('frame','schema_version')}={version} AND {scalar('event_type')}=event_type
          AND {scalar('item_kind')}='data' AND {scalar('source.framework')}='langgraph'
          AND {channel} IN ('values','updates') AND {visibility} IN ('internal','hidden')
          AND coalesce({scalar('source.protocol')},'')='' AND coalesce({scalar('source.metadata.protocol')},'')=''
          THEN {light} END
        FROM (SELECT {frame} AS frame FROM (SELECT {body} AS body {barrier}) AS original {barrier}) AS canonical
    ) END"""
