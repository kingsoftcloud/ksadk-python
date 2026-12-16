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


class TestHarnessMemoryPolicyProjection:
    def test_no_memory_env_disables_the_policy(self, monkeypatch):
        for key in ("KSADK_LTM_BACKEND", "KSMEM_MEMORY_ID", "MEM0_API_KEY", "MEM0_MEMORY_ID"):
            monkeypatch.delenv(key, raising=False)

        from ksadk.runtime.factory import _harness_memory_policy

        assert _harness_memory_policy() is None

    def test_mem0_env_projects_to_mem0_provider(self, monkeypatch):
        monkeypatch.delenv("KSADK_LTM_BACKEND", raising=False)
        monkeypatch.delenv("KSMEM_MEMORY_ID", raising=False)
        monkeypatch.setenv("MEM0_BASE_URL", "https://gw.example.com")
        monkeypatch.setenv("MEM0_API_KEY", "key")
        monkeypatch.setenv("MEM0_MEMORY_ID", "mem-id")

        from ksadk.runtime.factory import _harness_memory_policy

        policy = _harness_memory_policy()
        assert policy is not None
        assert policy.enabled is True
        assert policy.provider_ref == "mem0"

    def test_explicit_backend_wins_over_env_credentials(self, monkeypatch):
        monkeypatch.setenv("KSADK_LTM_BACKEND", "local")
        monkeypatch.setenv("MEM0_API_KEY", "key")
        monkeypatch.setenv("MEM0_MEMORY_ID", "mem-id")

        from ksadk.runtime.factory import _harness_memory_policy

        policy = _harness_memory_policy()
        assert policy is not None
        assert policy.provider_ref == "local-sqlite"


class TestHarnessMemoryRuntimeFromPolicy:
    def test_unknown_provider_ref_fails_loudly(self):
        from ksadk.harness.memory_runtime import HarnessMemoryError, HarnessMemoryRuntime
        from ksadk.harness.spec import HarnessSpec, MemoryPolicy

        spec = HarnessSpec(
            agent_revision_ref="agent-revision://demo@1",
            model={"profile_ref": "model-profile://demo@1"},
            prompt={"instructions": "hi"},
            memory_policy=MemoryPolicy(enabled=True, provider_ref="nope"),
        )

        with pytest.raises(HarnessMemoryError):
            HarnessMemoryRuntime.from_policy(spec)

    def test_disabled_policy_returns_none(self):
        from ksadk.harness.memory_runtime import HarnessMemoryRuntime
        from ksadk.harness.spec import HarnessSpec, MemoryPolicy

        spec = HarnessSpec(
            agent_revision_ref="agent-revision://demo@1",
            model={"profile_ref": "model-profile://demo@1"},
            prompt={"instructions": "hi"},
            memory_policy=MemoryPolicy(enabled=False),
        )

        assert HarnessMemoryRuntime.from_policy(spec) is None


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

    def test_managed_harness_runtime_adapter_wires_memory_runtime_from_policy(self, monkeypatch):
        from ksadk.harness.managed_runtime import ManagedHarnessRuntimeAdapter
        from ksadk.harness.spec import HarnessSpec, MemoryPolicy

        monkeypatch.setenv("MEM0_API_KEY", "gw-key")
        monkeypatch.setenv("MEM0_MEMORY_ID", "mem-1")
        monkeypatch.setenv("MEM0_BASE_URL", "https://mem0.example")

        enabled_spec = HarnessSpec(
            agent_revision_ref="agent-revision://demo@1",
            model={"profile_ref": "model-profile://demo@1"},
            prompt={"instructions": "hi"},
            memory_policy=MemoryPolicy(enabled=True, scopes=("agent", "user"), provider_ref="mem0"),
        )
        adapter = ManagedHarnessRuntimeAdapter(enabled_spec)
        assert adapter._engine._memory_runtime is not None

        disabled_spec = HarnessSpec(
            agent_revision_ref="agent-revision://demo@1",
            model={"profile_ref": "model-profile://demo@1"},
            prompt={"instructions": "hi"},
            memory_policy=MemoryPolicy(enabled=False),
        )
        disabled_adapter = ManagedHarnessRuntimeAdapter(disabled_spec)
        assert disabled_adapter._engine._memory_runtime is None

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
