"""mem0 backend 与 harness memory policy 的加固回归测试。"""

from __future__ import annotations

import json
import urllib.error
from unittest.mock import MagicMock, patch

import pytest


def _backend(**overrides):
    from ksadk.memory.adk.backends.mem0_ltm_backend import Mem0LTMBackend

    params = {
        "api_key": "gw-key",
        "memory_id": "mem-1",
        "user_id": "uid",
        "base_url": "http://mem0.example.com",
    }
    params.update(overrides)
    return Mem0LTMBackend(**params)


class TestMem0ErrorHandling:
    def test_http_error_body_is_not_copied_into_last_error(self, caplog):
        backend = _backend()
        body = b'{"error":"leaked-memory-content"}'
        error = urllib.error.HTTPError(
            "http://mem0.example.com/v3/memories/add/", 401, "Unauthorized", {}, MagicMock(read=lambda: body)
        )

        with patch("urllib.request.urlopen", side_effect=error):
            assert backend.save_memory("user1", ['{"role":"user","parts":[{"text":"hi"}]}']) is False

        assert "401" in backend.last_error
        assert "leaked-memory-content" not in backend.last_error
        assert "leaked-memory-content" not in caplog.text

    def test_search_forwards_top_k(self):
        backend = _backend()
        captured: list[dict] = []
        response = MagicMock()
        response.read.return_value = b'{"results": []}'
        response.__enter__ = MagicMock(return_value=response)
        response.__exit__ = MagicMock(return_value=False)

        def _urlopen(request, timeout=None):
            captured.append(json.loads(request.data.decode("utf-8")))
            return response

        with patch("urllib.request.urlopen", side_effect=_urlopen):
            assert backend.search_memory("user1", "drinks", top_k=7) == []

        assert captured[0]["top_k"] == 7
        assert captured[0]["user_id"] == "user1"

    def test_missing_user_id_fails_before_any_request(self):
        backend = _backend(user_id="")

        with patch("urllib.request.urlopen") as urlopen:
            assert backend.search_memory("", "drinks") == []
            assert backend.save_memory("", ["plain text"]) is False

        urlopen.assert_not_called()
        assert "user_id" in backend.last_error

    def test_unexpected_search_payload_reports_error(self):
        backend = _backend()
        response = MagicMock()
        response.read.return_value = b"null"
        response.__enter__ = MagicMock(return_value=response)
        response.__exit__ = MagicMock(return_value=False)

        with patch("urllib.request.urlopen", return_value=response):
            assert backend.search_memory("user1", "drinks") == []

        assert backend.last_error

    def test_memories_key_is_accepted(self):
        backend = _backend()
        response = MagicMock()
        response.read.return_value = json.dumps({"memories": ["likes tea"]}).encode("utf-8")
        response.__enter__ = MagicMock(return_value=response)
        response.__exit__ = MagicMock(return_value=False)

        with patch("urllib.request.urlopen", return_value=response):
            assert backend.search_memory("user1", "drinks") == ["likes tea"]






class TestMem0HardeningFollowups:
    def test_missing_memory_id_fails_before_request(self):
        backend = _backend(memory_id="")

        with patch("urllib.request.urlopen") as urlopen:
            assert backend.save_memory("user1", ["hello"]) is False
            assert backend.search_memory("user1", "hello") == []

        urlopen.assert_not_called()
        assert "MEM0_MEMORY_ID" in backend.last_error

    def test_save_memory_extracts_content_field_when_parts_missing(self):
        backend = _backend()
        captured: list[dict] = []
        response = MagicMock()
        response.read.return_value = b"{}"
        response.__enter__ = MagicMock(return_value=response)
        response.__exit__ = MagicMock(return_value=False)

        def _urlopen(request, timeout=None):
            captured.append(json.loads(request.data.decode("utf-8")))
            return response

        with patch("urllib.request.urlopen", side_effect=_urlopen):
            event = json.dumps({"role": "assistant", "content": "prefers green tea"})
            assert backend.save_memory("user1", [event]) is True

        assert captured[0]["messages"] == [{"role": "assistant", "content": "prefers green tea"}]

    def test_no_redirect_handler_rejects_3xx(self):
        import urllib.request

        from ksadk.memory.adk.backends.mem0_ltm_backend import _NoRedirectHandler

        handler = _NoRedirectHandler()
        req = urllib.request.Request("https://mem0.example/v3/memories/add/", method="POST")
        with pytest.raises(urllib.error.HTTPError) as exc_info:
            handler.redirect_request(req, None, 302, "Found", {}, "https://evil.example/")
        assert exc_info.value.code == 302

    @pytest.mark.asyncio
    async def test_stream_responses_drains_events_on_error_and_cancelled(self):
        from ksadk.conversations.runtime_streaming import _stream_responses_semantic_events

        for event_type in ("error", "cancelled"):
            drained = False

            async def _events():
                nonlocal drained
                yield {"type": event_type, "message": "boom"}
                drained = True

            chunks = [
                chunk
                async for chunk in _stream_responses_semantic_events(
                    events=_events(),
                    model="m",
                    session_id="s1",
                    custom_metadata=None,
                    include_agentengine_metadata=False,
                    response_id="resp_1",
                )
            ]
            assert chunks
            assert drained is True
