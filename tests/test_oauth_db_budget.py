"""OAuth shares the Kernel pool. Saturation and lock contention must be bounded."""

import asyncio
import os
from types import SimpleNamespace
from uuid import uuid4

import asyncpg
import pytest

from ksadk.mcp_runtime.oauth.client import MCPToolOutcomeUnknown
from ksadk.mcp_runtime.oauth.kernel import MCPAuthorizationExtension


@pytest.mark.asyncio
async def test_oauth_pool_and_receipt_lock_recover(monkeypatch):
    dsn = os.getenv("KSADK_TEST_POSTGRES_DSN")
    if not dsn:
        pytest.skip("requires PostgreSQL")
    for phase in ("READ_ACQUIRE", "WRITE_ACQUIRE", "LOCK"):
        monkeypatch.setenv(f"KSADK_DB_{phase}_SECONDS", "0.1")
    key = uuid4().hex
    async with asyncpg.create_pool(dsn, min_size=1, max_size=1) as pool:
        ext = MCPAuthorizationExtension(SimpleNamespace(_pool=pool, _assert_fence=None), None)
        await ext.ensure_schema()
        async with pool.acquire():
            for operation, args in ((ext.row, (key,)), (ext.claim_dispatch, (key, key, key))):
                async with asyncio.timeout(2):
                    with pytest.raises(TimeoutError):
                        await operation(*args)
        assert await ext.claim_dispatch(key, key, key) is None
        other = await asyncpg.connect(dsn)
        try:
            async with other.transaction():
                await other.fetchrow(
                    "SELECT * FROM mcp_tool_dispatches WHERE run_id=$1 FOR UPDATE", key
                )
                async with asyncio.timeout(2):
                    with pytest.raises(asyncpg.LockNotAvailableError):
                        await ext.finish_dispatch(key, key, key, {"ok": True})
                assert pool.get_idle_size() == 1
        finally:
            await other.close()
        with pytest.raises(MCPToolOutcomeUnknown):
            await ext.claim_dispatch(key, key, key)
        await ext.finish_dispatch(key, key, key, {"ok": True})
        assert await ext.claim_dispatch(key, key, key) == {"ok": True}
        await pool.execute("DELETE FROM mcp_tool_dispatches WHERE run_id=$1", key)
