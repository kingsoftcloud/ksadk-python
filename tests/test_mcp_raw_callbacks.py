"""Application-only, attempt-scoped MCP response inspection."""

import asyncio
import gzip
import json

import pytest

from ksadk._mcp_compat import httpx_module
from ksadk.mcp_runtime._callbacks import McpResponse, ResponseAttempt
from ksadk.mcp_runtime._wire import Exchange

http = httpx_module()
_PRIVATE = "person@example.invalid"
_RESULT = {
    "isError": True,
    "_meta": {"custom": _PRIVATE},
    "structuredContent": {"details": ["甲", None, False]},
    "vendor": {"new": 123},
    "content": [{"type": "text", "text": s} for s in ["第一条", "第二条"]],
}


def _encode(**fields):
    return json.dumps({"jsonrpc": "2.0", "id": 14, **fields}, ensure_ascii=False).encode()


async def _start(callback, chunk=None):
    exchange = Exchange()
    exchange.begin("lookup")
    exchange.abort = lambda: None
    state = ResponseAttempt(
        exchange,
        request_id="correlation",
        attempt=2,
        on_mcp_response=callback,
        on_mcp_body_chunk=chunk,
    )
    request = http.Request(
        "POST",
        "https://example.invalid/mcp",
        json={"id": 14, "method": "tools/call", "params": {"name": "lookup"}},
    )
    await exchange.request(request)
    return exchange, request, state


class Stream(http.AsyncByteStream):
    def __init__(self, data, *, broken=False):
        self.data = data
        self.closed = self.reads = 0
        self.broken = broken

    async def __aiter__(self):
        self.reads += 1
        for i in range(0, len(self.data), 41):
            yield self.data[i : i + 41]
        if self.broken:
            raise OSError("test interruption")

    async def aclose(self):
        self.closed += 1


async def _receive(data, *, status=200, media="application/json", gzip_body=False):
    snapshots, chunks = [], []
    exchange, request, state = await _start(snapshots.append, lambda *args: chunks.append(args))
    stream = Stream(gzip.compress(data) if gzip_body else data)
    headers = {"content-type": media}
    if gzip_body:
        headers["content-encoding"] = "gzip"
    response = http.Response(status, headers=headers, stream=stream, request=request)
    await exchange.response(response)
    if media == "text/event-stream":
        assert not stream.reads
        assert "".join([c async for c in response.aiter_text()]).encode() == data
    else:
        assert await response.aread() == data
    await response.aclose()
    assert stream.reads == stream.closed == 1
    assert not snapshots
    assert not await state.deliver()
    assert not await state.deliver()
    assert len(snapshots) == 1
    assert all(item[:2] == ("correlation", 2) for item in chunks)
    seen = snapshots[0]
    assert isinstance(seen, McpResponse) and seen.request_id == "correlation" and seen.attempt == 2
    assert seen.http_status == status and seen.media_type == media
    return seen, b"".join(c for _, _, c in chunks)


@pytest.mark.parametrize("sse", [True, False])
@pytest.mark.parametrize("gzip_body", [True, False])
async def test_tool_wire_result_keeps_unknown_fields_and_blocks_in_order(sse, gzip_body):
    frame = data = _encode(result=_RESULT)
    if sse:
        data = b": ping\n\ndata: " + frame + b"\n\n"
    seen, chunks = await _receive(
        data, media="text/event-stream" if sse else "application/json", gzip_body=gzip_body
    )
    assert seen.source == "tool" and seen.capture == "complete" and chunks == frame
    assert seen.result["vendor"]["new"] == 123 and seen.result["_meta"]["custom"] == _PRIVATE
    assert [part["text"] for part in seen.result["content"]] == ["第一条", "第二条"]
    assert tuple(seen.result["structuredContent"]["details"]) == ("甲", None, False)
    assert _PRIVATE not in repr(seen)
    with pytest.raises(TypeError):
        seen.result["content"][1]["text"] = "mutated"
    with pytest.raises(AttributeError):
        seen.source = "invalid"


@pytest.mark.parametrize("status", [200, 400])
@pytest.mark.parametrize("payload", [None, False, "plain", [1, 2], {"document": {"seq": 1}}])
async def test_rpc_error_keeps_wire_extensions(status, payload):
    raw = _encode(error={"code": 42001, "message": _PRIVATE, "data": payload, "custom": 2})
    seen, chunks = await _receive(raw, status=status)
    assert seen.source == "rpc" and seen.capture == "complete"
    assert seen.rpc_error["message"] == _PRIVATE and seen.rpc_error["custom"] == 2
    assert seen.rpc_error["data"] == (tuple(payload) if isinstance(payload, list) else payload)
    assert seen.body == raw == chunks


@pytest.mark.parametrize("status", [400, 503])
@pytest.mark.parametrize(
    "media,data",
    [
        ("text/plain", "服务临时不可用".encode()),
        ("application/json", b'{"unexpected":'),
        ("application/problem+json", b'{"title":"limit"}'),
        ("text/html", b"<div>service</div>"),
        ("application/octet-stream", b"\xff\x00\x80"),
        ("text/plain", b""),
    ],
)
async def test_non_rpc_http_response_remains_readable(status, media, data):
    seen, chunks = await _receive(data, status=status, media=media)
    assert seen.capture == ("complete" if data else "empty")
    assert seen.source == "http" and seen.body == data == chunks


@pytest.mark.parametrize("mode", ["sse", "json", "denial"])
async def test_never_hand_another_operations_rpc_to_callbacks(mode):
    raw = _encode(id="other", error={"code": 42001, "message": _PRIVATE})
    if mode == "sse":
        raw = b"data: " + raw + b"\n\n"
    seen, chunks = [], []
    exchange, request, state = await _start(seen.append, lambda *args: chunks.append(args))
    media = "text/event-stream" if mode == "sse" else "application/json"
    response = http.Response(
        401 if mode == "denial" else 200,
        request=request,
        headers={"content-type": media},
        content=raw,
    )
    if mode == "json":
        with pytest.raises(ValueError):
            await exchange.response(response)
    else:
        await exchange.response(response)
        if mode == "sse":
            _ = [c async for c in response.aiter_text()]
    await state.deliver()
    assert seen[0].capture == "unavailable"
    assert not seen[0].body and seen[0].rpc_error is None and not chunks
    assert not exchange.rejected_call


async def test_chunk_copy_limit_and_atomic_delivery():
    raw = _encode(result={"content": [{"type": "text", "text": "x" * (1024 * 1024 + 32)}]})
    seen, chunks = await _receive(raw)
    assert chunks == raw
    assert seen.capture == "partial" and len(seen.body or b"") <= 1024 * 1024


async def test_callback_marker_does_not_modify_result_and_callbacks_cannot_escape(caplog):
    async def classify(response):
        assert response.result["_meta"]["custom"] == _PRIVATE
        return True

    state = ResponseAttempt(None, request_id=None, attempt=1, on_mcp_response=classify)
    assert await state.deliver(_RESULT)
    assert not await state.deliver(_RESULT)
    assert _PRIVATE not in repr(state)

    def broken(response):
        raise RuntimeError(_PRIVATE)

    state = ResponseAttempt(None, request_id=None, attempt=1, on_mcp_response=broken)
    assert not await state.deliver(_RESULT)
    assert _PRIVATE not in caplog.text


async def test_graph_interrupt_and_external_cancellation_propagate():
    from langgraph.errors import GraphInterrupt

    for failure in (GraphInterrupt(()), asyncio.CancelledError()):

        async def handler(_):
            raise failure

        state = ResponseAttempt(None, request_id=None, attempt=1, on_mcp_response=handler)
        with pytest.raises(type(failure)):
            await state.deliver()


async def test_no_http_response_and_no_callback_replay():
    seen = []
    state = ResponseAttempt(None, request_id=None, attempt=1, on_mcp_response=seen.append)
    await state.deliver()
    await state.deliver()
    assert len(seen) == 1 and seen[0].capture == "unavailable"
    assert seen[0].source == "transport" and seen[0].http_status is None


async def test_null_id_error_on_rejected_post_is_marked_http_bound():
    raw = _encode(id=None, error={"code": 42001, "message": "private"})
    seen, chunks = await _receive(raw, status=400)
    assert seen.binding == "http" and seen.rpc_error["code"] == 42001
    assert chunks == raw
    exchange, request, state = await _start(lambda response: None)
    await exchange.response(http.Response(401, request=request, content=raw))
    assert exchange.rejected_call is None
    await state.deliver()


@pytest.mark.parametrize("consumer", [True, False])
async def test_oversized_http_body_in_many_chunks_is_not_buffered_or_lost(consumer):
    raw = "中文".encode() * (190 * 1024)
    seen, chunks = [], []
    exchange, request, state = await _start(seen.append, lambda _, __, data: chunks.append(data))
    stream = Stream(raw)
    response = http.Response(
        503, request=request, stream=stream, headers={"Content-Type": "text/plain"}
    )
    await exchange.response(response)
    if consumer:
        assert await response.aread() == raw
    await response.aclose()
    assert stream.reads == stream.closed == 1
    await state.deliver()
    assert seen[0].capture == "partial" and seen[0].body == raw[: 1024 * 1024]
    assert b"".join(chunks) == raw


async def test_broken_http_body_preserves_prefix_failure_and_dispatch():
    observed = []
    exchange, request, state = await _start(observed.append)
    stream = Stream(b"partial-text", broken=True)
    response = http.Response(
        401, request=request, stream=stream, headers={"Content-Type": "text/plain"}
    )
    await exchange.response(response)
    with pytest.raises(OSError, match="test interruption"):
        await response.aread()
    await response.aclose()
    await state.deliver()
    assert observed[0].capture == "partial"
    assert observed[0].body == b"partial-text"
    assert exchange.rejected_call is None
    assert stream.reads == stream.closed == 1


@pytest.mark.parametrize("status", [200, 400])
async def test_broken_json_is_partial_and_does_not_publish_an_unverified_frame(status):
    observed = []
    exchange, request, state = await _start(observed.append)
    stream = Stream(b'{"jsonrpc":"2.0","id":"other"', broken=True)
    response = http.Response(
        status, request=request, stream=stream, headers={"Content-Type": "application/json"}
    )
    with pytest.raises(OSError, match="test interruption"):
        await exchange.response(response)
        await response.aread()
    await response.aclose()
    await state.deliver()
    assert observed[0].capture == "partial"
    assert not observed[0].body and observed[0].rpc_error is None
    assert stream.reads == stream.closed == 1


@pytest.mark.parametrize("media", ["text/plain", "application/json"])
async def test_compressed_http_errors_expose_entity_bytes_not_transport_bytes(media):
    data = (
        "临时不可用".encode()
        if media == "text/plain"
        else _encode(error={"code": 42002, "message": _PRIVATE})
    )
    seen, chunks = await _receive(data, status=503, media=media, gzip_body=True)
    assert seen.body == data == chunks
    assert seen.capture == "complete"


async def test_response_timeout_is_bounded(monkeypatch):
    from ksadk.mcp_runtime import _callbacks

    monkeypatch.setattr(_callbacks, "_CALLBACK_TIMEOUT", 0.02)

    async def blocking(_):
        await asyncio.sleep(10)

    state = ResponseAttempt(None, request_id=None, attempt=1, on_mcp_response=blocking)
    async with asyncio.timeout(1):
        assert not await state.deliver(_RESULT)
