"""Native A2A proof must not obstruct the stream that persists that proof."""

import asyncio
from contextlib import suppress
from types import SimpleNamespace

import pytest

from ksadk.a2a.langgraph_tool_runtime import ManagedLangGraphTools
from ksadk.events.canonical import ItemCompleted, ItemSnapshotReplaced, ItemStarted, RunProgress, SourceRef
from ksadk.events.content import ContentSnapshot, ToolCallContent
from ksadk.events.run_authority import bind_run_event_authority
from tests.a2a.test_invocation_service_r85 import request
from tests.a2a.test_langgraph_invocation_context import setup_runtime


def tool_fact(*, item="native-item", namespace=(), name="call_a2a_agent"):
    return ItemCompleted(
        schema_version=2, event_id=item, seq=0, timestamp=1.0,
        run_id="public-run", scope_id="native-scope", item_id=item, item_kind="tool_call",
        source=SourceRef(framework="langgraph", metadata={"namespace": list(namespace)}),
        snapshot=ContentSnapshot(parts=(ToolCallContent(
            part_id="call", call_id="native-call", name=name, arguments={},
        ),)),
    )


def call_spec():
    return request().spec.model_copy(update={"local_name": "call_a2a_agent"})


def trigger_config():
    return {"metadata": {"langgraph_checkpoint_ns": "tools:task"}}


@pytest.mark.asyncio
async def test_read_does_not_hold_notification_lock_or_lose_a_concurrent_wakeup(monkeypatch):
    entered, release = asyncio.Event(), asyncio.Event()
    reads = 0

    async def read(*args, **kwargs):
        nonlocal reads
        reads += 1
        if reads == 1:
            entered.set()
            await release.wait()
            return []  # Snapshot taken before the native fact was committed.
        return [tool_fact()]

    monkeypatch.setattr("ksadk.a2a.langgraph_tool_runtime.native_tool_call_id", lambda: "native-call")
    runtime = ManagedLangGraphTools(
        bootstrap=None, authority=SimpleNamespace(session_id="s", list=read), plan=None,
    )
    task = asyncio.create_task(runtime.tool_trigger(call_spec(), trigger_config()))
    try:
        await asyncio.wait_for(entered.wait(), 1)
        # Publication must proceed even while the database read is in flight.
        await asyncio.wait_for(runtime.notify_event(), 0.2)
        release.set()
        trigger = await asyncio.wait_for(task, 1)
        assert (trigger.scope_id, trigger.item_id, trigger.call_id) == (
            "native-scope", "native-item", "native-call",
        )
        assert reads == 2
    finally:
        release.set()
        task.cancel()
        with suppress(asyncio.CancelledError):
            await task


@pytest.mark.asyncio
@pytest.mark.parametrize("replacement", [False, True])
@pytest.mark.parametrize("publication_delay", [0, 0.02])
async def test_reasoning_backlog_does_not_repeat_trigger_reads(monkeypatch, replacement, publication_delay):
    from ksadk.a2a.langgraph_runtime import managed_langgraph_events

    authority, _, _, _ = await setup_runtime()
    original_read = authority.list
    first_read = asyncio.Event()
    runtimes, tasks = [], []
    reads = 0
    original_init = ManagedLangGraphTools.__init__

    def capture(self, **kwargs):
        original_init(self, **kwargs)
        runtimes.append(self)

    async def slow_read(*args, **kwargs):
        nonlocal reads
        reads += 1
        facts = await original_read(*args, **kwargs)
        first_read.set()
        await asyncio.sleep(0.02)  # An ordinary small database/network round trip.
        return facts

    monkeypatch.setattr(ManagedLangGraphTools, "__init__", capture)
    monkeypatch.setattr(authority, "list", slow_read)
    monkeypatch.setattr("ksadk.a2a.langgraph_tool_runtime.native_tool_call_id", lambda: "native-call")
    monkeypatch.setenv("KSADK_A2A_NATIVE_TRIGGER_SECONDS", "0.5")
    bootstrap = SimpleNamespace(
        outbound_enabled=True, runtime_metadata=SimpleNamespace(agent_id="caller"),
        invocation_service_for_space=lambda *args, **kwargs: None,
    )
    runner = SimpleNamespace(_managed_a2a_bootstrap=bootstrap, _agent=object())
    monkeypatch.setattr(authority, "managed_invocation_policy", lambda: None)

    async def native():
        task = asyncio.create_task(runtimes[0].tool_trigger(call_spec(), trigger_config()))
        tasks.append(task)
        await first_read.wait()
        for n in range(64):
            yield RunProgress(
                schema_version=2, event_id=f"reasoning-backlog-{n}", seq=0, timestamp=1.0,
                run_id="public-run", scope_id="native-scope",
                source=SourceRef(framework="langgraph"), status="running",
            )
        fact = tool_fact()
        if replacement:
            fact = ItemSnapshotReplaced(**{k: v for k, v in dict(fact).items() if k != "event_type"})
        yield fact
        assert (await task).call_id == "native-call"

    try:
        with bind_run_event_authority(authority):
            async for event in managed_langgraph_events(runner, native()):
                # The graph may already be executing the tool while the
                # canonical consumer drains more than one timeout's backlog.
                await asyncio.sleep(publication_delay)
                await authority.persist_one("s", event)
        assert reads <= 3, "Unrelated reasoning/progress amplified database reads"
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


@pytest.mark.asyncio
async def test_recovered_authoritative_tool_snapshot_remains_valid_proof(monkeypatch):
    authority, _, _, _ = await setup_runtime()
    fact = tool_fact()
    fields = {k: v for k, v in dict(fact).items() if k not in {"event_type", "snapshot"}}
    started = ItemStarted(**fields, initial=ContentSnapshot(parts=()))
    replacement = ItemSnapshotReplaced(**(fields | {"event_id": "corrected", "snapshot": fact.snapshot}))
    monkeypatch.setattr("ksadk.a2a.langgraph_tool_runtime.native_tool_call_id", lambda: "native-call")
    monkeypatch.setenv("KSADK_A2A_NATIVE_TRIGGER_SECONDS", "1")
    with bind_run_event_authority(authority):
        await authority.persist_one("s", started)
        await authority.persist_one("s", replacement)
        runtime = ManagedLangGraphTools(bootstrap=None, authority=authority, plan=None)
        trigger = await runtime.tool_trigger(call_spec(), trigger_config())
        assert trigger.item_id == fact.item_id and trigger.call_id == "native-call"


@pytest.mark.asyncio
@pytest.mark.parametrize("facts", [
    [], [tool_fact(namespace=("other",))], [tool_fact(name="other_tool")],
    [tool_fact(item="first"), tool_fact(item="second")],
])
async def test_missing_foreign_and_ambiguous_proofs_still_fail_closed(monkeypatch, facts):
    async def read(*args, **kwargs):
        return facts

    monkeypatch.setenv("KSADK_A2A_NATIVE_TRIGGER_SECONDS", "0.02")
    monkeypatch.setattr("ksadk.a2a.langgraph_tool_runtime.native_tool_call_id", lambda: "native-call")
    runtime = ManagedLangGraphTools(
        bootstrap=None, authority=SimpleNamespace(session_id="s", list=read), plan=None,
    )
    with pytest.raises(ValueError, match="A2A_NATIVE_TRIGGER_(NOT_PERSISTED|AMBIGUOUS)"):
        await runtime.tool_trigger(call_spec(), trigger_config())


@pytest.mark.asyncio
async def test_trigger_cancellation_remains_cancellation(monkeypatch):
    entered = asyncio.Event()

    async def read(*args, **kwargs):
        entered.set()
        await asyncio.Event().wait()

    monkeypatch.setattr("ksadk.a2a.langgraph_tool_runtime.native_tool_call_id", lambda: "native-call")
    runtime = ManagedLangGraphTools(
        bootstrap=None, authority=SimpleNamespace(session_id="s", list=read), plan=None,
    )
    task = asyncio.create_task(runtime.tool_trigger(call_spec(), trigger_config()))
    await asyncio.wait_for(entered.wait(), 1)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task


@pytest.mark.asyncio
async def test_progress_without_native_proof_still_times_out_when_publication_stalls(monkeypatch):
    reads = 0

    async def read(*args, **kwargs):
        nonlocal reads
        reads += 1
        return []

    monkeypatch.setenv("KSADK_A2A_NATIVE_TRIGGER_SECONDS", "0.03")
    monkeypatch.setattr("ksadk.a2a.langgraph_tool_runtime.native_tool_call_id", lambda: "native-call")
    runtime = ManagedLangGraphTools(
        bootstrap=None, authority=SimpleNamespace(session_id="s", list=read), plan=None,
    )
    task = asyncio.create_task(runtime.tool_trigger(call_spec(), trigger_config()))
    try:
        for _ in range(8):
            await asyncio.sleep(0.01)
            await runtime.notify_event(proof_changed=False)
        assert not task.done(), "Active publication must not consume the stall budget"
        with pytest.raises(ValueError, match="A2A_NATIVE_TRIGGER_NOT_PERSISTED"):
            await asyncio.wait_for(task, 0.2)
        assert reads == 1, "Progress must not cause proof database polling"
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


@pytest.mark.asyncio
async def test_stalled_database_read_is_bounded_even_with_publication_progress(monkeypatch):
    entered = asyncio.Event()

    async def read(*args, **kwargs):
        entered.set()
        await asyncio.Event().wait()

    monkeypatch.setenv("KSADK_A2A_NATIVE_TRIGGER_SECONDS", "0.03")
    monkeypatch.setattr("ksadk.a2a.langgraph_tool_runtime.native_tool_call_id", lambda: "native-call")
    runtime = ManagedLangGraphTools(
        bootstrap=None, authority=SimpleNamespace(session_id="s", list=read), plan=None,
    )
    task = asyncio.create_task(runtime.tool_trigger(call_spec(), trigger_config()))
    try:
        await entered.wait()
        for _ in range(8):
            await runtime.notify_event(proof_changed=False)
            await asyncio.sleep(0.01)
        with pytest.raises(ValueError, match="A2A_NATIVE_TRIGGER_NOT_PERSISTED"):
            await asyncio.wait_for(task, 0.1)
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
