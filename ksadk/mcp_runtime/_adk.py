"""ADK-only MCP types, loaded when constructing an ADK connection."""

from typing import Any

from pydantic import Field

from ksadk.compat.adk_compat import (
    CheckableMcpHttpClientFactory,
    StreamableHTTPConnectionParams,
)

try:
    from ksadk.compat.adk_compat import SseConnectionParams as _SseConnectionParams
except Exception:  # pragma: no cover - optional when ADK omits SseConnectionParams
    _SseConnectionParams = None

_REBUILD_NS: dict[str, Any] = {
    "CheckableMcpHttpClientFactory": CheckableMcpHttpClientFactory,
}


class _RedactedStreamableHTTPConnectionParams(StreamableHTTPConnectionParams):
    """Keep process-scoped MCP connection material out of debug reprs."""

    url: str = Field(repr=False)
    headers: dict[str, Any] | None = Field(default=None, repr=False)


_RedactedStreamableHTTPConnectionParams.model_rebuild(_types_namespace=_REBUILD_NS)


if _SseConnectionParams is not None:

    class _RedactedSseConnectionParams(_SseConnectionParams):
        """Keep process-scoped SSE MCP connection material out of debug reprs."""

        url: str = Field(repr=False)
        headers: dict[str, Any] | None = Field(default=None, repr=False)

    _RedactedSseConnectionParams.model_rebuild(_types_namespace=_REBUILD_NS)
else:
    _RedactedSseConnectionParams = None
