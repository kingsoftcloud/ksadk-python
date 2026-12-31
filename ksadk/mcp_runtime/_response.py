"""Bind MCP replies to their original requests before client-side normalization."""

from __future__ import annotations

import asyncio
import re

from ksadk._mcp_compat import httpx_module

from ._diagnostics import Redactor, _reason, compact, parse_json, unavailable
from ._errors import rpc_projection

_LIMIT = 64 * 1024
_EVENT_LIMIT = 1024 * 1024
# 1.x allows larger SSE payloads. Bound the extra copy used for attribution
# separately from diagnostic capture and fail closed above that budget.
_MAX_FRAME_BYTES = 16 * _EVENT_LIMIT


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
    def __init__(self, original, result, status, rpc_id, confirm):
        self.confirm = confirm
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
            self.result.update(
                _decode(data, "application/json", self.status, self.rpc_id, self.confirm)
            )

    async def aclose(self):
        await self.original.aclose()


def _fallback(status, capture):
    message = f"HTTP {status}"
    if capture == "empty":
        message += " (empty response)"
    return {"diagnostic": Redactor().diagnostic("http", message, capture=capture)}


async def capture_error(response, rpc_id, *, confirm=None):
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
            response.stream = _ObservedJSON(response.stream, result, status, rpc_id, confirm)
            return result
        else:
            stream = _PrefixStream(response.stream)
            response.stream = stream
            raw = await stream.preview()
        return _decode(raw, media, status, rpc_id, confirm)
    except Exception:
        return {"diagnostic": unavailable("http")}


def _bound_frame(body, rpc_id):
    """Do not accept a result as a denial, or conflate a string ID with a number."""
    if (
        not isinstance(body, dict)
        or body.get("jsonrpc") != "2.0"
        or type(body.get("id")) is not type(rpc_id)
        or body["id"] != rpc_id
        or "method" in body
        or ("result" in body) == ("error" in body)
    ):
        return False
    err = body.get("error")
    return "result" in body or (
        isinstance(err, dict)
        and type(err.get("code")) is int
        and isinstance(err.get("message"), str)
    )


def _decode(raw, media, status, rpc_id, confirm):
    try:
        if raw is None or len(raw) > _LIMIT:
            return _fallback(status, "partial")
        text = raw.decode("utf-8-sig").strip()
        if not text:
            if confirm:
                confirm()
            return _fallback(status, "empty")
        if text.startswith("<") or "\x00" in text:
            return _fallback(status, "unavailable")
        body = parse_json(text) if media.endswith("json") or text.startswith(("{", "[")) else text
        # Keep the decision about releasing a dispatch independent of redaction
        # and any server-supplied business code or error string.
        if isinstance(body, dict) and {"jsonrpc", "id", "method", "result"} & body.keys():
            if not _bound_frame(body, rpc_id) or "result" in body:
                return {**_fallback(status, "unavailable"), "_unbound_frame": True}
            if confirm:
                confirm()
            err = body["error"]
            return rpc_projection(err["code"], err["message"], err.get("data"))
        if confirm and (
            isinstance(body, str)
            or (
                isinstance(body, dict)
                and not {
                    "content",
                    "isError",
                    "is_error",
                    "structuredContent",
                    "structured_content",
                    "success",
                    "ok",
                }
                & body.keys()
            )
        ):
            confirm()
        clean = Redactor()
        detail = clean.clean(body)
        message = _reason(detail) or compact(detail)
        return {"diagnostic": clean.diagnostic("http", message, detail)}
    except Exception:
        return {"diagnostic": unavailable("http")}


class _Events:
    """Read SSE message data from decoded chunks, including split CRLF and data lines."""

    def __init__(self):
        self.pending = []
        self.event = ""
        self.data = []
        self.size = 0
        self.skip_lf = False

    def feed(self, text):
        if self.skip_lf:
            text = text.removeprefix("\n")
        self.skip_lf = text.endswith("\r")
        lines = re.split(r"\r\n?|\n", text)
        for index, part in enumerate(lines):
            self.size += len(part.encode())
            if self.size > _MAX_FRAME_BYTES:
                yield None
                return
            if part:
                self.pending.append(part)
            if index == len(lines) - 1:
                break
            line = "".join(self.pending)
            self.pending.clear()
            if not line:
                if self.data and self.event in ("", "message"):
                    yield "\n".join(self.data)
                self.event, self.data, self.size = "", [], 0
            elif line == "event" or line.startswith("event:"):
                self.event = line[6:].removeprefix(" ")
            elif line == "data" or line.startswith("data:"):
                self.data.append(line[5:].removeprefix(" "))


def _observe_events(response, on_frame, abort, evidence):
    """Inspect only text the streamable HTTP client reads. Never drain an SSE stream."""
    original = response.aiter_text

    async def observe(*args, **kwargs):
        del response.aiter_text
        events = _Events()
        async for chunk in original(*args, **kwargs):
            if events:
                for raw in events.feed(chunk):
                    if raw is None:
                        evidence["diagnostic"]["capture"] = "partial"
                        evidence["_unbound_frame"] = True
                        abort()
                        return
                    try:
                        if not raw:
                            continue
                        if len(raw.encode()) > _EVENT_LIMIT:
                            # Still check the ID before yielding the final chunk.
                            settled = await asyncio.to_thread(on_frame, raw, capture=False)
                        else:
                            settled = on_frame(raw)
                        if settled:
                            events = None
                            break
                    except (ValueError, RecursionError):
                        abort()
                        return
            yield chunk

    # Both MCP generations consume the decoded text iterator. This hook is
    # scoped to one response, including gzip and split UTF-8 code points.
    response.aiter_text = observe


async def observe_reply(response, rpc_id, evidence, abort):
    """Do not use a client's synthesized code as evidence of a server RPC error."""
    status = response.status_code
    media = response.headers.get("content-type", "").partition(";")[0].strip().lower()
    evidence.update(_fallback(status, "unavailable"))
    if media in {"text/plain", "application/json", "text/event-stream", "application/problem+json"}:
        evidence["diagnostic"]["media_type"] = media

    def observe(raw, *, capture=True):
        frame = parse_json(raw)
        if isinstance(frame, dict) and "method" in frame and not {"error", "result"} & frame.keys():
            return False  # e.g. progress notification
        if not _bound_frame(frame, rpc_id):
            raise ValueError("MCP response does not match request")
        if not capture:
            evidence["diagnostic"]["capture"] = "partial"
            evidence["_unbound_frame"] = True
            return True
        evidence.clear()
        if "error" in frame:
            err = frame["error"]
            evidence.update(rpc_projection(err["code"], err["message"], err.get("data")))
        return True

    if media == "text/event-stream":
        _observe_events(response, observe, abort, evidence)
    elif media == "application/json" and status != 202:
        # Both generations already read a complete JSON reply. HTTPX caches
        # these bytes, so the original parser receives the same body once.
        raw = await response.aread()
        # Large tool results are still delivered intact. Keep their extra
        # validation off the event loop and never retain the parsed tree.
        valid = await asyncio.to_thread(observe, raw) if len(raw) > _LIMIT else observe(raw)
        if not valid:
            raise ValueError("Missing MCP response")
    elif status != 202 and httpx_module().__name__ == "httpx":
        # 1.x sends an unbound exception to the session and leaves the original
        # request waiting indefinitely when the response media is unsupported.
        raise ValueError("Unsupported MCP response")
