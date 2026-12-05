import asyncio
from types import SimpleNamespace

import pytest

from ksadk.cli.runtime_bootstrap import LocalRuntimeComposition
from ksadk.runners.base_runner import BaseRunner
from ksadk.runtime.executor import RuntimeExecutor
from ksadk.runtime.factory import build_default_runtime_registry
from ksadk.runtime.launch import RuntimeLaunchContext, RuntimeServices
from ksadk.sessions.in_memory import InMemorySessionService
from ksadk.tui.runtime_runner import CanonicalRuntimeRunner


class _ControlledRunner(BaseRunner):
    def __init__(self, detection_result, project_dir, *, block: bool):
        super().__init__(detection_result, project_dir)
        self.block = block
        self.cancelled = False
        self.closed = False
        self.started = asyncio.Event()

    def load_agent(self):
        self._agent = object()

    async def invoke(self, input_data):
        return {"output": "invoke must not be used by the canonical TUI"}

    async def stream(self, input_data):
        self.started.set()
        try:
            yield {"type": "text", "delta": "canonical"}
            if self.block:
                await asyncio.Event().wait()
            yield {"type": "final", "output": "canonical", "usage": {"total_tokens": 2}}
        except asyncio.CancelledError:
            self.cancelled = True
            raise

    async def close(self):
        self.closed = True


def _composition(tmp_path, native_runner):
    detection = SimpleNamespace(
        name="demo",
        type=SimpleNamespace(value="langgraph"),
        raw_config={},
    )
    context = RuntimeLaunchContext(
        runtime_type="langgraph",
        project_dir=tmp_path,
        detection=detection,
        config={},
        services=RuntimeServices(
            runner_factory=lambda *_args: native_runner,
        ),
    )
    return LocalRuntimeComposition(
        launch_context=context,
        executor=RuntimeExecutor(build_default_runtime_registry()),
    )


@pytest.mark.asyncio
async def test_real_runtime_executor_produces_tui_chunks(tmp_path):
    native = _ControlledRunner(SimpleNamespace(), str(tmp_path), block=False)
    service = InMemorySessionService()
    runner = CanonicalRuntimeRunner(
        _composition(tmp_path, native),
        agent_id="demo",
        session_service_provider=lambda: service,
    )

    chunks = [chunk async for chunk in runner.stream({"input": "hello"})]

    assert [chunk["type"] for chunk in chunks] == ["text", "final"]
    assert chunks[0]["delta"] == "canonical"
    assert chunks[-1]["output"] == "canonical"
    assert native.closed is True
    await runner.aclose()


@pytest.mark.asyncio
async def test_cancelling_tui_consumption_cancels_native_runner(tmp_path):
    native = _ControlledRunner(SimpleNamespace(), str(tmp_path), block=True)
    service = InMemorySessionService()
    runner = CanonicalRuntimeRunner(
        _composition(tmp_path, native),
        agent_id="demo",
        session_service_provider=lambda: service,
    )

    cancel_calls = []
    original_cancel = runner.executor.cancel

    async def record_cancel(handle):
        result = await original_cancel(handle)
        cancel_calls.append(result)
        return result

    runner.executor.cancel = record_cancel

    async def consume():
        return [chunk async for chunk in runner.stream({"input": "hello"})]

    task = asyncio.create_task(consume())
    await asyncio.wait_for(native.started.wait(), timeout=2)
    # Wait until the first chunk has crossed the canonical adapter and pipeline.
    await asyncio.sleep(0.05)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert native.cancelled is True, (cancel_calls, native.closed)
    assert native.closed is True, cancel_calls
    await runner.aclose()
