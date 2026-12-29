"""Observe canonical RuntimeAdapter execution without exposing producer context to subscribers."""

from __future__ import annotations

import os
from collections.abc import AsyncIterator
from contextlib import aclosing

from ksadk.conversations.runtime_observability import _span_current_context
from ksadk.events.canonical import ItemCompleted, RunCanceled, RunCompleted, RunFailed, RuntimeEvent
from ksadk.events.content import TextContent, ToolCallContent
from ksadk.events.run_authority import current_run_event_authority
from ksadk.observability import multi_agent_evidence as evidence
from ksadk.observability.evidence_admission import child_context


def runtime_evidence(handle, run_id, runner, span):
    binding = handle.native_ref.get("_ksadk_delegation") or {}
    local_agent = handle.native_ref.get("agent_id") or getattr(
        getattr(runner, "detection_result", None),
        "name",
        None,
    )
    if binding:
        # A restored private handle may belong to an older deployment.
        local_agent = (
            os.getenv("KSADK_A2A_AGENT_REGISTRATION_ID")
            or os.getenv("KSADK_A2A_AGENT_ID")
            or local_agent
        )
        if local_agent != binding.get("agent_id"):
            binding = {}
        handle.native_ref.pop("_ksadk_linked_run_id", None)
    # Only the runner bound to this public run can attest to its managed tool path.
    bootstrap = getattr(runner, "_managed_a2a_bootstrap", None)
    authority = current_run_event_authority()
    managed_caller = (
        not binding
        and getattr(bootstrap, "outbound_enabled", False) is True
        and authority is not None
        and authority.session_id == handle.session_id
        and authority.run_id == run_id
    )

    def managed_a2a_active():
        return authority.managed_a2a_bootstrap is bootstrap

    return evidence.evidence_run(
        run_id=run_id,
        session_id=handle.session_id,
        agent_id=local_agent or "",
        version_id=binding.get("version_id") or os.getenv("KSADK_A2A_AGENT_VERSION") or None,
        span=span,
        parent=child_context(binding, run_id),
        activate=False,
        managed_a2a_active=managed_a2a_active if managed_caller else None,
    )


async def observe_runtime_stream(stream, *, handle, run, span) -> AsyncIterator[RuntimeEvent]:
    """Only the producer runs under this business span and collaboration context."""
    if run.receipt:
        handle.native_ref["execution_receipt"] = run.receipt
    parts = {}
    async with aclosing(stream):
        while True:
            try:
                with run.activate(), _span_current_context(span):
                    event = await anext(stream)
            except StopAsyncIteration:
                return
            if isinstance(event, ItemCompleted) and event.item_kind == "tool_call":
                for part in event.snapshot.parts:
                    if isinstance(part, ToolCallContent) and part.name == "call_a2a_agent":
                        run.observe_tool_call(part.call_id)
            elif isinstance(event, ItemCompleted) and event.item_kind == "message":
                parts[event.scope_id, event.item_id] = {
                    part.part_id: part.text
                    for part in event.snapshot.parts
                    if isinstance(part, TextContent)
                }
            elif (
                isinstance(event, (RunCompleted, RunFailed, RunCanceled))
                and event.parent_scope_id is None
            ):
                if isinstance(event, RunCompleted):
                    output = _final_output(event, parts)
                    if output is None:
                        run.finish(status="completed")
                    else:
                        run.finish(status="completed", output=output)
                else:
                    run.finish(status="cancelled" if isinstance(event, RunCanceled) else "failed")
                # The ordinary task adapter owns exactly one handle across resumptions.
                # Only acknowledge a run the actual runtime has linked to this delegation.
                if run.linked:
                    handle.native_ref["_ksadk_linked_run_id"] = event.run_id
            yield event


def _final_output(event, parts):
    """Resolve the declared output refs. An absent item is an evidence gap."""
    output = []
    for ref in event.output_refs:
        item = parts.get((ref.scope_id, ref.item_id))
        if not item or (ref.part_id is not None and ref.part_id not in item):
            return None
        output.extend(item.values() if ref.part_id is None else [item[ref.part_id]])
    return "".join(output) if output else None
