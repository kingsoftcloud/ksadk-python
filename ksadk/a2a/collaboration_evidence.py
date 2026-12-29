"""Caller-side correlation at A2A request and response boundaries."""

from __future__ import annotations

import asyncio
import hashlib
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass

import httpx
from a2a.client.errors import A2AClientTimeoutError, AgentCardResolutionError
from a2a.types import Task, TaskState, TaskStatusUpdateEvent
from google.protobuf.json_format import MessageToDict

from ksadk.a2a.control_plane import A2AControlPlaneError
from ksadk.a2a.invocation_policy import A2AApprovalRequired
from ksadk.events.identity import stable_item_id
from ksadk.observability.multi_agent_evidence import (
    CONTEXT_KEY,
    RECEIPT_KEY,
    ROSTER_KEY,
    current_evidence_run,
    verify_child_roster,
)

TERMINAL = {
    TaskState.TASK_STATE_COMPLETED: "completed",
    TaskState.TASK_STATE_FAILED: "failed",
    TaskState.TASK_STATE_CANCELED: "cancelled",
    TaskState.TASK_STATE_REJECTED: "rejected",
}


@dataclass
class ReceivedOutput:
    delegation_ref: dict
    output_id: str
    received_event: dict
    text_digest: bytes | None

    def matches_text(self, text):
        return isinstance(text, str) and self.text_digest == hashlib.sha256(text.encode()).digest()


def _output_id(ref, item_id):
    return stable_item_id("a2a", ref["caller_run_id"], ref["call_id"], ref["attempt_id"], item_id)


def register_expected_output(handle, item_id):
    """Record canonical output identity before the separate reply projection runs."""
    run = current_evidence_run()
    if run is None or run.run_id != handle.run_id:
        return
    ref = {
        "caller_run_id": handle.run_id,
        "call_id": handle.call_id,
        "attempt_id": handle.attempt_id,
    }
    run.expect_output(ref, _output_id(ref, item_id))


class OutboundEvidence:
    def __init__(self, delegation, agent_id):
        self.delegation = delegation
        self.agent_id = agent_id
        self.terminal_status = None

    def metadata(self, message_id):
        envelope = self.delegation.signed_context(message_id=message_id)
        return {CONTEXT_KEY: envelope} if envelope else None

    def observe_status(self, payload, message_id):
        if not isinstance(payload, (Task, TaskStatusUpdateEvent)):
            return
        state = payload.status.state
        if state == TaskState.TASK_STATE_UNSPECIFIED:
            return
        task_id = payload.id if isinstance(payload, Task) else payload.task_id
        try:
            status = TaskState.Name(state)
        except ValueError:
            status = str(state)
        self.delegation.status(status=status, remote_task_id=task_id or None)
        if state not in TERMINAL:
            return
        self.terminal_status = TERMINAL[state]
        # The protocol terminal alone cannot establish how many child runs started.
        for metadata in (payload.metadata, payload.status.message.metadata):
            if RECEIPT_KEY in metadata:
                self.delegation.link_child_receipt(
                    MessageToDict(metadata)[RECEIPT_KEY], message_id=message_id
                )
            if ROSTER_KEY not in metadata:
                continue
            envelope = MessageToDict(metadata)[ROSTER_KEY]
            roster = verify_child_roster(
                envelope,
                self.delegation.context,
                agent_id=self.agent_id,
                message_id=message_id,
            )
            if roster is not None:
                if "project_id" in envelope:
                    self.delegation.seal_children(roster, requires_peer_roots=True)
                else:
                    self.delegation.seal_children(roster)

    def received(self, key, output):
        ref = self.delegation.context["delegation_ref"]
        output_id = _output_id(ref, key)
        event = self.delegation.received(output_id=output_id, output=output)
        if event:
            digest = hashlib.sha256(output.encode()).digest() if isinstance(output, str) else None
            return ReceivedOutput(ref, output_id, event, digest)
        return None


@contextmanager
def outbound_attempt(
    *,
    call_id,
    attempt_id,
    agent_id,
    version_id,
    scope_id,
    input,
    run_id=None,
    finish_on_error=True,
    fresh_message_id=None,
):
    run = current_evidence_run()
    if run is None:
        yield None
        return
    if not agent_id or (run_id is not None and run.run_id != run_id):
        reason = "missing_target_identity" if not agent_id else "caller_run_mismatch"
        run.incomplete_delegation(reason=reason)
        yield None
        return
    claim = {"fresh_message_id": fresh_message_id} if fresh_message_id is not None else {}
    with run.delegation(
        call_id=call_id,
        attempt_id=attempt_id,
        agent_id=agent_id,
        version_id=version_id,
        scope_id=scope_id,
        input=input,
        **claim,
    ) as delegation:
        if delegation is None:
            yield None
            return
        observation = OutboundEvidence(delegation, agent_id)
        if not finish_on_error:
            # A polling failure does not terminate the original caller attempt.
            yield observation
            return
        try:
            yield observation
        except A2AApprovalRequired:
            # The same handle is re-authorized after the local approval pause.
            raise
        except (TimeoutError, httpx.TimeoutException, A2AClientTimeoutError):
            delegation.finish("timed_out")
            raise
        except PermissionError:
            delegation.finish("rejected")
            raise
        except AgentCardResolutionError as exc:
            if isinstance(exc.__cause__, httpx.TimeoutException):
                status = "timed_out"
            elif exc.status_code in {401, 403}:
                status = "rejected"
            else:
                status = "failed"
            delegation.finish(status, reason=type(exc).__name__)
            raise
        except A2AControlPlaneError as exc:
            status = "rejected" if exc.code in {401, 403} else "failed"
            delegation.finish(status, reason=exc.error_code or type(exc).__name__)
            raise
        except asyncio.CancelledError:
            delegation.finish("cancelled")
            raise
        except Exception as exc:
            delegation.finish("failed", reason=type(exc).__name__)
            raise


def managed_attempt(request, *, finish_on_error=True):
    if current_evidence_run() is None:
        return nullcontext()
    return outbound_attempt(
        call_id=request.handle.call_id,
        attempt_id=request.handle.attempt_id,
        agent_id=request.spec.target_agent_id,
        version_id=request.spec.expected_version_id,
        scope_id=request.scope_id,
        input=MessageToDict(request.message.to_wire())["parts"],
        run_id=request.handle.run_id,
        finish_on_error=finish_on_error,
    )


def waiting_attempt(service, request):
    """Use the same initial request identity during a local approval/input wait."""
    if current_evidence_run() is None:
        return nullcontext()
    restore = getattr(service, "wait_evidence", None)
    return restore(request) if restore is not None else nullcontext()
