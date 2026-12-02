"""Materialize the PostgreSQL history index for an existing session namespace."""

from __future__ import annotations

import argparse
import asyncio
import os

import asyncpg

from ksadk.sessions._postgres_tables import KSADK_PG_EVENTS_TABLE, KSADK_PG_ITEM_CHUNKS


async def backfill(connection, namespace: str, *, batch_size: int = 16) -> int:
    if not 1 <= batch_size <= 256:
        raise ValueError("Batch size must be between 1 and 256")
    if not await connection.fetchval(
        "SELECT has_table_privilege(current_user, $1, 'INSERT')", KSADK_PG_ITEM_CHUNKS,
    ):
        raise PermissionError("The backfill role needs INSERT on the history chunks table")
    upper = await connection.fetchrow(f"""
        SELECT session_id, seq_id FROM {KSADK_PG_EVENTS_TABLE}
        WHERE namespace=$1 ORDER BY session_id DESC, seq_id DESC LIMIT 1
    """, namespace)
    if upper is None:
        return 0
    rows_updated = 0
    last_session, last_seq = "", -1
    while True:
        async with connection.transaction():
            await connection.execute("SET LOCAL lock_timeout = '2s'")
            rows = await connection.fetch(f"""
                WITH batch AS (
                    SELECT session_id, seq_id FROM {KSADK_PG_EVENTS_TABLE}
                    WHERE namespace=$1 AND history_body_bytes IS NULL
                      AND (session_id, seq_id) > ($2::text, $3::int)
                      AND (session_id, seq_id) <= ($4::text, $5::int)
                    ORDER BY session_id, seq_id LIMIT $6 FOR UPDATE
                ), indexed AS (
                    UPDATE {KSADK_PG_EVENTS_TABLE} AS event
                    SET history_body_bytes=0
                    FROM batch WHERE event.namespace=$1
                      AND (event.session_id, event.seq_id) = (batch.session_id, batch.seq_id)
                    RETURNING event.session_id, event.seq_id, event.history_body_bytes
                )
                SELECT * FROM indexed ORDER BY session_id DESC, seq_id DESC
            """, namespace, last_session, last_seq, upper["session_id"], upper["seq_id"],
                batch_size)
            if any(not row["history_body_bytes"] for row in rows):
                raise RuntimeError("An event could not be indexed; check the history triggers and grants")
        if not rows:
            return rows_updated
        last_session, last_seq = rows[0]["session_id"], rows[0]["seq_id"]
        rows_updated += len(rows)


async def _run(dsn: str, namespace: str, batch_size: int) -> None:
    connection = await asyncpg.connect(dsn, timeout=10, command_timeout=60)
    try:
        count = await backfill(connection, namespace, batch_size=batch_size)
    finally:
        await connection.close()
    print(f"Indexed {count} historical event(s)")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--namespace", required=True)
    parser.add_argument("--batch-size", type=int, default=16)
    args = parser.parse_args()
    dsn = os.environ.get("KSADK_SESSION_DSN")
    if not dsn:
        parser.error("Set KSADK_SESSION_DSN to the upgraded PostgreSQL database")
    if not 1 <= args.batch_size <= 256:
        parser.error("--batch-size must be between 1 and 256")
    asyncio.run(_run(dsn, args.namespace, args.batch_size))


if __name__ == "__main__":
    main()
