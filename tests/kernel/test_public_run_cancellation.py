"""Public cancellation references must resolve through an owned admitted enqueue."""

import hashlib

import pytest

from ksadk.kernel.contracts import AgentStatusQuery, ControlSource
from ksadk.kernel.errors import AgentKernelError
from ksadk.kernel.worker import AgentKernelWorker
from tests.kernel.control_harness import (
    AGENT, TENANT, PERMIT_REF, FakeAdapter, command, default_matrix, kernel_stack, native,
)


def admitted(wire, *, agui=False, hosted=False, session="s1", tenant=TENANT):
    key = "agui.enqueue:" + hashlib.sha256(wire.encode()).hexdigest() if agui or hosted else wire
    return command(idempotency_key=key, session_id=session, tenant_id=tenant).model_copy(
        update={"source": ControlSource(kind="agui" if agui else "responses", ref=wire)}
    )


@pytest.mark.parametrize(("agui", "hosted"), [(False, False), (True, True), (False, True)])
async def test_interrupt_resolves_wire_id_to_original_live_run(agui, hosted):
    adapter = FakeAdapter(matrix=default_matrix().model_copy(update={"cancel": native()}))
    adapter.stream_error = AgentKernelError("persistence_uncertain", "keep run open", retryable=True)
    stack = await kernel_stack(adapter=adapter)
    lease = await stack.lease()
    start = admitted("browser-wire-run", agui=agui, hosted=hosted)
    await stack.kernel.submit(start, permit=stack.permit("enqueue"))
    worker = AgentKernelWorker(stack.store, adapter_factory=lambda: adapter)
    first = await worker.run_once(AGENT, lease)
    assert first.outcome == "retryable_failure"
    active = await stack.store.find_active_run(AGENT, "s1")
    adapter.stream_error = None
    await stack.kernel.submit(
        command("interrupt", payload={"run_id": "browser-wire-run"}),
        permit=stack.permit("interrupt"),
    )
    stopped = await worker.run_once(AGENT, lease)
    assert stopped.outcome == "completed"
    assert stopped.run_id == active.run_id
    assert adapter.calls.count(("cancel", "s1")) == 1
    assert len(adapter.start_requests) == 1


@pytest.mark.parametrize(("agui", "hosted"), [(False, False), (True, True), (False, True)])
async def test_public_lookup_resolves_wire_reference_before_run_starts(agui, hosted):
    stack = await kernel_stack()
    start = admitted("before-start", agui=agui, hosted=hosted)
    await stack.kernel.submit(start, permit=stack.permit("enqueue"))
    query = AgentStatusQuery(tenant_id=TENANT, agent_instance_id=AGENT, session_id="s1", authorization_ref=PERMIT_REF)
    from ksadk.kernel.execution_grants import execution_grant_run_id
    assert await stack.kernel.public_run_id(query, "before-start", permit=stack.permit("get_status")) == execution_grant_run_id(start)


@pytest.mark.parametrize("mismatch", ["tenant", "instance", "session", "source"])
async def test_lookup_rejects_foreign_or_unrelated_agui_alias(mismatch, monkeypatch):
    stack = await kernel_stack()
    start = admitted("foreign-wire", agui=True)
    await stack.kernel.submit(start, permit=stack.permit("enqueue"))
    message = await stack.store.load_by_idempotency("s1", start.idempotency_key)
    # Inject the result of an untrusted/corrupt store lookup to test every bound field.
    updates = {"tenant": {"tenant_id": "other"}, "instance": {"agent_instance_id": "other"},
               "session": {"session_id": "other"}, "source": {"source": ControlSource(kind="studio", ref="other")}}
    message.command = start.model_copy(update=updates[mismatch])
    original_lookup = stack.store.load_by_idempotency
    async def altered_lookup(session, key):
        return message if key == start.idempotency_key else await original_lookup(session, key)
    monkeypatch.setattr(stack.store, "load_by_idempotency", altered_lookup)
    query = AgentStatusQuery(tenant_id=TENANT, agent_instance_id=AGENT, session_id="s1", authorization_ref=PERMIT_REF)
    assert await stack.kernel.public_run_id(query, "foreign-wire", permit=stack.permit("get_status")) is None


@pytest.mark.parametrize("agui", [False, True])
async def test_stale_wire_alias_cannot_cancel_a_newer_active_run(agui):
    adapter = FakeAdapter(matrix=default_matrix().model_copy(update={"cancel": native()}))
    stack = await kernel_stack(adapter=adapter)
    lease = await stack.lease()
    worker = AgentKernelWorker(stack.store, adapter_factory=lambda: adapter)
    await stack.kernel.submit(admitted("old-wire", agui=agui, hosted=True), permit=stack.permit("enqueue"))
    assert (await worker.run_once(AGENT, lease)).outcome == "completed"
    adapter.stream_error = AgentKernelError("persistence_uncertain", "keep run open", retryable=True)
    await stack.kernel.submit(admitted("new-wire", agui=agui, hosted=True), permit=stack.permit("enqueue"))
    await worker.run_once(AGENT, lease)
    new = await stack.store.find_active_run(AGENT, "s1")
    await stack.kernel.submit(command("interrupt", payload={"run_id": "old-wire"}), permit=stack.permit("interrupt"))
    result = await worker.run_once(AGENT, lease)
    assert result.outcome == "completed"
    assert (await stack.store.load_message(result.message_id)).status.value == "discarded"
    assert not any(kind == "cancel" for kind, _ in adapter.calls)
    assert (await stack.store.find_active_run(AGENT, "s1")).run_id == new.run_id


@pytest.mark.parametrize("agui", [False, True])
async def test_wire_alias_can_cancel_queued_run_without_stopping_active_run(agui):
    adapter = FakeAdapter(matrix=default_matrix().model_copy(update={"cancel": native()}))
    adapter.stream_error = AgentKernelError("persistence_uncertain", "keep run open", retryable=True)
    stack = await kernel_stack(adapter=adapter)
    lease = await stack.lease()
    worker = AgentKernelWorker(stack.store, adapter_factory=lambda: adapter)
    await stack.kernel.submit(admitted("active-wire", agui=agui, hosted=True), permit=stack.permit("enqueue"))
    await worker.run_once(AGENT, lease)
    active = await stack.store.find_active_run(AGENT, "s1")
    queued = admitted("queued-wire", agui=agui, hosted=True)
    receipt = await stack.kernel.submit(queued, permit=stack.permit("enqueue"))
    await stack.kernel.submit(command("interrupt", payload={"run_id": "queued-wire"}), permit=stack.permit("interrupt"))
    assert (await worker.run_once(AGENT, lease)).outcome == "completed"
    assert (await stack.store.load_message(str(receipt.message_id))).status.value == "discarded"
    assert (await stack.store.find_active_run(AGENT, "s1")).run_id == active.run_id
    assert not any(kind == "cancel" for kind, _ in adapter.calls)
