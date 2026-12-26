"""Only live, equivalent OAuth reads may overlap. No dispatch or token cache."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from ksadk.mcp_runtime.oauth.kernel import MCPAuthorizationExtension
from ksadk.mcp_runtime.oauth.transport import MCPTransport


@pytest.mark.asyncio
async def test_pool_is_bounded_and_owned_by_one_context():
    async with (
        MCPTransport("https://example.com/mcp") as a,
        MCPTransport("https://example.com/mcp") as b,
    ):
        assert a._pool is not b._pool
        assert 0 < a._pool._max_keepalive_connections <= a._pool._max_connections == 4


def extension(client):
    ext = MCPAuthorizationExtension(SimpleNamespace(_pool=None, _assert_fence=None), client)
    ext._tool_binding = AsyncMock(return_value={"subject_digest": "one"})
    return ext


@pytest.mark.asyncio
async def test_identical_lookups_coalesce_only_until_completion():
    gate = asyncio.Event()

    async def lookup(op, **query):
        await gate.wait()
        return {"status": "authorized", "credential": {"grant_version": 7}}

    client = SimpleNamespace(call=AsyncMock(side_effect=lookup))
    ext = extension(client)
    tasks = [asyncio.create_task(ext.lookup_credential("run", "cloud", "call")) for _ in range(16)]
    await asyncio.sleep(0)
    tasks[-1].cancel()
    gate.set()
    results = await asyncio.gather(*tasks, return_exceptions=True)
    assert isinstance(results[-1], asyncio.CancelledError)
    assert client.call.await_count == 1
    results[0]["credential"].clear()
    assert results[1]["credential"]["grant_version"] == 7
    await ext.lookup_credential("run", "cloud", "call")
    assert client.call.await_count == 2


@pytest.mark.asyncio
async def test_binding_wait_rejection_and_grant_rotation_remain_independent():
    async def lookup(op, **query):
        await asyncio.sleep(0.01)
        return {"status": "resume_wait" if query["request_key"] == "waiting" else "authorized"}

    client = SimpleNamespace(call=AsyncMock(side_effect=lookup))
    ext = extension(client)
    first = asyncio.create_task(ext.lookup_credential("run", "cloud", "call"))
    await asyncio.sleep(0)
    ext._tool_binding.return_value = {"subject_digest": "two"}
    answers = await asyncio.gather(
        first,
        ext.lookup_credential("run", "cloud", "call"),
        ext.lookup_credential("run", "cloud", "waiting"),
        ext.lookup_credential("run", "cloud", "call", rejected_grant_version=2),
        ext.lookup_credential("run2", "cloud", "call"),
    )
    assert answers[2]["status"] == "resume_wait"
    assert client.call.await_count == 5


@pytest.mark.asyncio
async def test_cancelled_reader_does_not_cancel_followers_or_keep_a_result():
    from ksadk.mcp_runtime.oauth._concurrency import ConcurrentReads

    reads = ConcurrentReads()
    owner = asyncio.create_task(reads.read("same", asyncio.Event().wait))
    await asyncio.sleep(0)
    fetch = AsyncMock(return_value="ok")
    follower = asyncio.create_task(reads.read("same", fetch))
    await asyncio.sleep(0)
    owner.cancel()
    with pytest.raises(asyncio.CancelledError):
        await owner
    assert await asyncio.wait_for(follower, 1) == "ok"
    assert not reads._pending


@pytest.mark.asyncio
async def test_concurrent_catalog_pages_are_scoped_and_rebuild_client_state(monkeypatch):
    from mcp.types import Tool

    from ksadk.events import run_authority
    from ksadk.mcp_runtime.oauth import langgraph as lg

    monkeypatch.setattr(
        run_authority, "current_run_event_authority", lambda: SimpleNamespace(run_id="r")
    )
    credential = dict(
        _direct=True,
        resource="https://example.com/mcp",
        config_ref="demo",
        grant_version=1,
        access_token="fixture",
        allowed_tools=["allowed"],
    )
    counts = []

    class Session:
        _ksadk_catalog_protocol = "test"

        def __init__(self):
            self.absorbed = []

        async def list_tools(self, cursor=None):
            await asyncio.sleep(0.01)
            counts.append(cursor)
            name = "allowed" if cursor else "filtered"
            # This fake implements the MCP 2.x absorption hook. Model its
            # page shape independently of the MCP version installed by CI.
            return SimpleNamespace(
                tools=[Tool(name=name, inputSchema={"type": "object"})],
                next_cursor=None if cursor else "second",
            )

        def _absorb_tool_listing(self, listing, *, complete):
            self.absorbed.append(complete)
            return listing

    a, b, c, d = Session(), Session(), Session(), Session()
    d._ksadk_catalog_protocol = None
    ext = extension(None)
    with lg.bind_oauth_extension(ext):
        results = await asyncio.gather(
            lg._catalog(a, credential),
            lg._catalog(b, credential),
            lg._catalog(c, {**credential, "grant_version": 2}),
            lg._catalog(d, credential),
        )
        assert len(counts) == 6
        assert b.absorbed == [False, False]
        assert all(list(x) == ["allowed"] for x in results)
        assert results[0]["allowed"] is not results[1]["allowed"]
        assert not ext._reads._pending
        await lg._catalog(a, credential)
        assert len(counts) == 8


@pytest.mark.asyncio
async def test_tls_loading_is_off_loop_and_does_not_share_bearer_or_pools(monkeypatch):
    import threading

    from ksadk.mcp_runtime.oauth import transport

    loop_thread = threading.get_ident()
    calls = []
    original = transport.ssl.create_default_context

    def load(*args, **kw):
        calls.append(threading.get_ident())
        return original(*args, **kw)

    monkeypatch.setattr(transport.ssl, "create_default_context", load)
    pools = []
    make = transport.http_client_factory({"resource": "https://example.com/mcp"})

    async def open_one(i):
        headers = {"Authorization": f"Bearer fixture-{i}"}
        async with make(headers=headers) as client:
            assert client.headers["authorization"] == headers["Authorization"]
            pool = client._transport._pool
            context = pool._ssl_context
            assert context.check_hostname and context.verify_mode == transport.ssl.CERT_REQUIRED
            pools.append(pool)

    await asyncio.gather(*(open_one(i) for i in range(16)))
    assert len(set(pools)) == 16
    assert len(calls) == 1 and calls[0] != loop_thread
    await open_one(16)
    assert len(calls) == 2
