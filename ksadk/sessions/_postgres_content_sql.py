"""PostgreSQL projections for model history and UI messages."""

from __future__ import annotations

# Both exclusive endpoints have the same (namespace, session) prefix. Only
# sequences in that exact scope can lie between them. Seek the composite key
# even when stale per-column stats estimate one row for a new import.
_ITEM_KEY_RANGE = """
    (namespace, session_id, seq_id) > ((SELECT $1::text), $2::text, $3::bigint)
    AND (namespace, session_id, seq_id) < ((SELECT $1::text), $2::text, $4::bigint)
"""


def _message_projection_filter(clauses: list[str], prefix: str = "") -> None:
    from ksadk.sessions.history_budget import CURRENT_MESSAGE_PROJECTION

    if not CURRENT_MESSAGE_PROJECTION.get():
        return
    event = f"{prefix}content_json->'runtime_event'"
    # Only the opaque LangGraph state channel is omitted. Protocol-bearing
    # data (including A2UI) and all readable/tool/control facts remain visible.
    clauses.append("NOT ("
        f"COALESCE(({event})->>'item_kind','')='data' AND "
        f"COALESCE(({event})->'source'->>'framework','')='langgraph' AND "
        f"COALESCE(({event})->'source'->'metadata'->>'channel','')='values' AND "
        f"COALESCE(({event})->'source'->>'protocol','')='' AND "
        f"COALESCE(({event})->'source'->'metadata'->>'protocol','')='')")


def _model_history_content() -> str:
    """Keep event positions for compaction without transferring display-only frames."""
    # A single graph state can be megabytes of TOASTed JSONB. Project the
    # root once per row and keep the subquery from being flattened. Direct
    # paths avoid copying the entire runtime_event for each predicate.
    return """
        (SELECT CASE
          WHEN event_type IN ('item.started', 'item.updated', 'item.snapshot_replaced', 'item.completed')
            AND body#>>'{runtime_event,event_type}'=event_type
            AND body#>>'{runtime_event,schema_version}'='2'
            AND NOT body ?| ARRAY['parts', 'text', 'role']
            AND NOT coalesce(metadata_json, '{}'::jsonb) ? 'agent_input'
            AND (
              (event_type<>'item.completed' AND body#>>'{runtime_event,item_kind}' IN ('message', 'reasoning'))
              OR (body#>>'{runtime_event,item_kind}'='data'
                  AND body#>>'{runtime_event,source,framework}'='langgraph'
                  AND body#>>'{runtime_event,source,metadata,channel}' IN ('values', 'updates')
                  AND coalesce(body#>>'{runtime_event,source,metadata,conversation_visibility}',
                               body#>>'{runtime_event,source,metadata,visibility}') IN ('hidden','internal')
                  AND coalesce(body#>>'{runtime_event,source,protocol}','')=''
                  AND coalesce(body#>>'{runtime_event,source,metadata,protocol}','')='')
            )
          THEN CASE WHEN EXISTS (
            SELECT 1 FROM jsonb_object_keys(body) AS key
            WHERE key NOT IN ('runtime_event', 'session_event')
          ) THEN (body - 'runtime_event'::text) - 'session_event'::text
          ELSE '{}'::jsonb END
          ELSE body END
         FROM (SELECT content_json #> '{}' AS body OFFSET 0) AS replay_row)
    """


def _message_projection_content() -> str:
    """Transfer the fields used by the transcript for canonical text updates."""
    from ksadk.sessions.history_budget import CURRENT_MESSAGE_PROJECTION

    if not CURRENT_MESSAGE_PROJECTION.get():
        return "content_json"
    event = "(content_json->'runtime_event')"
    source = f"({event}#>'{{source,metadata}}')"
    # Kernel storage keeps the same update in the RuntimeEvent and its
    # enclosing SessionEvent. The transcript needs each delta and its exact
    # sequence, but only the fields used by _normalize_canonical_event.
    return f"""
        CASE WHEN event_type='item.updated'
          AND metadata_json->'ksadk_session_event_envelope'='true'::jsonb
          AND metadata_json->>'family'='runtime'
          AND content_json#>>'{{session_event,family}}'='runtime'
          AND {event}->'schema_version'='2'::jsonb
          AND {event}->>'event_type'='item.updated'
          AND {event}->>'item_kind' IN ('message','reasoning')
        THEN jsonb_build_object('runtime_event', jsonb_build_object(
            'schema_version', {event}->'schema_version',
            'event_type', {event}->'event_type',
            'item_kind', {event}->'item_kind',
            'item_id', {event}->'item_id',
            'scope_id', {event}->'scope_id',
            'op', {event}->'op',
            'update', jsonb_build_object(
                'part_id', {event}#>'{{update,part_id}}',
                'text', COALESCE({event}#>'{{update,text}}', '""'::jsonb)
            ),
            'source', jsonb_build_object('metadata', jsonb_build_object(
                'conversation_visibility', COALESCE(
                    {source}->'conversation_visibility', {source}->'visibility'
                )
            ))
        ))
        ELSE content_json END
    """
