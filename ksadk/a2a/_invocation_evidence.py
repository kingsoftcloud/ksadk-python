"""Wrap A2A operations with the same observation lifecycle across retries and resumes."""

from __future__ import annotations

from contextlib import aclosing

from ksadk.a2a.collaboration_evidence import managed_attempt, register_expected_output
from ksadk.a2a.invocation_types import A2ACancelResult, A2AContinuationRequest, A2AInvocationRequest
from ksadk.a2a.presentation import ScopeTriggerRef
from ksadk.events.canonical import ItemCompleted
from ksadk.events.content import TextContent


class _InvocationEvidenceMixin:
    @staticmethod
    def _finish_observed_attempt(state, observation):
        if observation and state.snapshot and state.snapshot.terminal:
            # A resumed snapshot can reference items published in a previous process.
            output_items = {ref.item_id for ref in state.snapshot.output_refs}
            for item_id in output_items - state.received_outputs.keys():
                register_expected_output(state.handle, item_id)
            status = observation.terminal_status or state.snapshot.status
            observation.delegation.finish(status)

    @staticmethod
    def _observe_output(state, event, observation):
        if not observation or not isinstance(event, ItemCompleted):
            return
        if event.item_kind not in {"message", "artifact"}:
            return
        parts = event.snapshot.parts
        if not parts:
            return
        if all(isinstance(part, TextContent) for part in parts):
            output = "".join(part.text for part in parts)
        else:
            output = [part.model_dump(mode="json") for part in parts]
        ref = observation.received(event.item_id, output)
        if ref:
            state.received_outputs[event.item_id] = ref

    def wait_evidence(self, request):
        return managed_attempt(self._state(request.handle).request)

    def received_output(self, scope_id, item_id):
        """Return a receipt for the exact canonical item selected by a framework."""
        state = self._states.get(scope_id)
        return state.received_outputs.get(item_id) if state else None

    async def invoke(
        self, request: A2AInvocationRequest, *, trigger_ref: ScopeTriggerRef | None = None
    ):
        async with self._operation(request.handle):
            async with aclosing(self._invoke(request, trigger_ref=trigger_ref)) as events:
                async for event in events:
                    yield event

    async def get(self, handle, *, deadline_unix_seconds=None):
        async with self._operation(handle):
            state = self._state(handle)
            with managed_attempt(state.request, finish_on_error=False) as observation:
                snapshot = await self._get_snapshot(
                    handle, deadline_unix_seconds=deadline_unix_seconds, observation=observation
                )
                self._finish_observed_attempt(state, observation)
                return snapshot

    async def continue_task(self, request: A2AContinuationRequest):
        async with self._operation(request.handle):
            state = self._state(request.handle)
            with managed_attempt(state.request) as observation:
                async with aclosing(self._continue_task(request, observation)) as events:
                    async for event in events:
                        self._observe_output(state, event, observation)
                        yield event
                self._finish_observed_attempt(state, observation)

    async def cancel(self, handle, *, deadline_unix_seconds=None):
        from ksadk.a2a.invocation_checkpoint import InvocationCheckpointBusy

        try:
            async with self._operation(handle):
                state = self._state(handle)
                with managed_attempt(state.request, finish_on_error=False) as observation:
                    result = await self._cancel(
                        handle, deadline_unix_seconds=deadline_unix_seconds, observation=observation
                    )
                    self._finish_observed_attempt(state, observation)
                    return result
        except InvocationCheckpointBusy:
            requested = float(self._clock())
            saved = await self._checkpoint_store.request_cancel(handle)
            state = self._restore_state(saved)
            return A2ACancelResult(
                handle=state.handle,
                outcome="already_terminal"
                if state.snapshot and state.snapshot.terminal
                else "cancel_requested_but_remote_unknown",
                requested_at_unix_seconds=requested,
                resolved_at_unix_seconds=float(self._clock()),
                snapshot=state.snapshot,
            )
