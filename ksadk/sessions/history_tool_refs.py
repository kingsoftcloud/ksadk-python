"""Small, identity-only hints for retrieving a deferred tool event's body."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from ksadk.sessions.base import SessionEvent


@dataclass
class DeferredToolEvent(SessionEvent):
    """Read-only projection. Neither the hint nor the full body is persisted here."""

    tool_ref: dict | None = None


def with_tool_ref(event: SessionEvent, facts: dict) -> SessionEvent:
    ref = tool_ref(event.event_type, facts)
    return DeferredToolEvent(**vars(event), tool_ref=ref) if ref else event


# Each entry lists a single scalar in the persisted envelope. Never copy arbitrary
# JSON values (notably error messages, arguments or results) into the manifest.
_FIELDS = {
    "legacy": {
        "id": "m.call_id", "old_id": "m.tool_call_id", "receipt": "m.tool_receipt.tool_call_id",
        "name": "m.tool_name", "scope": "m.runtime_scope_id", "error": "m.tool_is_error",
        "ok": "m.tool_output.ok",
    },
    "v1": {
        "id": "p.call_id", "name": "p.name", "scope": "p.scope_id",
        "meta_scope": "m.runtime_scope_id", "error": "p.is_error", "ok": "p.result.ok",
        "has_error": "p.error",
    },
    "v2": {
        "kind": "f.item_kind", "part_kind": "t.content_type", "id": "t.call_id", "name": "t.name",
        "source_name": "f.source.metadata.tool_name", "scope": "f.scope_id",
        "parent": "f.parent_scope_id", "error": "t.is_error", "ok": "t.result.ok",
        "native": "f.source.native_item_id", "framework": "f.source.framework",
        "visibility": "f.source.metadata.conversation_visibility",
        "old_visibility": "f.source.metadata.visibility",
    },
}
_TYPES = {
    "legacy": ("tool_call", "tool_result"),
    "v1": ("tool.call.begin", "tool.call.end"),
    "v2": ("item.started", "item.updated", "item.completed"),
}


def _scalar(value: Any, key: str):
    if key in ("ok", "error"):
        return value if isinstance(value, bool) else None
    if key == "has_error":
        return bool(value)
    return value if isinstance(value, str) and 0 < len(value) <= 256 else None


def _field(obj: Any, path: str):
    for key in path.split("."):
        if not isinstance(obj, dict):
            return None
        obj = obj.get(key)
    return obj


def tool_facts(event_type: str, content: dict, metadata: dict) -> dict:
    family = next((name for name, types in _TYPES.items() if event_type in types), None)
    if family is None:
        return {}
    if _field(content, "session_event.family") == "workflow":
        frozen = _field(content, "session_event.payload.legacy_history_event")
        if isinstance(frozen, dict) and frozen.get("EventType") == event_type:
            content, metadata = frozen.get("Content"), frozen.get("Metadata")
    frame = _field(content, "runtime_event")
    part = None
    if isinstance(frame, dict):
        if event_type == "item.updated":
            part = frame.get("update")
        else:
            stage = "initial" if event_type == "item.started" else "snapshot"
            parts = _field(frame, stage + ".parts")
            if isinstance(parts, list):
                part = next((p for p in parts if isinstance(p, dict)
                             and p.get("content_type") == frame.get("item_kind")), None)
    data = {"m": metadata, "p": _field(content, "payload"), "f": frame, "t": part}
    facts = {key: _scalar(_field(data, path), key) for key, path in _FIELDS[family].items()}
    if event_type == "item.started":
        facts["empty_initial"] = _field(frame, "initial.parts") in (None, [])
    return facts


def tool_ref(event_type: str, facts: dict) -> dict | None:
    if not facts or (facts.get("visibility") or facts.get("old_visibility")) in ("hidden", "internal"):
        return None
    if event_type in _TYPES["v2"]:
        kind = facts.get("kind")
        if kind not in ("tool_call", "tool_result") or (
            kind == "tool_result" and event_type != "item.completed"
        ):
            return None
        if event_type == "item.updated" and facts.get("part_kind") != kind:
            return None
        is_result = kind == "tool_result"
    else:
        is_result = event_type in ("tool_result", "tool.call.end")
    call_id = facts.get("id") or facts.get("old_id") or facts.get("receipt")
    if (event_type == "item.started" and facts.get("empty_initial")
            and facts.get("framework") == "langgraph" and facts.get("source_name")):
        call_id = facts.get("native")
    if not call_id:
        return None
    failed = bool(facts.get("error") or facts.get("has_error") or facts.get("ok") is False)
    ref = {"Kind": "result" if is_result else "call", "CallId": call_id,
           "Status": ("error" if failed else "completed") if is_result else "running"}
    for key, value in (("Name", facts.get("name") or facts.get("source_name")),
                       ("ScopeId", facts.get("scope") or facts.get("meta_scope")),
                       ("ParentScopeId", facts.get("parent"))):
        if value:
            ref[key] = value
    return ref


def _sql_value(path: str, key: str, pg: bool) -> str:
    root, *fields = path.split(".")
    if pg:
        expr = f"{root} #> '{{{','.join(fields)}}}'"
        if key == "has_error":
            return f"({expr} NOT IN ('null', 'false', '0', '\"\"', '{{}}', '[]'))"
        if key in ("ok", "error"):
            return f"CASE WHEN jsonb_typeof({expr})='boolean' THEN {expr} END"
        # Check only a scalar of the right type. Ignore malformed large IDs.
        return (f"CASE WHEN jsonb_typeof({expr})='string' AND "
                f"length({root} #>> '{{{','.join(fields)}}}') BETWEEN 1 AND 256 THEN {expr} END")
    field = f"'$.{'.'.join(fields)}'"
    expr = f"json_extract({root},{field})"
    typ = f"json_type({root},{field})"
    if key == "has_error":
        return f"CASE WHEN {expr} NOT IN ('', '[]', '{{}}', 0) THEN 1 END"
    if key in ("ok", "error"):
        return f"CASE WHEN {typ} IN ('true','false') THEN json({typ}) END"
    return f"CASE WHEN {typ}='text' AND instr({expr},char(0))=0 AND length({expr}) BETWEEN 1 AND 256 THEN {expr} END"


def postgres_tool_facts_body() -> str:
    # Materialize each envelope/part at most once. Inlining nested SQL
    # expressions multiplies JSONB traversal on multi-megabyte tool results.
    returns = {}
    for family, entries in _FIELDS.items():
        pairs = ", ".join(f"'{key}', {_sql_value(path, key, True)}" for key, path in entries.items())
        if family == "v2":
            pairs += ", 'empty_initial', event_type='item.started' AND (parts IS NULL OR parts='[]'::jsonb)"
        returns[family] = f"RETURN jsonb_strip_nulls(jsonb_build_object({pairs}));"
    return f"""
        DECLARE m jsonb := metadata_json;
                c jsonb := content_json;
                p jsonb;
                f jsonb;
                t jsonb;
                parts jsonb;
                frozen jsonb;
        BEGIN
            IF event_type NOT IN ('tool_call','tool_result','tool.call.begin','tool.call.end',
                                  'item.started','item.updated','item.completed') THEN
                RETURN '{{}}'::jsonb;
            END IF;
            IF c#>>'{{session_event,family}}'='workflow' THEN
                frozen := c#>'{{session_event,payload,legacy_history_event}}';
                IF frozen->>'EventType'=event_type THEN
                    c := frozen->'Content';
                    m := frozen->'Metadata';
                END IF;
            END IF;
            IF event_type IN ('tool_call','tool_result') THEN
                {returns['legacy']}
            END IF;
            IF event_type IN ('tool.call.begin','tool.call.end') THEN
                p := c->'payload';
                {returns['v1']}
            END IF;
            f := c->'runtime_event';
            IF f->>'item_kind' NOT IN ('tool_call','tool_result') OR f IS NULL THEN
                RETURN '{{}}'::jsonb;
            END IF;
            IF event_type='item.updated' THEN
                t := f->'update';
            ELSE
                parts := CASE WHEN event_type='item.started' THEN f#>'{{initial,parts}}'
                              ELSE f#>'{{snapshot,parts}}' END;
                IF jsonb_typeof(parts)='array' THEN
                    SELECT value INTO t FROM jsonb_array_elements(parts)
                    WHERE value->>'content_type'=f->>'item_kind' LIMIT 1;
                END IF;
            END IF;
            {returns['v2']}
        END
    """


def sqlite_tool_facts_sql() -> str:
    """Read a compact tool identity from an existing SQLite history row.

    SQL extracts only bounded scalar fields for historical rows without an index.
    The aliases expose the respective envelopes without copying their bodies into Python.
    """
    branches = []
    for family, types in _TYPES.items():
        fields = ", ".join(f"'{key}', {_sql_value(path, key, False)}"
                           for key, path in _FIELDS[family].items())
        if family == "v2":
            fields += (", 'empty_initial', event_type='item.started' AND "
                       "(json_type(f,'$.initial.parts') IS NULL OR json_extract(f,'$.initial.parts')='[]')")
        obj = f"json_object({fields})"
        sources = "SELECT metadata_json AS m"
        if family == "v1":
            sources = """SELECT metadata_json AS m,
                        CASE WHEN json_type(content_json,'$.payload')='object'
                        THEN json_extract(content_json,'$.payload') END AS p"""
        if family == "v2":
            # json_extract can return an unquoted primitive. Use an object for
            # nested access even with malformed historical shapes.
            sources = """SELECT f,
                CASE WHEN event_type='item.updated' THEN
                  CASE WHEN json_type(f,'$.update')='object' THEN json_extract(f,'$.update') END
                ELSE (SELECT value FROM json_each(f, CASE WHEN event_type='item.started'
                          THEN '$.initial.parts' ELSE '$.snapshot.parts' END)
                      WHERE CASE WHEN type='object' THEN json_extract(value,'$.content_type') END
                            =json_extract(f,'$.item_kind') LIMIT 1) END AS t
                FROM (SELECT CASE WHEN json_type(content_json,'$.runtime_event')='object'
                      THEN json_extract(content_json,'$.runtime_event') END AS f LIMIT -1 OFFSET 0) AS frame"""
        types_sql = ",".join(f"'{t}'" for t in types)
        branches.append(f"WHEN event_type IN ({types_sql}) THEN (SELECT {obj} FROM ({sources} LIMIT -1 OFFSET 0) AS src)")
    # Imported Kernel history retains the physical event type, and freezes the
    # original content/metadata under the workflow envelope. Check both first.
    prefix = "$.session_event.payload.legacy_history_event"
    trusted = (f"json_extract(raw_content,'$.session_event.family')='workflow' AND "
               f"json_extract(raw_content,'{prefix}.EventType')=event_type")
    content = f"json_extract(raw_content,'{prefix}.Content')"
    meta = f"json_extract(raw_content,'{prefix}.Metadata')"
    body = f"""SELECT event_type, CASE WHEN {trusted} THEN {content} ELSE raw_content END AS content_json,
               CASE WHEN {trusted} THEN {meta} ELSE raw_meta END AS metadata_json
               FROM (SELECT event_type, content_json AS raw_content, metadata_json AS raw_meta) AS stored"""
    expr = "CASE " + " ".join(branches) + " ELSE '{}' END"
    return f"(SELECT {expr} FROM ({body} LIMIT -1 OFFSET 0) AS unwrapped)"
