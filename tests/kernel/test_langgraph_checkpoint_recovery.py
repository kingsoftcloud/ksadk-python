"""Cold LangGraph attachment must distinguish a transient read from a missing checkpoint."""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from ksadk.kernel.bootstrap import AgentKernelRuntimeConfig, build_agent_kernel_runtime
from ksadk.kernel.contracts import RuntimeCapability
from ksadk.kernel.control import default_capability_matrix
from ksadk.kernel.state import RunState
from ksadk.kernel.store import ActivationLeaseRequest, RunRecord
from ksadk.runners.langgraph_runner import LangGraphRunner
from ksadk.runtime.adapter import RunHandle
from ksadk.runtime.executor import handle_digest
from ksadk.runtime.framework_adapters import LangGraphRuntimeAdapter
from ksadk.sessions.errors import CheckpointReadUnavailable
from ksadk.sessions.in_memory import InMemorySessionService

_ADDRESS = {"thread_id": "thread", "checkpoint_id": "checkpoint", "checkpoint_ns": ""}


def _adapter(read):
    runner = LangGraphRunner(SimpleNamespace(entry_point="agent.py", agent_variable="graph"), ".")
    runner._agent = SimpleNamespace(aget_state=read)
    runner.close = AsyncMock()
    runner.prepare_runtime_capabilities = AsyncMock()
    runner.describe_checkpoint_capability = lambda: {
        "Supported": True,
        "Durable": True,
        "SharedAcrossPods": True,
    }
    return LangGraphRuntimeAdapter(runner)


async def _waiting_runtime(provider):
    sessions = InMemorySessionService()
    await sessions.create_session(agent_id="agent", user_id="user", session_id="session")
    capability = RuntimeCapability(supported=True, mode="native")
    capabilities = default_capability_matrix().model_copy(
        update={"attach": capability, "durable_restore": capability}
    )
    runtime = build_agent_kernel_runtime(
        AgentKernelRuntimeConfig(
            agent_instance_id="agent",
            session_service=sessions,
            adapter_provider=provider,
            capabilities=lambda: capabilities,
        )
    )
    store = runtime.kernel_store
    lease = await store.acquire_activation(ActivationLeaseRequest("agent", "session", "first"))
    handle = RunHandle(
        run_id="run",
        session_id="session",
        runtime_type="langgraph",
        native_ref={**_ADDRESS, "native_waits": {"approval": "pending"}},
    )
    for state in (RunState.PENDING, RunState.RUNNING, RunState.WAITING):
        record = RunRecord(
            run_id="run",
            session_id="session",
            agent_instance_id="agent",
            state=state,
            activation_fence=lease.fencing_token,
            metadata={
                "handle": handle.model_dump(mode="json"),
                "handle_digest": handle_digest(handle),
            },
        )
        await store.save_run_transition(record, expected_fence=lease.fencing_token)
    await store.release_activation(lease.activation_id, expected_fence=lease.fencing_token)
    return runtime


async def test_transient_wait_read_preserves_approval_and_retries_cold_attachment():
    state = SimpleNamespace(config={"configurable": _ADDRESS}, created_at="now", metadata={})
    read = AsyncMock(side_effect=[TimeoutError(), state])
    adapters = []

    def provider():
        adapters.append(_adapter(read))
        return adapters[-1]

    runtime = await _waiting_runtime(provider)
    try:
        await runtime._run_session_once("session")
        assert (await runtime.kernel_store.load_run("run")).state == RunState.WAITING
        assert runtime.worker.execution_for("run") is None
        assert "session" in runtime._session_retry_after
        adapters[-1]._runner.close.assert_awaited_once()

        await runtime._run_session_once("session")
        assert read.await_count == 2
        assert runtime.worker.execution_for("run") is not None
        assert (await runtime.kernel_store.load_run("run")).state == RunState.WAITING
        assert "session" not in runtime._session_retry_after
        assert not runtime.quarantined_sessions()
    finally:
        await runtime.close()


@pytest.mark.parametrize("result", [None, PermissionError(), ValueError()])
async def test_invalid_or_missing_wait_checkpoint_keeps_existing_settlement(result):
    read = AsyncMock(side_effect=[result])
    runtime = await _waiting_runtime(lambda: _adapter(read))
    try:
        await runtime._run_session_once("session")
        assert read.await_count == 1
        assert (await runtime.kernel_store.load_run("run")).state == RunState.INTERRUPTED
        assert "session" not in runtime._session_retry_after
        assert not runtime.quarantined_sessions()
    finally:
        await runtime.close()


async def test_shared_adapter_survives_timeout_and_non_wait_lookup_still_returns_false():
    adapter = _adapter(AsyncMock(side_effect=TimeoutError()))
    adapter.adopt_app_lifetime()
    handle = RunHandle(
        run_id="run",
        session_id="session",
        runtime_type="langgraph",
        native_ref={**_ADDRESS, "native_waits": {"approval": "pending"}},
    )
    try:
        with pytest.raises(CheckpointReadUnavailable):
            await adapter.durable_restore(handle)
        adapter._runner.close.assert_not_awaited()
        plain = handle.model_copy(update={"native_ref": dict(_ADDRESS)})
        assert await adapter._runner.attach_runtime_handle(plain) is False
    finally:
        await adapter.close_app_resources()
