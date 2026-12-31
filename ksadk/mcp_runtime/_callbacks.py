"""Opt-in, process-local observation of a single MCP business attempt."""

from __future__ import annotations

import asyncio
import inspect
import logging
from collections.abc import Mapping
from dataclasses import dataclass
from types import MappingProxyType
from typing import Any, Literal

from ._diagnostics import safe_log

logger = logging.getLogger(__name__)
BODY_LIMIT = 1024 * 1024
_CHUNK_SIZE = 64 * 1024
_CHUNK_BUDGET = 0.5
_CALLBACK_TIMEOUT = 1.0


@dataclass(frozen=True, slots=True, repr=False)
class McpResponse:
    """Sensitive, read-only response available to the application's callback only.

    The HTTP entity is decoded, with SSE limited to the matching message's data.
    A partial body is a bounded preview. Use the chunk callback for larger replies.
    No request headers, credentials or internal dispatch handles are attached.
    """

    request_id: str | None
    attempt: int
    source: Literal["tool", "rpc", "http", "transport"]
    http_status: int | None
    media_type: str | None
    capture: Literal["complete", "partial", "empty", "unavailable"]
    result: Mapping[str, Any] | None = None
    rpc_error: Mapping[str, Any] | None = None
    body: bytes | None = None
    binding: Literal["rpc_id", "http"] | None = None


def _freeze(value):
    if isinstance(value, Mapping):
        return MappingProxyType({key: _freeze(child) for key, child in value.items()})
    if isinstance(value, (list, tuple)):
        return tuple(_freeze(child) for child in value)
    if value is None or type(value) in (str, int, float, bool, bytes):
        return value
    raise TypeError("expected JSON-compatible MCP data")


async def _invoke(callback, *args):
    if inspect.iscoroutinefunction(callback):
        return await callback(*args)
    # A synchronous callback must not monopolize the transport's event loop.
    result = await asyncio.to_thread(callback, *args)
    if inspect.isawaitable(result):
        return await result
    return result


def _interrupted(error):
    # Keep the MCP transport importable without the optional LangGraph integration.
    try:
        from langgraph.errors import GraphInterrupt
    except ImportError:
        return False
    return isinstance(error, GraphInterrupt) or (
        isinstance(error, BaseExceptionGroup) and error.subgroup(GraphInterrupt) is not None
    )


class ResponseAttempt:
    """Hold raw data outside the log/trace, error and durable receipt objects."""

    def __init__(
        self, exchange, *, request_id, attempt, on_mcp_response=None, on_mcp_body_chunk=None
    ):
        self._callback = on_mcp_response
        self._chunk = on_mcp_body_chunk
        self._request_id = request_id
        self._number = attempt
        self._exchange = exchange
        self._status = self._media = self._body = self._frame = self._binding = None
        self._capture = "unavailable"
        self._chunk_budget = _CHUNK_BUDGET
        self._interrupt = None
        self._done = False
        if exchange is not None and (on_mcp_response is not None or on_mcp_body_chunk is not None):
            exchange.raw_attempt = self

    def headers(self, response):
        self._status = response.status_code
        self._media = (
            response.headers.get("content-type", "").partition(";")[0].strip().lower() or None
        )

    async def entity(self, data: bytes, *, frame=None, partial=False, binding="http"):
        """Called only after the transport has attributed this entity or SSE message."""
        if self._done:
            return
        if partial or len(data) > BODY_LIMIT:
            self._capture = "partial"
        else:
            self._capture = "complete" if data else "empty"
        self._binding = binding
        if self._callback is not None:
            self._body = data[:BODY_LIMIT]
            self._frame = frame
        if self._chunk is not None:
            await self.chunks(data)

    @property
    def wants_chunks(self):
        return self._chunk is not None and not self._done

    async def chunks(self, data):
        if self._done or self._chunk is None:
            return
        loop = asyncio.get_running_loop()
        start = loop.time()
        try:
            async with asyncio.timeout(self._chunk_budget):
                for offset in range(0, len(data), _CHUNK_SIZE):
                    chunk = data[offset : offset + _CHUNK_SIZE]
                    await _invoke(self._chunk, self._request_id, self._number, chunk)
        except asyncio.CancelledError as exc:
            if asyncio.current_task().cancelling():
                raise
            self._interrupt = exc
            self._chunk = None
            self._capture = "partial"
        except Exception as exc:
            if _interrupted(exc):
                # Propagate outside the HTTP task and dispatch decision.
                self._interrupt = exc
            self._chunk = None
            self._capture = "partial"
            safe_log(logger, logging.WARNING, "MCP response chunk callback stopped")
        finally:
            self._chunk_budget -= loop.time() - start

    def _snapshot(self, result):
        source = "http" if self._status is not None else "transport"
        payload = error = None
        if self._frame is not None:
            if "error" in self._frame:
                source, error = "rpc", self._frame["error"]
            elif "result" in self._frame:
                source, payload = "tool", self._frame["result"]
        elif result is not None:
            # Legacy sessions may only provide a validated model result.
            source = "tool"
            payload = (
                result.model_dump(mode="json", by_alias=True)
                if hasattr(result, "model_dump")
                else result
            )
            if self._capture == "unavailable":
                self._capture = "complete"
        return McpResponse(
            request_id=self._request_id,
            attempt=self._number,
            source=source,
            http_status=self._status,
            media_type=self._media,
            capture=self._capture,
            result=_freeze(payload),
            rpc_error=_freeze(error),
            body=self._body,
            binding=self._binding,
        )

    async def deliver(self, result=None) -> bool:
        """Run after the receipt decision. True can add a diagnostic, never retry."""
        if self._done:
            return False
        self._done = True
        try:
            if self._interrupt is not None:
                raise self._interrupt
            if self._callback is None:
                return False
            snapshot = self._snapshot(result)
            async with asyncio.timeout(_CALLBACK_TIMEOUT):
                return await _invoke(self._callback, snapshot) is True
        except Exception as exc:
            if _interrupted(exc):
                raise
            # Never include exception text, the callback, or its argument.
            safe_log(logger, logging.WARNING, "MCP response callback failed")
            return False
        finally:
            if getattr(self._exchange, "raw_attempt", None) is self:
                self._exchange.raw_attempt = None
            self._exchange = self._frame = self._body = self._interrupt = None
            self._callback = self._chunk = None
