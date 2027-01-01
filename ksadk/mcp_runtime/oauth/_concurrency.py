"""Short-lived read coordination for a single hosted OAuth extension."""

import asyncio
import logging
import time
from contextlib import contextmanager

from .._diagnostics import safe_log
from .._request import current_mcp_request_id, diagnostic_request_id

logger = logging.getLogger(__name__)


@contextmanager
def timed(phase):
    start = time.monotonic()
    try:
        yield
    finally:
        elapsed = (time.monotonic() - start) * 1000
        # Phase names are constants. Never include URLs, arguments or credentials.
        safe_log(
            logger,
            logging.INFO if elapsed >= 1000 else logging.DEBUG,
            "OAuth MCP phase=%s elapsed_ms=%.1f request_id=%s",
            phase,
            elapsed,
            diagnostic_request_id(current_mcp_request_id()),
        )


class ConcurrentReads:
    """Share only overlapping reads. The caller owns its own cancellation scope."""

    def __init__(self):
        self._pending = {}

    async def read(self, key, fetch):
        loop = asyncio.get_running_loop()
        key = (loop, key)
        pending = self._pending.get(key)
        if pending is not None:
            ok, value = await asyncio.shield(pending)
            if ok:
                return value
            # A cancelled/failed leader must not transfer its error or context
            # to another invocation. Only side-effect-free reads use this path.
            return await fetch()
        future = self._pending[key] = loop.create_future()
        try:
            result = await fetch()
            future.set_result((True, result))
            return result
        finally:
            self._pending.pop(key, None)
            if not future.done():
                future.set_result((False, None))
