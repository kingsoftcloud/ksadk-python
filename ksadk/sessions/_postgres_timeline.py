"""Sparse PostgreSQL history reads over the immutable session log."""

DETAIL_TYPES = ("item.started", "item.updated", "item.snapshot_replaced", "item.completed")


def frame(alias: str) -> str:
    return (f"coalesce({alias}.content_json->'runtime_event', "
            f"{alias}.content_json#>'{{session_event,payload}}')")


def reasoning_public(payload: str) -> str:
    visibility = (f"coalesce(({payload})#>>'{{source,metadata,conversation_visibility}}', "
                  f"({payload})#>>'{{source,metadata,visibility}}', '')")
    return (f"({visibility}='public' OR ({visibility} NOT IN ('internal','hidden') "
            f"AND coalesce(({payload})->>'parent_scope_id', '')=''))")


def timeline_visible(table: str) -> str:
    current = frame("e")
    prior = frame("prior")
    # Older imports may contain a completed item with no opening event.
    # Use the terminal snapshot only if there is no opening anchor.
    return f"""(
        coalesce(({current})->>'item_kind', '') <> 'reasoning'
        OR ({reasoning_public(current)} AND (
            e.event_type='item.started'
            OR (e.event_type='item.completed' AND NOT EXISTS (
                SELECT 1 FROM {table} prior
                WHERE prior.namespace=e.namespace AND prior.session_id=e.session_id
                  AND prior.invocation_id=e.invocation_id AND prior.seq_id<e.seq_id
                  AND prior.event_type='item.started'
                  AND ({prior})->>'item_kind'='reasoning'
                  AND ({prior})->>'scope_id'=({current})->>'scope_id'
                  AND ({prior})->>'item_id'=({current})->>'item_id'
            ))
        ))
    )"""


def timeline_scan_limits(limit: int) -> tuple[int, int]:
    """Probe a smaller suffix, keeping the legacy scan cap as the exact fallback."""
    return max(2048, limit * 32), min(16384, max(2048, limit * 128))


# Extending a suffix can only change its oldest segment. Even when the byte
# budget trims the page, require a whole spare segment before accepting a
# full scan. A shorter scan already reached the beginning of visible history.
TIMELINE_PROBE_COLUMN = """
    , (SELECT count(*) <= $5 AND sum(size) = $7::bigint FROM spans) AS needs_wider_scan
"""


# Only adjacent, plain canonical text appends are associative. Keep tool,
# snapshot and other item boundaries even when they belong to the same turn.
def timeline_candidates(table: str) -> str:
    reasoning = f"({frame('n')})->>'item_kind'='reasoning'"
    anchor, detail = frame("n"), frame("d")
    # Preserve the anchor's sequence even when the authoritative terminal
    # snapshot cleared its text. The older-page cursor is independent of the
    # snapshot high-water mark ($8). Never read a later run's replacement.
    empty_reasoning = f"""(
        SELECT last.event_type='item.completed'
           AND jsonb_typeof(last.parts)='array'
           AND NOT EXISTS (
               SELECT 1 FROM jsonb_array_elements(
                   CASE WHEN jsonb_typeof(last.parts)='array' THEN last.parts ELSE '[]'::jsonb END
               ) part
               WHERE part->>'content_type'='text' AND part->>'text' ~ '[^[:space:]]'
           )
        FROM (
            SELECT d.event_type, ({detail})#>'{{snapshot,parts}}' AS parts
            FROM {table} d
            WHERE d.namespace=$1 AND d.session_id=$2 AND d.invocation_id=n.invocation_id
              AND d.seq_id>=n.seq_id AND d.seq_id<=$8::bigint
              AND d.event_type IN ('item.started','item.updated','item.snapshot_replaced','item.completed')
              AND ({detail})->>'item_kind'='reasoning'
              AND ({detail})->>'run_id'=({anchor})->>'run_id'
              AND ({detail})->>'scope_id'=({anchor})->>'scope_id'
              AND ({detail})->>'item_id'=({anchor})->>'item_id'
              AND {reasoning_public(detail)}
            ORDER BY d.seq_id DESC LIMIT 1
        ) last
    )"""
    return f"""
    source AS (
        SELECT id, session_id, author, event_type, timestamp, seq_id, invocation_id,
               content_json, metadata_json, history_body_bytes, history_tool_facts
        FROM {table} e
        WHERE namespace=$1 AND session_id=$2 AND seq_id>$3::bigint AND seq_id<$4::bigint
          AND {timeline_visible(table)}
        ORDER BY seq_id DESC LIMIT $7
    ), keyed AS (
        SELECT *, CASE
            WHEN event_type='item.updated'
              AND content_json#>>'{{runtime_event,item_kind}}'='message'
              AND content_json#>>'{{runtime_event,op}}'='append'
              AND content_json#>>'{{runtime_event,update,content_type}}'='text'
              AND content_json#>>'{{runtime_event,update,part_id}}' IS NOT NULL
              AND coalesce(history_body_bytes, 0) < 32768
            THEN jsonb_build_array(content_json#>'{{runtime_event,run_id}}',
                content_json#>'{{runtime_event,scope_id}}',
                content_json#>'{{runtime_event,item_id}}',
                content_json#>'{{runtime_event,update,part_id}}',
                content_json#>'{{runtime_event,source,metadata,conversation_visibility}}',
                content_json#>'{{runtime_event,source,metadata,visibility}}',
                content_json#>'{{runtime_event,source,metadata,native_item_kind}}')
        END AS append_key
        FROM source
    ), cuts AS (
        SELECT *, CASE WHEN append_key=lag(append_key) OVER (ORDER BY seq_id)
            THEN 0 ELSE 1 END AS cut
        FROM keyed
    ), numbered AS (
        SELECT *, sum(cut) OVER (ORDER BY seq_id) AS segment
        FROM cuts
    ), merged AS (
        SELECT segment, min(seq_id) AS first_seq, count(*) AS size,
               string_agg(content_json#>>'{{runtime_event,update,text}}', '' ORDER BY seq_id)
                   FILTER (WHERE append_key IS NOT NULL) AS body
        FROM numbered GROUP BY segment
    ), spans AS (
        -- An oversize span keeps its original rows. Do not carry the entire
        -- concatenated body through the join and sort once per fragment.
        SELECT segment, first_seq, size, octet_length(body)>=131072 AS oversized,
               CASE WHEN octet_length(body)<131072 THEN body END AS body
        FROM merged
    ), candidates AS (
        SELECT n.id, n.session_id, n.author, n.event_type, n.timestamp, n.seq_id, n.invocation_id,
               CASE WHEN {reasoning} THEN
                   CASE WHEN {empty_reasoning} THEN '{{}}'::jsonb
                        ELSE '{{"runtime_event":{{"item_kind":"reasoning"}}}}'::jsonb END
                   WHEN s.size>1 AND s.body IS NOT NULL
                   THEN jsonb_set(n.content_json, '{{runtime_event,update,text}}', to_jsonb(s.body))
                   ELSE n.content_json END AS content_json,
               CASE WHEN {reasoning} THEN '{{}}'::jsonb ELSE n.metadata_json END AS metadata_json,
               CASE WHEN {reasoning} THEN 128
                    WHEN s.size>1 AND s.body IS NOT NULL
                    THEN coalesce(n.history_body_bytes, 4096)+octet_length(s.body)
                    ELSE n.history_body_bytes END AS history_body_bytes,
               n.history_tool_facts
        FROM numbered n JOIN spans s USING (segment)
        WHERE n.seq_id=s.first_seq OR s.oversized
        ORDER BY n.seq_id DESC LIMIT $5
    )
    """


def reasoning_events_sql(table: str) -> str:
    # The final page can reach every later turn. CASE prevents PostgreSQL from
    # detoasting unrelated payloads before it checks the inexpensive run marker.
    # Only SDK writers guarantee this binding. Imports and unmarked rows still
    # use the payload, even with a missing or different invocation column.
    # A join can rescan the anchor for every delta under stale statistics.
    # The anchor is unique by namespace, session and sequence. Uncorrelated
    # scalar reads share the CTE and the existence check rejects missing or
    # hidden anchors before scanning the rest of the session.
    anchor_event = "(SELECT event FROM anchor)"
    payload = frame("e")
    return f"""
    WITH anchor AS (
        SELECT {payload} AS event FROM {table} e
        WHERE namespace=$1 AND session_id=$2 AND seq_id=$3
          AND event_type IN ('item.started','item.completed')
          AND ({payload})->>'item_kind'='reasoning'
          AND {reasoning_public(payload)}
    )
    SELECT e.seq_id, e.event_type, frame.event->>'op' AS op,
           coalesce(nullif(frame.event->'update', 'null'::jsonb),
                    nullif(frame.event->'snapshot', 'null'::jsonb),
                    nullif(frame.event->'initial', 'null'::jsonb)) AS body
    FROM {table} e
    CROSS JOIN LATERAL (
        SELECT {payload} AS event
    ) frame
    WHERE EXISTS (SELECT 1 FROM anchor)
      AND e.namespace=$1 AND e.session_id=$2 AND e.seq_id >= $3
      AND e.seq_id > $4 AND e.seq_id <= $5
      AND e.event_type=ANY($6::text[])
      AND CASE
          WHEN e.invocation_id <> '' AND e.invocation_id <> {anchor_event}->>'run_id'
               AND (e.metadata_json->>'ksadk_canonical_runtime_event'='true'
                    OR (e.metadata_json->>'ksadk_session_event_envelope'='true'
                        AND e.metadata_json->>'family'='runtime'
                        AND e.metadata_json->>'family_version'='2'
                        AND e.metadata_json->>'run_id'=e.invocation_id))
          THEN false
          ELSE frame.event->>'item_kind'='reasoning'
            AND {reasoning_public("frame.event")}
            AND frame.event->>'run_id'={anchor_event}->>'run_id'
            AND frame.event->>'scope_id'={anchor_event}->>'scope_id'
            AND frame.event->>'item_id'={anchor_event}->>'item_id'
          END
    ORDER BY e.seq_id LIMIT $7
    """
