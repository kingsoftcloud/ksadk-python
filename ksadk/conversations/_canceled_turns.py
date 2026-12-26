"""Read-only cancellation boundaries for new model inputs and summaries."""

from collections.abc import Mapping, Sequence
from dataclasses import replace

from ksadk.sessions.base import SessionEvent

CANCELED_TOOL_HISTORY = (
    "This request was canceled. The following tool records are historical only. "
    "Do not continue the canceled request or retry its calls."
)


def canceled_turns(events: Sequence[SessionEvent]) -> set[str]:
    """Only a root terminal cancels a turn. Interrupts and subruns do not."""
    canceled = set()
    for event in events:
        if not event.invocation_id or event.event_type not in (
            "run.canceled",
            "run.cancelled",
            "run_status",
        ):
            continue
        metadata = event.metadata or {}
        content = event.content or {}
        runtime = content.get("runtime_event")
        if metadata.get("runtime_parent_scope_id") or (
            isinstance(runtime, Mapping) and runtime.get("parent_scope_id")
        ):
            continue
        if event.event_type == "run_status" and (
            metadata.get("status") or content.get("status")
        ) not in ("canceled", "cancelled"):
            continue
        canceled.add(event.invocation_id)
    return canceled


def model_events(events: list[SessionEvent], canceled: set[str]) -> list[SessionEvent]:
    """Keep the audit trail intact. A tool receipt still matters after a stop."""
    if not canceled:
        return events

    # Keep only structured tool facts, with a neutral prompt replacing the
    # original text, files and agent_input. A partial assistant plan can itself
    # restate a canceled instruction, so it must not enter the next summary.
    def tool_record(event: SessionEvent) -> bool:
        if event.event_type in ("tool_call", "tool_result", "function_call", "function_response"):
            return True
        runtime = (event.content or {}).get("runtime_event")
        return isinstance(runtime, Mapping) and runtime.get("item_kind") in (
            "tool_call",
            "tool_result",
        )

    with_tools = {
        event.invocation_id
        for event in events
        if event.invocation_id in canceled and tool_record(event)
    }
    result = []
    for event in events:
        if event.invocation_id not in canceled or event.event_type == "context_checkpoint":
            result.append(event)
        elif event.invocation_id in with_tools:
            if event.event_type == "user_message":
                result.append(replace(event, content={"text": CANCELED_TOOL_HISTORY}, metadata={}))
            elif tool_record(event):
                result.append(event)
    return result
