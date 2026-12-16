"""Exercise the Runtime HTTP route at multiple session depths against a disposable PG database.

Run with KSADK_TEST_POSTGRES_DSN set, using the project's uv environment:
    uv run python -m scripts.benchmark_history_item_pages --max-p95-ms 500
"""

import argparse
import asyncio
import json
import math
import os
import time
import uuid

import asyncpg
import httpx

from ksadk.server.composition import configure_runtime_app
from ksadk.server.factory import RuntimeAppConfig, create_runtime_app
from ksadk.sessions._postgres_tables import KSADK_PG_EVENTS_TABLE, KSADK_PG_SESSIONS_TABLE
from ksadk.sessions.postgres_service import PostgresSessionService
from ksadk.sessions.resilient import ResilientSessionService

PAGE_SIZE = 50
SAMPLES = 60


async def measure(client, session_id, size, concurrency):
    semaphore = asyncio.Semaphore(concurrency)

    async def read(index):
        # Include the first page, deep history, and forward recovery pages.
        upper = (
            size + 1 if index % 3 == 0 else PAGE_SIZE + 1 + index * (size - PAGE_SIZE) // SAMPLES
        )
        bounds = {"AfterSeqId": upper - PAGE_SIZE - 1} if index % 3 == 2 else {"BeforeSeqId": upper}
        async with semaphore:
            start = time.perf_counter()
            response = await client.post(
                "/agentengine/api/v1/ListSessionMessages",
                json={
                    "AgentId": "benchmark",
                    "SessionId": session_id,
                    "HistoryView": "items-v1",
                    "Limit": PAGE_SIZE,
                    **bounds,
                },
            )
            response.raise_for_status()
            data = response.json()["Data"]
            elapsed_ms = (time.perf_counter() - start) * 1000
        expected = list(range(upper - PAGE_SIZE, upper))
        if [item["SeqId"] for item in data["Items"]] != expected or data["SnapshotSeqId"] != size:
            raise AssertionError(f"Page at {bounds} differs from its source")
        return elapsed_ms

    times = sorted(await asyncio.gather(*(read(index) for index in range(SAMPLES))))
    return {f"p{p}_ms": round(times[math.ceil(p * len(times) / 100) - 1], 1) for p in (50, 95, 100)}


async def main(max_p95_ms):
    dsn = os.environ["KSADK_TEST_POSTGRES_DSN"]
    namespace = f"history_bench_{uuid.uuid4().hex}"
    primary = PostgresSessionService(dsn=dsn, namespace=namespace)
    service = ResilientSessionService(primary)
    app = create_runtime_app(
        RuntimeAppConfig(route_groups={"sessions"}, session_service_provider=lambda: service),
        configure_runtime_app,
    )
    connection = await asyncpg.connect(dsn)
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://fixture"
        ) as client:
            for size in (17_328, 173_280, 1_000_000):
                session = f"history-{size}"
                await primary.create_session("benchmark", "user", session)
                for start in range(1, size + 1, 10_000):
                    await connection.execute(
                        f"""
                        INSERT INTO {KSADK_PG_EVENTS_TABLE}
                            (namespace,session_id,id,author,event_type,content_json,
                             timestamp,seq_id,invocation_id,history_body_bytes)
                        SELECT $1,$2,$2 || '-' || n,'assistant','assistant_message',
                               jsonb_build_object('text','marker-' || n),n,n,'one-long-run',-1
                        FROM generate_series($3::int,$4::int) AS n
                    """,
                        namespace,
                        session,
                        start,
                        min(size, start + 9999),
                    )
                # Plan reads against this fixture size, not statistics from earlier CI tests.
                await connection.execute(f"ANALYZE {KSADK_PG_EVENTS_TABLE}")
                for concurrency in (1, 8):
                    result = await measure(client, session, size, concurrency)
                    print(
                        json.dumps(
                            {"events": size, "concurrency": concurrency, "pages": SAMPLES, **result}
                        ),
                        flush=True,
                    )
                    if max_p95_ms is not None and result["p95_ms"] > max_p95_ms:
                        raise RuntimeError(f"p95 exceeded {max_p95_ms} ms")
    finally:
        try:
            await connection.execute(
                f"DELETE FROM {KSADK_PG_SESSIONS_TABLE} WHERE namespace=$1", namespace
            )
        finally:
            await connection.close()
            await service.aclose()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--max-p95-ms", type=float, help="Local acceptance threshold in milliseconds"
    )
    asyncio.run(main(parser.parse_args().max_p95_ms))
