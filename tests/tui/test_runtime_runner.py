from types import SimpleNamespace

import pytest

from ksadk.runtime.adapter import CancelResult
from ksadk.tui import runtime_runner
from ksadk.tui.loop import RichLiveRenderer, TranscriptEntry, render_stream
from ksadk.tui.runtime_runner import CanonicalRuntimeRunner


class FakeExecutor:
    def __init__(self):
        self.handle = SimpleNamespace(run_id="run-1", session_id="session-1")
        self.cancelled = []
        self.closed = []
        self.close_all_calls = 0

    def find_handle(self, runtime_type, run_id, session_id):
        assert runtime_type == "langgraph"
        assert run_id == "run-1"
        assert session_id == "session-1"
        return self.handle

    async def cancel(self, handle):
        self.cancelled.append(handle)
        return CancelResult.INTERRUPTED_ACTIVE_TURN

    async def close(self, handle):
        self.closed.append(handle)

    async def close_all(self):
        self.close_all_calls += 1


def _runner(monkeypatch, events, executor=None):
    executor = executor or FakeExecutor()
    composition = SimpleNamespace(
        launch_context=SimpleNamespace(runtime_type="langgraph", config={}),
        executor=executor,
        managed_a2a_adapter=None,
    )
    calls = []

    async def semantic_events(**kwargs):
        calls.append(kwargs)
        for event in events:
            yield event

    monkeypatch.setattr(
        runtime_runner, "iter_runtime_conversation_semantic_events", semantic_events
    )
    runner = CanonicalRuntimeRunner(
        composition,
        agent_id="demo",
        session_id="session-1",
        session_service_provider=lambda: object(),
    )
    return runner, calls, executor


@pytest.mark.asyncio
async def test_semantic_events_are_normalized_without_runner_execution(monkeypatch):
    runner, calls, _ = _runner(
        monkeypatch,
        [
            {"type": "started", "run_id": "run-1", "session_id": "session-1"},
            {"type": "text", "delta": "partial"},
            {"type": "text", "delta": "final answer", "operation": "replace"},
            {"type": "tool_call", "name": "lookup", "args": {"q": "x"}, "run_id": "call-1"},
            {"type": "tool_result", "name": "lookup", "output": {"ok": True}, "run_id": "call-1"},
            {
                "type": "completed",
                "output_text": "final answer",
                "usage": {"input_tokens": 3, "output_tokens": 2},
            },
        ],
    )

    chunks = [chunk async for chunk in runner.stream({"input": "hello"})]

    assert calls[0]["messages"] == [{"role": "user", "content": "hello"}]
    assert calls[0]["_include_control_events"] is True
    assert chunks[1]["operation"] == "replace"
    assert chunks[2] == {
        "type": "tool_call",
        "tool_name": "lookup",
        "tool_args": {"q": "x"},
        "call_id": "call-1",
        "status": "running",
    }
    assert chunks[3]["tool_output"] == {"ok": True}
    assert chunks[-1]["type"] == "final"
    assert chunks[-1]["output"] == "final answer"


@pytest.mark.asyncio
async def test_render_stream_applies_canonical_replace_without_invoke(monkeypatch):
    runner, _, _ = _runner(
        monkeypatch,
        [
            {"type": "text", "delta": "old"},
            {"type": "text", "delta": "replacement", "replace": True},
            {"type": "completed", "output_text": "replacement", "usage": {}},
        ],
    )

    async def duplicate_invoke(_input):
        raise AssertionError("canonical stream must not fall back to a second invocation")

    monkeypatch.setattr(runner, "invoke", duplicate_invoke)
    response, _ = await render_stream(runner, {"input": "hello"})
    assert response == "replacement"


@pytest.mark.asyncio
async def test_live_interaction_requests_real_runtime_cancel(monkeypatch):
    runner, _, executor = _runner(
        monkeypatch,
        [
            {"type": "started", "run_id": "run-1", "session_id": "session-1"},
            {
                "type": "interaction",
                "run_id": "run-1",
                "session_id": "session-1",
                "interaction_id": "approval-1",
                "interaction_kind": "approval",
                "request": {"request_type": "approval"},
            },
            {"type": "cancelled", "usage": {}},
        ],
    )

    chunks = [chunk async for chunk in runner.stream({"input": "hello"})]

    assert executor.cancelled == [executor.handle]
    assert "cancel=interrupted_active_turn" in chunks[0]["message"]
    assert chunks[-1]["type"] == "final"


@pytest.mark.asyncio
async def test_interrupted_run_is_not_resumed_with_legacy_flag(monkeypatch):
    runner, _, executor = _runner(
        monkeypatch,
        [
            {
                "type": "interrupt",
                "run_id": "run-1",
                "session_id": "session-1",
                "interrupt_info": {"reason": "checkpoint"},
            }
        ],
    )

    chunks = [chunk async for chunk in runner.stream({"input": "hello"})]

    assert chunks[0]["type"] == "error"
    assert "未自动批准或续跑" in chunks[0]["message"]
    assert executor.closed == [executor.handle]

    resume_chunks = [chunk async for chunk in runner.stream({"input": "hello", "resume": True})]
    assert len(resume_chunks) == 1
    assert "未执行旧式 resume=True" in resume_chunks[0]["message"]


@pytest.mark.asyncio
@pytest.mark.parametrize("stream_updates", [True, False])
async def test_no_stream_only_changes_rendering(stream_updates):
    class Loop:
        def __init__(self):
            self.updates = []

        def _set_streaming(self, value):
            self.updates.append(value)

    loop = Loop()
    entry = TranscriptEntry(role="assistant", content="", status="streaming")
    renderer = RichLiveRenderer(loop, entry, stream_updates=stream_updates)
    await renderer.on_text("answer")

    assert bool(loop.updates) is stream_updates
    assert [item.content for item in renderer.final_entries("answer")] == ["answer"]


@pytest.mark.asyncio
async def test_invoke_collects_one_execution_without_duplicating_final_text(monkeypatch):
    runner, _, _ = _runner(
        monkeypatch,
        [
            {"type": "text", "delta": "answer"},
            {
                "type": "completed",
                "output_text": "answer",
                "usage": {"total_tokens": 5},
            },
        ],
    )

    result = await runner.invoke({"input": "hello"})
    assert result == {"output": "answer", "usage": {"total_tokens": 5}}
