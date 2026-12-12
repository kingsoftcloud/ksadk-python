"""Mem0 platform HTTP API long-term memory backend.

Through mem0 platform gateway API implements memory write and semantic search.
Environment variables:
    MEM0_API_KEY: Platform gateway API key (format: {account_id}.{instance_id}:{api_key})
    MEM0_MEMORY_ID: mem0 instance ID
    MEM0_USER_ID: User ID
    MEM0_BASE_URL: Platform gateway base URL
"""

from __future__ import annotations

import http.client
import json
import logging
import os
import threading
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, List, Set

from pydantic import ConfigDict, PrivateAttr

from ksadk.common.cloud_headers import build_component_headers

from ksadk.memory.adk.backends.base_ltm_backend import (
    CAP_ADD,
    CAP_SEARCH,
    BaseLongTermMemoryBackend,
)

logger = logging.getLogger(__name__)

#: 响应体限制读取量，但不写入日志；网关可能回显记忆正文或凭证。
_BODY_LOG_LIMIT = 200
_MAX_RESPONSE_BYTES = 10 * 1024 * 1024
_ADD_PATH = "/v3/memories/add/"
_SEARCH_PATH = "/v2/memories/search/"
_STDLIB_URLOPEN = urllib.request.urlopen


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Refuse 3xx redirects so Authorization: Token is never forwarded elsewhere."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise urllib.error.HTTPError(
            req.full_url, code, f"Redirect not allowed: {msg}", headers, fp
        )


_NO_REDIRECT_OPENER = urllib.request.build_opener(
    urllib.request.ProxyHandler({}),
    _NoRedirectHandler(),
)


class _Mem0HTTPError(RuntimeError):
    """Non-2xx gateway response (``code`` + truncated ``body`` for diagnosis)."""

    def __init__(self, code: int, body: str) -> None:
        super().__init__(f"mem0 gateway HTTP {code}")
        self.code = code
        self.body = body


class Mem0LTMBackend(BaseLongTermMemoryBackend):
    """mem0 platform HTTP API backend.

    Delegates memory storage and retrieval to the mem0 platform gateway.
    Credentials are injected by agentengine-server via environment variables.

    The mem0 gateway API uses:
    - Authentication: ``Authorization: Token {api_key}`` (not Bearer)
    - Save: ``POST /v3/memories/add/`` with ``messages``/``memory_id``/``user_id``
    - Search: ``POST /v2/memories/search/`` with ``memory_id``/``user_id``/``query``
    """

    api_key: str = ""
    memory_id: str = ""
    user_id: str = ""
    base_url: str = ""
    last_error: str = ""
    #: 写入路径在请求收尾时执行，超时压短，避免拖住对话完成。
    save_timeout_seconds: float = 5.0
    search_timeout_seconds: float = 15.0
    _error_lock: threading.Lock = PrivateAttr(default_factory=threading.Lock)

    model_config = ConfigDict(arbitrary_types_allowed=True)

    def _set_last_error(self, message: str) -> None:
        with self._error_lock:
            self.last_error = message

    def model_post_init(self, __context: Any) -> None:
        if not self.api_key:
            logger.warning(
                "Mem0LTMBackend: MEM0_API_KEY not provided. "
                "Set MEM0_API_KEY/MEM0_MEMORY_ID to activate mem0 backend."
            )
        logger.info(
            "Mem0LTMBackend initialized: base_url=%s, memory_id=%s",
            self.base_url,
            self.memory_id,
        )

    def _get_headers(self) -> dict[str, str]:
        return build_component_headers(
            {
                "Authorization": f"Token {self.api_key}",
                "Content-Type": "application/json",
            },
            component_env=os.environ.get("KSADK_COMPONENT_ENV", ""),
        )

    def _resolve_user_id(self, user_id: str) -> str | None:
        """Resolve the memory partition key, falling back to configured MEM0_USER_ID."""

        resolved = str(user_id or "").strip() or str(self.user_id or "").strip()
        if not resolved:
            self._set_last_error("mem0 user_id is required")
            logger.error("mem0 call rejected: no user_id for memory_id=%s", self.memory_id)
            return None
        return resolved

    def _open(self, request: urllib.request.Request, *, timeout: float):
        # Use the no-redirect, no-proxy opener in production; preserve direct
        # urllib.request.urlopen calls when unit tests monkeypatch urlopen.
        if urllib.request.urlopen is _STDLIB_URLOPEN:
            return _NO_REDIRECT_OPENER.open(request, timeout=timeout)
        return urllib.request.urlopen(request, timeout=timeout)

    def _post(self, path: str, payload: dict[str, Any], *, timeout: float) -> Any:
        """POST one JSON document and return the decoded body (``{}`` when empty)."""

        parsed = urllib.parse.urlparse(self.base_url)
        if parsed.scheme not in {"http", "https"} or not parsed.netloc:
            raise _Mem0HTTPError(0, "invalid base_url scheme")
        url = f"{self.base_url.rstrip('/')}{path}"
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        request = urllib.request.Request(
            url,
            data=data,
            method="POST",
            headers=self._get_headers(),
        )
        try:
            with self._open(request, timeout=timeout) as response:
                raw = response.read(_MAX_RESPONSE_BYTES)
        except urllib.error.HTTPError as exc:  # 4xx/5xx：urllib 抛错，响应体仍可读
            try:
                if exc.fp:
                    try:
                        raw_err = exc.read(_BODY_LOG_LIMIT * 4)
                    except TypeError:
                        raw_err = exc.read()
                    body = raw_err.decode("utf-8", errors="replace")
                else:
                    body = ""
            finally:
                exc.close()
            logger.warning("mem0 %s failed: HTTP %s", path, exc.code)
            raise _Mem0HTTPError(exc.code, body) from exc
        except (urllib.error.URLError, TimeoutError, http.client.HTTPException, OSError) as exc:
            reason = getattr(exc, "reason", None) or str(exc)
            raise _Mem0HTTPError(0, str(reason)) from exc

        if not raw:
            return {}
        try:
            return json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise _Mem0HTTPError(0, "invalid JSON body") from exc

    def save_memory(self, user_id: str, event_strings: List[str], **kwargs) -> bool:
        """Save memories to mem0 platform via HTTP API.

        The mem0 gateway expects ``messages`` as a list of role/content dicts.
        Each event_string is parsed as JSON to extract role and text, falling
        back to plain text with role="user".
        """
        if not event_strings:
            return True
        if not self.api_key or not self.base_url or not self.memory_id:
            self._set_last_error("MEM0_API_KEY, MEM0_BASE_URL or MEM0_MEMORY_ID not configured")
            logger.error(self.last_error)
            return False

        resolved_user_id = self._resolve_user_id(user_id)
        if resolved_user_id is None:
            return False

        self._set_last_error("")

        # Merge all event strings into a single messages list to avoid
        # duplicate memory extraction from the same conversation turn.
        messages: list[dict[str, str]] = []
        for event_str in event_strings:
            try:
                event = json.loads(event_str)
            except (json.JSONDecodeError, TypeError):
                event = {}
            role = str(event.get("role") or "user") if isinstance(event, dict) else "user"
            parts = event.get("parts") if isinstance(event, dict) else None
            text = " ".join(
                str(part.get("text") or "")
                for part in (parts or ())
                if isinstance(part, dict)
            ).strip()
            if not text and isinstance(event, dict):
                raw_content = event.get("content") or event.get("text")
                if isinstance(raw_content, str):
                    text = raw_content.strip()
            if not text:
                text = str(event_str)
            if text.strip():
                messages.append({"role": role, "content": text})

        if not messages:
            return True

        payload = {
            "messages": messages,
            "memory_id": self.memory_id,
            "user_id": resolved_user_id,
        }
        try:
            self._post(_ADD_PATH, payload, timeout=self.save_timeout_seconds)
        except _Mem0HTTPError as exc:
            # 只把状态码写进 last_error：网关响应体可能包含记忆正文。
            self._set_last_error(f"mem0 save failed: {exc}")
            logger.error("mem0 save failed for memory_id=%s: %s", self.memory_id, exc)
            return False

        logger.info(
            "Saved %d messages to mem0: memory_id=%s, user=%s",
            len(messages),
            self.memory_id,
            _mask(resolved_user_id),
        )
        return True

    def search_memory(self, user_id: str, query: str, top_k: int = 5, **kwargs) -> List[str]:
        """Search memories from mem0 platform via HTTP API.

        The mem0 gateway uses ``POST /v2/memories/search/`` with JSON body containing
        ``memory_id``, ``user_id``, ``query`` (and ``top_k`` when requested).
        The response contains ``results`` with ``memory`` fields.
        """
        if not self.api_key or not self.base_url or not self.memory_id:
            self._set_last_error("MEM0_API_KEY, MEM0_BASE_URL or MEM0_MEMORY_ID not configured")
            logger.error(self.last_error)
            return []

        resolved_user_id = self._resolve_user_id(user_id)
        if resolved_user_id is None:
            return []

        self._set_last_error("")
        payload: dict[str, Any] = {
            "memory_id": self.memory_id,
            "user_id": resolved_user_id,
            "query": query,
        }
        limit = int(top_k) if isinstance(top_k, int) and not isinstance(top_k, bool) and top_k > 0 else 0
        if limit:
            payload["top_k"] = limit

        try:
            data = self._post(_SEARCH_PATH, payload, timeout=self.search_timeout_seconds)
        except _Mem0HTTPError as exc:
            self._set_last_error(f"mem0 search failed: {exc}")
            logger.error("mem0 search failed for memory_id=%s: %s", self.memory_id, exc)
            return []

        memories = self._extract_memories(data)
        if memories is None:
            self._set_last_error("mem0 search returned an unexpected payload")
            logger.error(
                "mem0 search payload invalid for memory_id=%s: type=%s",
                self.memory_id,
                type(data).__name__,
            )
            return []

        logger.info(
            "Retrieved %d memories from mem0: memory_id=%s, user=%s",
            len(memories),
            self.memory_id,
            _mask(resolved_user_id),
        )
        return memories[:limit] if limit else memories

    @staticmethod
    def _extract_memories(data: Any) -> list[str] | None:
        """Normalize both list and ``{"results": [...]}`` gateway shapes; ``None`` if invalid."""

        if isinstance(data, list):
            results: Any = data
        elif isinstance(data, dict):
            # 网关按版本返回 ``results`` 或 ``memories``，两者都要接受。
            results = data.get("results")
            if results is None:
                results = data.get("memories", [])
        else:
            return None
        if not isinstance(results, list):
            return None
        memories: list[str] = []
        for item in results:
            if isinstance(item, str):
                if item:
                    memories.append(item)
            elif isinstance(item, dict):
                text = item.get("memory") or item.get("content") or item.get("text") or ""
                if text:
                    memories.append(str(text))
        return memories

    def capabilities(self) -> Set[str]:
        return {CAP_SEARCH, CAP_ADD}


def _mask(value: str) -> str:
    """Log-safe identifier: keep a short prefix only."""

    text = str(value or "")
    return text if len(text) <= 4 else f"{text[:4]}***"
