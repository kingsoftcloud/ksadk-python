"""Keep opaque LangGraph snapshots out of chat manifests and display chunks."""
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


# Storage-only reference inside the producer payload. Keep the original producer
# seq there: the flattened runtime fact has the independently assigned session seq.
_SNAPSHOT_REF = {"$ksadk": "runtime_event.snapshot.v1"}


def postgres_snapshot_content(event: SessionEvent) -> dict | None:
    """Share only a canonical, hidden graph snapshot in a newly packed kernel event."""
    if event.event_type not in _SNAPSHOTS or compact_history_state(event) is event:
        return None
    envelope = event.content.get("session_event")
    runtime = event.content.get("runtime_event")
    if (not isinstance(envelope, dict) or envelope.get("family") != "runtime"
            or not isinstance(runtime, dict)):
        return None
    payload = envelope.get("payload")
    if (not isinstance(payload, dict) or not isinstance(runtime.get("snapshot"), dict)
            or payload.get("snapshot") != runtime["snapshot"]):
        return None
    return {**event.content, "session_event": {
        **envelope, "payload": {**payload, "snapshot": _SNAPSHOT_REF},
    }}


def restore_postgres_snapshot(content: dict) -> dict:
    """Rehydrate the generic envelope for raw SessionService consumers."""
    envelope = content.get("session_event")
    if not isinstance(envelope, dict) or envelope.get("family") != "runtime":
        return content
    payload = envelope.get("payload")
    if not isinstance(payload, dict) or payload.get("snapshot") != _SNAPSHOT_REF:
        return content
    runtime = content.get("runtime_event")
    if not isinstance(runtime, dict) or not isinstance(runtime.get("snapshot"), dict):
        raise ValueError("missing runtime snapshot for shared graph state")
    return {**content, "session_event": {
        **envelope, "payload": {**payload, "snapshot": runtime["snapshot"]},
    }}


def postgres_raw_content_sql() -> str:
    """Apply the same expansion before slicing raw JSON by character offset."""
    return """CASE WHEN content_json #> '{session_event,payload,snapshot}' =
                        '{"$ksadk":"runtime_event.snapshot.v1"}'::jsonb
                   AND content_json #>> '{session_event,family}' = 'runtime'
                   AND jsonb_typeof(content_json #> '{runtime_event,snapshot}') = 'object'
              THEN jsonb_set(content_json, '{session_event,payload,snapshot}',
                             content_json #> '{runtime_event,snapshot}')
              ELSE content_json END"""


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
