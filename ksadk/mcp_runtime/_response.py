"""Bind MCP replies to their original requests before client-side normalization."""

from __future__ import annotations

import asyncio
import json
import re
import zlib

from ksadk._mcp_compat import httpx_module

from ._callbacks import BODY_LIMIT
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
        self.tail = None

    async def __aiter__(self):
        for chunk in self.prefix:
            yield bytes(chunk)
        if self.failure is not None:
            raise self.failure
        async for chunk in self._remaining():
            yield chunk

    async def _remaining(self):
        # Do not enqueue a thread-pool callback for each tiny network read.
        pending = bytearray()
        async for chunk in self.iterator:
            if self.tail and self.tail.wants_chunks:
                if len(pending) + len(chunk) >= _LIMIT:
                    if pending:
                        await self.tail.chunks(bytes(pending))
                        pending.clear()
                    await self.tail.chunks(chunk)
                else:
                    pending.extend(chunk)
            yield chunk
        if pending:
            await self.tail.chunks(bytes(pending))

    async def aclose(self):
        try:
            if self.tail and not self.failure:
                # Some protocol clients never read plain HTTP failures. At
                # close no consumer can still need the unbuffered remainder.
                async with asyncio.timeout(0.25):
                    async for _ in self._remaining():
                        if not self.tail.wants_chunks:
                            break
        except Exception:
            pass
        finally:
            await self.original.aclose()

    async def preview(self, limit=_LIMIT):
        size = 0
        try:
            # Bound both work and latency when the protocol library ignores this body.
            async with asyncio.timeout(0.25):
                async for chunk in self.iterator:
                    if limit == BODY_LIMIT and len(chunk) < _LIMIT:
                        if (
                            not self.prefix
                            or not isinstance(self.prefix[-1], bytearray)
                            or len(self.prefix[-1]) >= _LIMIT
                        ):
                            self.prefix.append(bytearray())
                        self.prefix[-1].extend(chunk)
                    else:
                        self.prefix.append(chunk)
                    size += len(chunk)
                    if size > limit or len(self.prefix) > 128:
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


_TOOL_FIELDS = frozenset(
    {"content", "isError", "is_error", "structuredContent", "structured_content", "success", "ok"}
)


def _wrapped_reply(body, *, denial=False):
    """A wrapper or mislabelled SSE stream does not establish the original RPC ID."""
    pending = [body]
    while pending:
        item = pending.pop()
        if isinstance(item, dict):
            if item is not body and (
                "jsonrpc" in item
                or ("id" in item and ("result" in item or "error" in item))
                or (denial and "content" in item and ("isError" in item or "is_error" in item))
                or (
                    denial
                    and isinstance(item.get("result"), dict)
                    and _TOOL_FIELDS.intersection(item["result"])
                )
            ):
                return True
            pending.extend(item.values())
        elif isinstance(item, list):
            pending.extend(item)
        elif isinstance(item, str):
            # A JSON string can itself encode a reply. Inspect structured
            # values, never infer a result from a provider's prose.
            if item.lstrip().startswith(("{", "[")):
                try:
                    pending.append(parse_json(item))
                except (json.JSONDecodeError, RecursionError):
                    pass
            elif "data:" in item and any(
                line.startswith("data:") and line[5:].lstrip().startswith(("{", "["))
                for line in item.splitlines()
            ):
                return True
    return False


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
        body = (
            parse_json(text) if media.endswith("json") or text.startswith(("{", "[", '"')) else text
        )
        # Keep the decision about releasing a dispatch independent of redaction
        # and any server-supplied business code or error string.
        if confirm and (
            (isinstance(body, dict) and _TOOL_FIELDS.intersection(body))
            or _wrapped_reply(body, denial=True)
        ):
            return {**_fallback(status, "unavailable"), "_unbound_frame": True}
        if isinstance(body, dict) and {"jsonrpc", "id", "method", "result"} & body.keys():
            if not _bound_frame(body, rpc_id) or "result" in body:
                return {**_fallback(status, "unavailable"), "_unbound_frame": True}
            if confirm:
                confirm()
            err = body["error"]
            return rpc_projection(err["code"], err["message"], err.get("data"))
        if confirm and isinstance(body, (str, dict)):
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
        self.cursor = None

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
            elif line == "id" or line.startswith("id:"):
                value = line[3:].removeprefix(" ")
                if "\0" not in value:
                    self.cursor = value or None


def _observe_events(response, on_frame, abort, evidence, attempt, on_cursor, legacy):
    """Inspect only text the streamable HTTP client reads. Never drain an SSE stream."""
    original = response.aiter_text

    async def observe(*args, **kwargs):
        nonlocal attempt, abort
        del response.aiter_text
        events = _Events()

        def invalid_frame():
            nonlocal events
            # On a resumable stream, normal EOF tells the 2.x client to
            # reconnect. Reject the bad frame without starting another GET.
            if httpx_module().__name__ == "httpx2" and (
                events.cursor or response.request.method == "GET"
            ):
                events = None
                raise httpx_module().SSEError("Invalid MCP response") from None
            abort()

        async def end_of_stream():
            if events is None or (legacy and not legacy.abort):
                return
            if events.size or events.pending:
                # Never expose an unfinished event before its RPC ID is known.
                evidence["diagnostic"]["capture"] = "partial"
                if attempt:
                    await attempt.entity(b"", partial=True)
            if (
                not events.cursor
                and abort
                and httpx_module().__name__ == "httpx"
                and response.request.method != "GET"
            ):
                # 1.x otherwise leaves the call waiting for an event that can
                # no longer arrive. A resumable stream is still owned by MCP.
                abort()

        try:
            async for chunk in original(*args, **kwargs):
                if events:
                    for raw in events.feed(chunk):
                        if legacy:
                            # GET opens before initialize and may carry messages for
                            # other RPCs. Bind only during the actual business POST.
                            if not legacy.abort or not legacy._request or legacy._ambiguous:
                                if raw is None:
                                    events = _Events()
                                continue
                            abort = legacy.abort
                            attempt = getattr(legacy, "raw_attempt", None)
                            legacy._evidence = evidence
                        if raw is None:
                            evidence["diagnostic"]["capture"] = "partial"
                            evidence["_unbound_frame"] = True
                            invalid_frame()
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
                                if legacy:
                                    legacy.status = response.status_code
                                if attempt:
                                    if legacy:
                                        attempt.headers(response)
                                    await attempt.entity(
                                        raw.encode(), frame=settled, binding="rpc_id"
                                    )
                                events = None
                                break
                        except (ValueError, RecursionError):
                            invalid_frame()
                            return
                    if on_cursor and (not events or events.cursor):
                        on_cursor(response.request.url, events.cursor if events else None)
                yield chunk
        except Exception:
            await end_of_stream()
            raise
        await end_of_stream()

    # Both MCP generations consume the decoded text iterator. This hook is
    # scoped to one response, including gzip and split UTF-8 code points.
    response.aiter_text = observe


async def observe_reply(
    response, rpc_id, evidence, abort, *, attempt=None, on_cursor=None, on_result=None, legacy=None
):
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
        expected = legacy._request[1] if legacy else rpc_id
        if legacy and isinstance(frame, dict) and str(frame.get("id")) != str(expected):
            return False
        if not _bound_frame(frame, expected):
            raise ValueError("MCP response does not match request")
        if on_result is not None and isinstance(frame.get("result"), dict):
            result = frame["result"]
            # Keep no extra large parsed tree. Explicit flags still survive
            # normalization in MCP clients that drop extension fields.
            if not capture or len(raw) > BODY_LIMIT:
                result = {k: False for k in ("ok", "success") if result.get(k) is False}
            on_result(result)
        if not capture:
            evidence["diagnostic"]["capture"] = "partial"
            evidence["_unbound_frame"] = True
            return frame
        evidence.clear()
        if "error" in frame:
            err = frame["error"]
            evidence.update(rpc_projection(err["code"], err["message"], err.get("data")))
        return frame

    if media == "text/event-stream":
        _observe_events(response, observe, abort, evidence, attempt, on_cursor, legacy)
    elif media == "application/json" and status != 202:
        # Both generations already read a complete JSON reply. HTTPX caches
        # these bytes, so the original parser receives the same body once.
        try:
            raw = await response.aread()
        except Exception:
            if attempt:
                # An interrupted frame cannot establish the original RPC ID.
                await attempt.entity(b"", partial=True)
            raise
        # Large tool results are still delivered intact. Keep their extra
        # validation off the event loop and never retain the parsed tree.
        try:
            frame = await asyncio.to_thread(observe, raw) if len(raw) > _LIMIT else observe(raw)
        except (ValueError, RecursionError):
            if attempt:
                await _raw_entity(response, rpc_id, attempt, raw)
            raise
        if not frame:
            raise ValueError("Missing MCP response")
        if attempt:
            await attempt.entity(raw, frame=frame, binding="rpc_id")
    else:
        if attempt:
            await observe_unparsed(response, rpc_id, attempt)
        if status != 202 and httpx_module().__name__ == "httpx":
            # 1.x sends an unbound exception to the session and leaves the original
            # request waiting indefinitely when the response media is unsupported.
            raise ValueError("Unsupported MCP response")


async def _raw_entity(response, rpc_id, attempt, data, *, partial=False):
    """Never pass an unrelated or ambiguous RPC envelope to either callback."""
    try:
        if data.lstrip().startswith((b"{", b"[", b'"', b"\xef\xbb\xbf")):
            if partial:
                await attempt.entity(b"", partial=True)
                return
            try:
                value = (
                    await asyncio.to_thread(parse_json, data)
                    if len(data) > _LIMIT
                    else parse_json(data)
                )
            except (json.JSONDecodeError, UnicodeError):
                value = None  # malformed JSON is still an HTTP body
            wrapped = (
                await asyncio.to_thread(_wrapped_reply, value)
                if len(data) > _LIMIT
                else _wrapped_reply(value)
            )
            if wrapped:
                return
            if isinstance(value, dict) and (
                "jsonrpc" in value or "id" in value and {"error", "result"} & value.keys()
            ):
                if _bound_frame(value, rpc_id):
                    await attempt.entity(data, frame=value, binding="rpc_id")
                elif (
                    response.status_code >= 400
                    and "id" in value
                    and value["id"] is None
                    and "error" in value
                    and _bound_frame(value, None)
                ):
                    # Null IDs cannot authorize a replay. The POST itself
                    # uniquely binds this rejected HTTP response for inspection.
                    await attempt.entity(data, frame=value, binding="http")
                return
        elif b"data:" in data and _wrapped_reply(data.decode("utf-8", errors="replace")):
            return
        await attempt.entity(data, partial=partial)
    except Exception:
        # An optional snapshot must not change protocol handling, including
        # whether a denial is strong enough to release a dispatch claim.
        return


def _decompress(raw, encoding):
    if encoding in ("", "identity"):
        return raw, False
    if encoding not in ("gzip", "deflate"):
        raise ValueError("unsupported content encoding")
    decoder = zlib.decompressobj(31 if encoding == "gzip" else 15)
    data = decoder.decompress(raw, BODY_LIMIT + 1)
    return data, not decoder.eof or bool(decoder.unused_data)


async def observe_unparsed(response, rpc_id, attempt):
    """Observe non-tool HTTP bodies without a second request or unbounded drain."""
    try:
        media = response.headers.get("content-type", "").partition(";")[0].strip().lower()
        if media == "text/event-stream":
            return
        if response.is_stream_consumed:
            await _raw_entity(response, rpc_id, attempt, response.content)
            return
        if (
            response.status_code >= 400
            and media == "application/json"
            and httpx_module().__name__ == "httpx2"
        ):
            # MCP 2 reads JSON errors itself. Observe its decoded entity
            # after the single read, including compressed and large frames.
            original = response.aread

            async def read():
                del response.aread
                try:
                    data = await original()
                except Exception:
                    await attempt.entity(b"", partial=True)
                    raise
                await _raw_entity(response, rpc_id, attempt, data)
                return data

            response.aread = read
            return
        stream = _PrefixStream(response.stream)
        response.stream = stream
        data = await stream.preview(BODY_LIMIT)
        partial = data is None
        if partial:
            data = b"".join(stream.prefix)
        encoding = response.headers.get("content-encoding", "identity").strip().lower()
        data, incomplete = _decompress(data, encoding)
        await _raw_entity(response, rpc_id, attempt, data, partial=partial or incomplete)
        if (
            partial
            and not stream.failure
            and encoding == "identity"
            and not data.lstrip().startswith((b"{", b"[", b"\xef\xbb\xbf"))
            and attempt.wants_chunks
        ):
            stream.tail = attempt
    except Exception:
        return
