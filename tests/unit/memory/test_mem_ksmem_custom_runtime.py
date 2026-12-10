"""Tests for mem0 / ksmem memory support in custom runtime and harness."""

from __future__ import annotations

import json
from unittest.mock import MagicMock, patch

import pytest


class TestLongTermMemoryServiceMem0:
    def test_resolve_ltm_backend_mem0_auto(self, monkeypatch):
        monkeypatch.delenv("KSADK_LTM_BACKEND", raising=False)
        monkeypatch.delenv("KSMEM_MEMORY_ID", raising=False)
        monkeypatch.setenv("MEM0_BASE_URL", "https://gw.example.com")
        monkeypatch.setenv("MEM0_API_KEY", "test-key")
        monkeypatch.setenv("MEM0_MEMORY_ID", "test-mem-id")

        from ksadk.memory.service import resolve_ltm_backend

        assert resolve_ltm_backend() == "mem0"

    def test_resolve_ltm_backend_ksmem_takes_precedence_over_mem0(self, monkeypatch):
        monkeypatch.delenv("KSADK_LTM_BACKEND", raising=False)
        monkeypatch.setenv("KSMEM_MEMORY_ID", "ksmem-id")
        monkeypatch.setenv("MEM0_API_KEY", "test-key")
        monkeypatch.setenv("MEM0_MEMORY_ID", "test-mem-id")

        from ksadk.memory.service import resolve_ltm_backend

        assert resolve_ltm_backend() == "sdk"

    def test_resolve_ltm_backend_explicit_overrides_auto(self, monkeypatch):
        monkeypatch.setenv("KSADK_LTM_BACKEND", "local")
        monkeypatch.setenv("MEM0_API_KEY", "test-key")
        monkeypatch.setenv("MEM0_MEMORY_ID", "test-mem-id")

        from ksadk.memory.service import resolve_ltm_backend

        assert resolve_ltm_backend() == "local"

    def test_is_configured_mem0(self, monkeypatch):
        monkeypatch.delenv("KSADK_LTM_BACKEND", raising=False)
        monkeypatch.delenv("KSMEM_MEMORY_ID", raising=False)
        monkeypatch.setenv("MEM0_BASE_URL", "https://gw.example.com")
        monkeypatch.setenv("MEM0_API_KEY", "test-key")
        monkeypatch.setenv("MEM0_MEMORY_ID", "test-mem-id")

        from ksadk.memory.service import LongTermMemoryService

        assert LongTermMemoryService.is_configured() is True

    def test_is_configured_mem0_missing_id(self, monkeypatch):
        monkeypatch.delenv("KSADK_LTM_BACKEND", raising=False)
        monkeypatch.delenv("KSMEM_MEMORY_ID", raising=False)
        monkeypatch.setenv("MEM0_API_KEY", "test-key")
        monkeypatch.delenv("MEM0_MEMORY_ID", raising=False)

        from ksadk.memory.service import LongTermMemoryService

        assert LongTermMemoryService.is_configured() is False

    def test_from_env_mem0_backend_config(self, monkeypatch):
        monkeypatch.delenv("KSADK_LTM_BACKEND", raising=False)
        monkeypatch.delenv("KSMEM_MEMORY_ID", raising=False)
        monkeypatch.setenv("MEM0_API_KEY", "gw-key")
        monkeypatch.setenv("MEM0_MEMORY_ID", "mem-id-1")
        monkeypatch.setenv("MEM0_USER_ID", "user-1")
        monkeypatch.setenv("MEM0_BASE_URL", "http://mem0.example.com")
        monkeypatch.delenv("KSADK_LTM_TOP_K", raising=False)
        monkeypatch.delenv("KSADK_LTM_INDEX", raising=False)
        monkeypatch.delenv("KSADK_LTM_APP_NAME", raising=False)

        from ksadk.memory.service import LongTermMemoryService

        svc = LongTermMemoryService.from_env()
        assert svc.backend == "mem0"
        assert svc.backend_config["api_key"] == "gw-key"
        assert svc.backend_config["memory_id"] == "mem-id-1"
        assert svc.backend_config["user_id"] == "user-1"
        assert svc.backend_config["base_url"] == "http://mem0.example.com"


class TestLTMBackendFactory:
    def test_mem0_backend_registered(self):
        from ksadk.memory.ltm_backend_factory import get_long_term_memory_backend_cls
        from ksadk.memory.adk.backends.mem0_ltm_backend import Mem0LTMBackend

        cls = get_long_term_memory_backend_cls("mem0")
        assert cls is Mem0LTMBackend

    def test_unknown_backend_error_mentions_mem0(self):
        from ksadk.memory.ltm_backend_factory import get_long_term_memory_backend_cls

        with pytest.raises(ValueError, match="mem0"):
            get_long_term_memory_backend_cls("nonexistent")


class TestMem0LTMBackend:
    def test_capabilities(self):
        from ksadk.memory.adk.backends.mem0_ltm_backend import Mem0LTMBackend
        from ksadk.memory.adk.backends.base_ltm_backend import CAP_ADD, CAP_SEARCH

        backend = Mem0LTMBackend(
            api_key="key", memory_id="id", user_id="uid", base_url="http://example.com"
        )
        caps = backend.capabilities()
        assert CAP_SEARCH in caps
        assert CAP_ADD in caps

    def test_save_memory_no_credentials(self):
        from ksadk.memory.adk.backends.mem0_ltm_backend import Mem0LTMBackend

        backend = Mem0LTMBackend()
        result = backend.save_memory("user1", ["test"])
        assert result is False
        assert "not configured" in backend.last_error

    def test_search_memory_no_credentials(self):
        from ksadk.memory.adk.backends.mem0_ltm_backend import Mem0LTMBackend

        backend = Mem0LTMBackend()
        result = backend.search_memory("user1", "query")
        assert result == []
        assert "not configured" in backend.last_error

    def test_save_memory_empty_events_returns_true(self):
        from ksadk.memory.adk.backends.mem0_ltm_backend import Mem0LTMBackend

        backend = Mem0LTMBackend(api_key="k", base_url="http://x")
        assert backend.save_memory("user1", []) is True

    def test_save_memory_http_success(self):
        from ksadk.memory.adk.backends.mem0_ltm_backend import Mem0LTMBackend

        backend = Mem0LTMBackend(
            api_key="gw-key", memory_id="mem-1", user_id="uid", base_url="http://mem0.example.com"
        )

        mock_resp = MagicMock()
        mock_resp.status = 200
        mock_resp.__enter__ = MagicMock(return_value=mock_resp)
        mock_resp.__exit__ = MagicMock(return_value=False)
        mock_resp.read.return_value = b'{"ok": true}'

        with patch("urllib.request.urlopen", return_value=mock_resp):
            event = json.dumps({"role": "user", "parts": [{"text": "hello"}]})
            result = backend.save_memory("user1", [event])

        assert result is True
        assert backend.last_error == ""

    def test_save_memory_http_error(self):
        from ksadk.memory.adk.backends.mem0_ltm_backend import Mem0LTMBackend
        import urllib.error

        backend = Mem0LTMBackend(
            api_key="gw-key", memory_id="mem-1", base_url="http://mem0.example.com"
        )

        with patch("urllib.request.urlopen", side_effect=urllib.error.URLError("timeout")):
            event = json.dumps({"role": "user", "parts": [{"text": "hello"}]})
            result = backend.save_memory("user1", [event])

        assert result is False
        assert "failed" in backend.last_error

    def test_search_memory_http_success(self):
        from ksadk.memory.adk.backends.mem0_ltm_backend import Mem0LTMBackend

        backend = Mem0LTMBackend(
            api_key="gw-key", memory_id="mem-1", user_id="uid", base_url="http://mem0.example.com"
        )

        mock_resp = MagicMock()
        mock_resp.__enter__ = MagicMock(return_value=mock_resp)
        mock_resp.__exit__ = MagicMock(return_value=False)
        mock_resp.read.return_value = json.dumps(
            {"memories": [{"memory": "likes coffee"}, {"memory": "prefers tea"}]}
        ).encode("utf-8")

        with patch("urllib.request.urlopen", return_value=mock_resp):
            results = backend.search_memory("user1", "drinks", top_k=5)

        assert len(results) == 2
        assert "coffee" in results[0]
        assert "tea" in results[1]

    def test_search_memory_list_response(self):
        from ksadk.memory.adk.backends.mem0_ltm_backend import Mem0LTMBackend

        backend = Mem0LTMBackend(
            api_key="gw-key", memory_id="mem-1", base_url="http://mem0.example.com"
        )

        mock_resp = MagicMock()
        mock_resp.__enter__ = MagicMock(return_value=mock_resp)
        mock_resp.__exit__ = MagicMock(return_value=False)
        mock_resp.read.return_value = json.dumps(["fact 1", "fact 2"]).encode("utf-8")

        with patch("urllib.request.urlopen", return_value=mock_resp):
            results = backend.search_memory("user1", "query")

        assert results == ["fact 1", "fact 2"]


class TestHarnessMemoryPolicy:
    def test_provider_ref_default(self):
        from ksadk.harness.spec import MemoryPolicy

        policy = MemoryPolicy()
        assert policy.provider_ref == "local-sqlite"

    def test_provider_ref_custom(self):
        from ksadk.harness.spec import MemoryPolicy

        policy = MemoryPolicy(enabled=True, provider_ref="sdk")
        assert policy.provider_ref == "sdk"

    def test_provider_ref_max_length(self):
        from ksadk.harness.spec import MemoryPolicy
        from pydantic import ValidationError

        with pytest.raises(ValidationError):
            MemoryPolicy(provider_ref="x" * 200)


class TestHarnessMemoryRuntimeFromPolicy:
    def test_from_policy_disabled_returns_none(self):
        from ksadk.harness.memory_runtime import HarnessMemoryRuntime
        from ksadk.harness.spec import MemoryPolicy

        spec = MagicMock()
        spec.memory_policy = MemoryPolicy(enabled=False)

        assert HarnessMemoryRuntime.from_policy(spec) is None

    def test_from_policy_no_policy_returns_none(self):
        from ksadk.harness.memory_runtime import HarnessMemoryRuntime

        spec = MagicMock()
        spec.memory_policy = None

        assert HarnessMemoryRuntime.from_policy(spec) is None

    def test_from_policy_local_sqlite(self):
        from ksadk.harness.memory_runtime import HarnessMemoryRuntime
        from ksadk.harness.spec import MemoryPolicy

        spec = MagicMock()
        spec.memory_policy = MemoryPolicy(enabled=True, provider_ref="local-sqlite")

        runtime = HarnessMemoryRuntime.from_policy(spec)
        assert runtime is not None
        assert hasattr(runtime, "coordinator")

    def test_from_policy_sdk(self):
        from ksadk.harness.memory_runtime import HarnessMemoryRuntime
        from ksadk.harness.spec import MemoryPolicy

        spec = MagicMock()
        spec.memory_policy = MemoryPolicy(enabled=True, provider_ref="sdk")

        runtime = HarnessMemoryRuntime.from_policy(spec)
        assert runtime is not None
        assert hasattr(runtime, "coordinator")


class TestLegacyMemoryAdapterCapabilities:
    def test_capabilities_delegates_to_backend(self):
        from ksadk.memory.provider_adapter import LegacyMemoryAdapter

        backend = MagicMock()
        backend.capabilities.return_value = {"search", "add", "update", "delete"}

        adapter = LegacyMemoryAdapter(backend)
        caps = adapter.capabilities()

        assert caps.semantic_search is True
        assert caps.versioned_update is False
        assert caps.hard_delete is False

    def test_capabilities_fallback_when_no_capabilities_method(self):
        from ksadk.memory.provider_adapter import LegacyMemoryAdapter

        backend = MagicMock()
        del backend.capabilities

        adapter = LegacyMemoryAdapter(backend)
        caps = adapter.capabilities()

        assert caps.semantic_search is False
        assert caps.versioned_update is False
        assert caps.hard_delete is False

    def test_adapt_as_memory_provider_passthrough(self):
        from ksadk.memory.provider_adapter import adapt_as_memory_provider

        class AlreadyCompatible:
            def upsert(self, record, *, expected_version=None):
                pass

            def search(self, request):
                pass

        obj = AlreadyCompatible()
        assert adapt_as_memory_provider(obj) is obj

    def test_adapt_as_memory_provider_wraps_legacy(self):
        from ksadk.memory.provider_adapter import adapt_as_memory_provider, LegacyMemoryAdapter

        class LegacyBackend:
            def search_memory(self, user_id, query, top_k=5):
                return []

            def save_memory(self, user_id, event_strings):
                return True

        obj = LegacyBackend()
        result = adapt_as_memory_provider(obj)
        assert isinstance(result, LegacyMemoryAdapter)


class TestLongTermMemoryBackendLiteral:
    def test_mem0_in_backend_literal(self):
        pytest.importorskip("google.adk")
        from ksadk.memory.adk.long_term_memory import LongTermMemory

        ltm = LongTermMemory(backend="mem0", app_name="test")
        assert ltm.backend == "mem0"


class TestReviewHardening:
    def test_legacy_adapter_prefers_user_scope_and_strips_prefix(self):
        from ksadk.memory.models import MemorySearchRequest
        from ksadk.memory.provider_adapter import LegacyMemoryAdapter

        seen = []

        class StubBackend:
            last_error = ""

            def search_memory(self, user_id, query, top_k=5):
                seen.append(user_id)
                return ["remembered"]

        adapter = LegacyMemoryAdapter(StubBackend())
        res = adapter.search(
            MemorySearchRequest(
                scopes=[("agent", "agent:a1"), ("user", "user:u42")],
                memory_types=("fact",),
                query="q",
                top_k=5,
            )
        )
        assert res.status == "ok"
        assert seen == ["u42"]

    def test_legacy_adapter_propagates_backend_last_error(self):
        from ksadk.memory.models import MemorySearchRequest
        from ksadk.memory.provider_adapter import LegacyMemoryAdapter

        class FailingBackend:
            last_error = "mem0 search failed: HTTP 502"

            def search_memory(self, user_id, query, top_k=5):
                return []

        adapter = LegacyMemoryAdapter(FailingBackend())
        res = adapter.search(
            MemorySearchRequest(
                scopes=[("user", "user:u42")],
                memory_types=("fact",),
                query="q",
                top_k=5,
            )
        )
        assert res.status == "failed"
        assert res.error_code == "provider_error"

    def test_mem0_backend_handles_timeout_and_invalid_scheme(self, monkeypatch):
        import urllib.request
        from ksadk.memory.adk.backends.mem0_ltm_backend import Mem0LTMBackend

        bad = Mem0LTMBackend(api_key="k", memory_id="m", base_url="file:///etc/passwd")
        assert bad.search_memory("u1", "q") == []
        assert "invalid base_url scheme" in bad.last_error or "HTTP 0" in bad.last_error

        good = Mem0LTMBackend(api_key="k", memory_id="m", base_url="https://gw.example.com")
        monkeypatch.setattr(urllib.request, "urlopen", lambda *a, **kw: (_ for _ in ()).throw(TimeoutError("timed out")))
        assert good.search_memory("u1", "q") == []
        assert good.last_error

    def test_ksmem_scene_id_env_fallback(self, monkeypatch):
        from ksadk.memory.service import LongTermMemoryService

        monkeypatch.delenv("KSADK_LTM_SCENE_ID", raising=False)
        monkeypatch.delenv("KSADK_KSMEM_SCENE_ID", raising=False)
        monkeypatch.setenv("KSMEM_SCENE_ID", "_sys_coding_assistant")
        monkeypatch.setenv("KSADK_LTM_BACKEND", "sdk")
        svc = LongTermMemoryService.from_env()
        assert svc.backend_config["scene_id"] == "_sys_coding_assistant"

    def test_harness_write_and_read_use_same_user_partition(self, monkeypatch):
        from ksadk.harness.memory_loop import _pick_scope
        from ksadk.harness.spec import HarnessSpec
        from ksadk.memory.models import MemoryRecord, MemorySearchRequest
        from ksadk.memory.provider_adapter import LegacyMemoryAdapter
        from ksadk.runtime.factory import _harness_memory_policy

        monkeypatch.setenv("MEM0_BASE_URL", "https://gw.example.com")
        monkeypatch.setenv("MEM0_API_KEY", "k")
        monkeypatch.setenv("MEM0_MEMORY_ID", "m")
        monkeypatch.delenv("KSADK_LTM_BACKEND", raising=False)
        monkeypatch.delenv("KSMEM_MEMORY_ID", raising=False)

        policy = _harness_memory_policy()
        assert policy is not None
        assert policy.provider_ref == "mem0"
        from types import SimpleNamespace
        spec = SimpleNamespace(memory_policy=policy)
        assert _pick_scope(spec) == ("user", "user")

        seen = []

        class StubBackend:
            last_error = ""

            def save_memory(self, user_id, event_strings):
                seen.append(("write", user_id))
                return True

            def search_memory(self, user_id, query, top_k=5):
                seen.append(("read", user_id))
                return ["ok"]

        adapter = LegacyMemoryAdapter(StubBackend())
        adapter.upsert(
            MemoryRecord(
                memory_id="m1",
                tenant_id="t",
                workspace_id="w",
                scope="user",
                scope_id="user:u42",
                memory_type="fact",
                content="prefers green tea",
                summary="prefers green tea",
                status="active",
                confidence=0.9,
                importance=0.6,
                valid_from="",
                valid_to="",
                expires_at="",
                source_session_id="",
                source_event_ids=[],
                source_seq_range=None,
                content_hash="h",
                version=1,
            ),
            expected_version=None,
        )
        adapter.search(
            MemorySearchRequest(
                scopes=[("user", "user:u42")],
                memory_types=("fact",),
                query="tea",
                top_k=5,
            )
        )
        assert seen == [("write", "u42"), ("read", "u42")]

    def test_mem0_headers_include_traffic_source_and_pre_route(self, monkeypatch):
        from ksadk.memory.adk.backends.mem0_ltm_backend import Mem0LTMBackend

        monkeypatch.setenv("KSADK_COMPONENT_ENV", "pre")
        monkeypatch.setenv("KSADK_TRAFFIC_SOURCE", "agentkit-test")
        backend = Mem0LTMBackend(api_key="k", memory_id="m", base_url="https://gw.example.com")
        headers = backend._get_headers()
        assert headers["Authorization"] == "Token k"
        assert headers["X-Traffic-Source"] == "agentkit-test"
        assert headers["X-KSC-CUSTOM-SOURCE"] == "pre"

    def test_mem0_missing_base_url_fails_fast_and_does_not_auto_select(self, monkeypatch):
        from ksadk.harness.memory_runtime import HarnessMemoryError, HarnessMemoryRuntime
        from ksadk.harness.spec import HarnessSpec, MemoryPolicy
        from ksadk.memory.service import resolve_ltm_backend

        monkeypatch.delenv("KSADK_LTM_BACKEND", raising=False)
        monkeypatch.delenv("KSMEM_MEMORY_ID", raising=False)
        monkeypatch.delenv("MEM0_BASE_URL", raising=False)
        monkeypatch.setenv("MEM0_API_KEY", "k")
        monkeypatch.setenv("MEM0_MEMORY_ID", "m")
        assert resolve_ltm_backend() == "local"

        from types import SimpleNamespace
        spec = SimpleNamespace(
            memory_policy=MemoryPolicy(enabled=True, scopes=("user",), provider_ref="mem0"),
        )
        with pytest.raises(HarnessMemoryError):
            HarnessMemoryRuntime.from_policy(spec)
