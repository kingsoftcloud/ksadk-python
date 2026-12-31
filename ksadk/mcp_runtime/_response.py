"""Limited previews of rejected MCP tool requests. Never follow links or read SSE."""

from __future__ import annotations

import asyncio

from ksadk._mcp_compat import httpx_module

from ._diagnostics import Redactor, _reason, compact, parse_json, unavailable
from ._errors import rpc_projection

_LIMIT = 64 * 1024


class _PrefixStream(httpx_module().AsyncByteStream):
    """Pass the original bytes and any read failure to the normal consumer once."""

    def __init__(self, original):
        self.original = original
        self.iterator = original.__aiter__()
        self.prefix = []
        self.failure = None

    async def __aiter__(self):
        for chunk in self.prefix:
            yield chunk
        if self.failure is not None:
            raise self.failure
        async for chunk in self.iterator:
            yield chunk

    async def aclose(self):
        await self.original.aclose()

    async def preview(self):
        size = 0
        try:
            # Bound both work and latency when the protocol library ignores this body.
            async with asyncio.timeout(0.25):
                async for chunk in self.iterator:
                    self.prefix.append(chunk)
                    size += len(chunk)
                    if size > _LIMIT or len(self.prefix) > 128:
                        return None
        except Exception as exc:
            self.failure = exc
            return None
        return b"".join(self.prefix)


class _ObservedJSON(httpx_module().AsyncByteStream):
    def __init__(self, original, result, status, rpc_id):
        self.original = original
        self.result = result
        self.status = status
        self.rpc_id = rpc_id

    async def __aiter__(self):
        data = bytearray()
        async for chunk in self.original:
            if data is not None:
                if len(data) + len(chunk) <= _LIMIT:
                    data.extend(chunk)
                else:
                    data = None
            yield chunk
        if data is not None:
            self.result.update(_decode(data, "application/json", self.status, self.rpc_id))

    async def aclose(self):
        await self.original.aclose()


def _fallback(status, capture):
    message = f"HTTP {status}"
    if capture == "empty":
        message += " (empty response)"
    return {"diagnostic": Redactor().diagnostic("http", message, capture=capture)}


async def capture_error(response, rpc_id):
    """Read only matched, non-streaming errors. Store safe evidence, never the body."""
    try:
        status = response.status_code
        media = response.headers.get("content-type", "").split(";")[0].strip().lower()
        if (
            media not in ("", "application/json", "application/problem+json", "text/plain")
            or response.headers.get("content-encoding", "identity").lower() != "identity"
        ):
            return _fallback(status, "unavailable")
        if int(response.headers.get("content-length", 0)) > _LIMIT:
            return _fallback(status, "partial")
        if response.is_stream_consumed:
            raw = response.content
        elif media == "application/json" and httpx_module().__name__ == "httpx2":
            # MCP 2.x already reads JSON errors. No extra timeout or early read.
            result = _fallback(status, "partial")
            response.stream = _ObservedJSON(response.stream, result, status, rpc_id)
            return result
        else:
            stream = _PrefixStream(response.stream)
            response.stream = stream
            raw = await stream.preview()
        return _decode(raw, media, status, rpc_id)
    except Exception:
        return {"diagnostic": unavailable("http")}


def _decode(raw, media, status, rpc_id):
    try:
        if raw is None or len(raw) > _LIMIT:
            return _fallback(status, "partial")
        if not raw:
            return _fallback(status, "empty")
        text = raw.decode("utf-8-sig").strip()
        if not text:
            return _fallback(status, "empty")
        if text.startswith("<") or "\x00" in text:
            return _fallback(status, "unavailable")
        body = parse_json(text) if media.endswith("json") or text.startswith(("{", "[")) else text
        if isinstance(body, dict) and "jsonrpc" in body:
            err = body.get("error")
            # Client libraries may rewrite the frame ID. Never publish another
            # operation's error, even if it arrived with a rejected HTTP POST.
            if (
                body["jsonrpc"] != "2.0"
                or type(body.get("id")) is not type(rpc_id)
                or body["id"] != rpc_id
                or not isinstance(err, dict)
                or type(err.get("code")) is not int
                or not isinstance(err.get("message"), str)
            ):
                return _fallback(status, "unavailable")
            return rpc_projection(err["code"], err["message"], err.get("data"))
        clean = Redactor()
        detail = clean.clean(body)
        message = _reason(detail) or compact(detail)
        return {"diagnostic": clean.diagnostic("http", message, detail)}
    except Exception:
        return {"diagnostic": unavailable("http")}
