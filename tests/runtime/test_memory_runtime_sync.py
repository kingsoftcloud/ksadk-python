"""Exercise the merged TUI/Responses cleanup against a real local memory gateway."""

import json
import os
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace

import pytest

from ksadk.conversations.runtime_streaming import _stream_responses_semantic_events
from ksadk.memory.service import LongTermMemoryService
from ksadk.runtime.conversation_execution import iter_runtime_conversation_semantic_events
from ksadk.sessions.in_memory import InMemorySessionService
from ksadk.tui.runtime_runner import CanonicalRuntimeRunner
from tests.tui.test_runtime_runner_integration import _ControlledRunner, _composition


@pytest.fixture
def memory_gateway(monkeypatch, tmp_path):
    calls, memories = [], {}

    class Gateway(BaseHTTPRequestHandler):
        def do_POST(self):
            payload = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            calls.append((self.path, payload, self.headers.get("Authorization")))
            user = payload["user_id"]
            if self.path == "/v3/memories/add/":
                memories.setdefault(user, []).append({
                    "memory": "\n".join(message["content"] for message in payload["messages"]),
                })
                result = {"results": []}
            elif self.path == "/v2/memories/search/":
                result = {"results": memories.get(user, [])}
            else:
                self.send_error(404)
                return
            body = json.dumps(result).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *_args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Gateway)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    for key in tuple(os.environ):
        if key.startswith(("KSADK_LTM_", "KSMEM_", "MEM0_")):
            monkeypatch.delenv(key)
    monkeypatch.setenv("KSADK_LTM_BACKEND", "mem0")
    monkeypatch.setenv("KSADK_LTM_AUTO_SAVE", "true")
    monkeypatch.setenv("KSADK_LTM_AMBIENT_POLICY", "disabled")
    monkeypatch.setenv("MEM0_BASE_URL", f"http://127.0.0.1:{server.server_port}")
    monkeypatch.setenv("MEM0_API_KEY", "fixture-token")
    monkeypatch.setenv("MEM0_MEMORY_ID", "fixture-memory")
    monkeypatch.setenv("KSADK_MEMORY_DB_PATH", str(tmp_path / "memory.sqlite"))
    monkeypatch.setattr(
        "ksadk.conversations.runtime_metadata.resolve_session_title_client",
        lambda: SimpleNamespace(is_available=False),
    )
    try:
        yield calls
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=3)


@pytest.mark.asyncio
@pytest.mark.parametrize("transport", ["tui", "responses"])
async def test_completed_runtime_turn_saves_once_and_keeps_users_isolated(
    memory_gateway, tmp_path, transport,
):
    native = _ControlledRunner(SimpleNamespace(), str(tmp_path), block=False)
    composition = _composition(tmp_path, native)
    service = InMemorySessionService()
    runner = CanonicalRuntimeRunner(
        composition, agent_id="demo", user_id="user-a",
        session_id="memory-session", session_service_provider=lambda: service,
    )
    try:
        if transport == "tui":
            chunks = [chunk async for chunk in runner.stream({"input": "remember sample"})]
            assert any(chunk["type"] == "final" for chunk in chunks)
        else:
            events = iter_runtime_conversation_semantic_events(
                executor=composition.executor, launch_context=composition.launch_context,
                agent_id="demo", user_id="user-a", session_id="memory-session",
                messages=[{"role": "user", "content": "remember sample"}], model=None,
                session_service_provider=lambda: service,
            )
            chunks = [chunk async for chunk in _stream_responses_semantic_events(
                events=events, model="fixture-model", session_id="memory-session",
                custom_metadata=None, include_agentengine_metadata=False,
                response_id="fixture-response",
            )]
            assert any("response.completed" in chunk for chunk in chunks)
        saves = [call for call in memory_gateway if call[0] == "/v3/memories/add/"]
        assert len(saves) == 1
        assert saves[0][1]["user_id"] == "user-a"
        assert saves[0][1]["memory_id"] == "fixture-memory"
        assert saves[0][2] == "Token fixture-token"
        assert [message["role"] for message in saves[0][1]["messages"]] == ["user", "assistant"]
        memory = LongTermMemoryService.from_env()
        entries = memory.search_entries(user_id="user-a", query="sample")
        assert entries and "canonical" in entries[0]
        assert memory.search_entries(user_id="user-b", query="sample") == []
        assert native.closed is True
        assert (await service.get_session("memory-session")).events
    finally:
        await runner.aclose()
