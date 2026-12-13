"""Translate one ACP prompt into a scoped SDK command and its event subscription."""

from __future__ import annotations

import asyncio
import json
from uuid import uuid4

from acp import PromptResponse
from acp.schema import (
    AgentMessageChunk,
    PermissionOption,
    TextContentBlock,
    ToolCallProgress,
    ToolCallStart,
    ToolCallUpdate,
    UserMessageChunk,
)

from ksadk.acp.history import Transcript
from ksadk.acp.text import ReplyText
from ksadk.acp.tools import ToolExecutions
from ksadk.interaction.contracts import InteractionRecord
from ksadk.kernel import ingress


def _review(record: InteractionRecord) -> tuple[str, dict]:
    """Allow only a complete native HITL review with explicit one-time choices."""
    contract = (record.native_target or {}).get("approval_contract") or {}
    preview = record.presentation
    names = contract.get("actions", [])
    choices = contract.get("allowed_decisions", [])
    if (
        record.kind != "approval"
        or record.status != "pending"
        or contract.get("kind") != "langchain_hitl"
        or not names
        or len(choices) != len(names)
        or not all({"approve", "reject"}.issubset(allowed) for allowed in choices)
        or not preview
        or not preview.description
        or preview.a2ui
    ):
        raise ValueError("Unsupported interaction")
    data = json.loads(preview.description)
    if (
        not isinstance(data, dict)
        or set(data) - {"arguments", "risk", "previewTruncated"}
        or data.get("risk") not in (None, "low", "medium", "high", "critical")
        or data.get("previewTruncated", False) is not False
    ):
        raise ValueError("Unsupported approval disclosure")
    arguments = data.get("arguments")
    if not isinstance(arguments, dict):
        raise ValueError("Incomplete approval preview")
    if len(names) == 1:
        if preview.title != names[0]:
            raise ValueError("Approval title does not match the declared action")
    else:
        actions = arguments.get("actions")
        if (
            set(arguments) != {"actions"}
            or not isinstance(actions, list)
            or len(actions) != len(names)
            or any(
                not isinstance(action, dict)
                or set(action) != {"name", "args"}
                or action["name"] != name
                or not isinstance(action["args"], dict)
                for name, action in zip(names, actions, strict=True)
            )
        ):
            raise ValueError("Incomplete action list")
    title = "Approval: " + preview.title
    if data.get("risk"):
        title += f" ({data['risk']} risk)"
    return title, arguments


class Turn:
    # A long prompt and a human decision have no artificial deadline. Once
    # cancelled, a broken subscription must not leave the peer waiting forever.
    cancel_timeout = 10.0

    def __init__(self, session_id, launch, store, conn, *, history: Transcript | None = None):
        self.sid = session_id
        self.launch = launch
        self.store = store
        self.conn = conn
        self.history = history
        self.run_id = None
        self.stopping = False
        self.done = False
        self.interrupt_sent = False
        self.drain: asyncio.Timeout | None = None
        self.permission: asyncio.Task | None = None
        self.decisions: dict[str, str] = {}
        self.reviewed: set[str] = set()
        self.command_ids: set[str] = set()

    async def _publish(self, update) -> None:
        await self.conn.session_update(session_id=self.sid, update=update)
        if self.history:
            self.history.append(update)

    def _trust(self, *operations):
        return ingress.trusted_context(
            source_kind="channel",
            source_ref="acp",
            session_id=self.sid,
            operations=operations,
            launch_context=self.launch,
        )

    async def _control(self, command_type, **payload):
        trusted = self._trust(command_type)
        if command_type == "submit_interaction":
            payload["token_ref"] = trusted.permit.permit_id
        command = ingress.map_control_request(
            command_type=command_type,
            session_id=self.sid,
            run_id=self.run_id,
            idempotency_key=uuid4().hex,
            trusted=trusted,
            payload={"run_id": self.run_id, **payload},
        )
        receipt = await ingress.submit_command(command, permit=trusted.permit)
        if receipt.status not in {"accepted", "duplicate"}:
            raise RuntimeError("Control rejected")
        self.command_ids.add(str(receipt.command_id))

    async def cancel(self) -> None:
        if self.done:
            return
        if not self.stopping and self.drain is not None:
            self.drain.reschedule(asyncio.get_running_loop().time() + self.cancel_timeout)
        self.stopping = True
        if self.permission:
            self.permission.cancel()
        if self.run_id and not self.interrupt_sent:
            self.interrupt_sent = True
            await self._control("interrupt")

    async def _request_permission(self, record):
        title, arguments = _review(record)
        iid = record.interaction_id
        tool = dict(
            tool_call_id=iid, title=title, status="pending", kind="other", raw_input=arguments
        )
        self.decisions[iid] = "pending"
        await self._publish(ToolCallStart(**tool))
        if self.stopping:
            return
        self.permission = asyncio.create_task(
            self.conn.request_permission(
                session_id=self.sid,
                tool_call=ToolCallUpdate(**tool),
                options=[
                    PermissionOption(option_id="approve", name="Allow once", kind="allow_once"),
                    PermissionOption(option_id="reject", name="Reject once", kind="reject_once"),
                ],
            )
        )
        try:
            outcome = (await self.permission).outcome
        except asyncio.CancelledError:
            if not self.stopping or asyncio.current_task().cancelling():
                raise
            return
        finally:
            self.permission = None
        if self.stopping or outcome.outcome == "cancelled":
            await self.cancel()
            return
        if outcome.outcome != "selected" or outcome.option_id not in ("approve", "reject"):
            raise ValueError("Invalid permission choice")
        self.decisions[iid] = outcome.option_id
        await self._control(
            "submit_interaction",
            interaction_id=iid,
            expected_revision=record.revision,
            action=outcome.option_id,
            response=None,
        )

    async def _finish_permission(self, iid, outcome):
        if iid not in self.decisions:
            return
        decision = self.decisions.pop(iid)
        approved = outcome == "approved" and decision == "approve"
        await self._publish(
            ToolCallProgress(
                tool_call_id=iid,
                status="completed" if approved else "failed",
                raw_output={"decision": outcome},
            ),
        )

    async def _ready(self, trusted, interaction_ids):
        pending = await self.store.list_pending_interactions(trusted.tenant_id, self.sid)
        records = {
            row.interaction_id: row
            for row in pending
            if row.session_id == self.sid
            and row.run_id == self.run_id
            and row.agent_instance_id == trusted.agent_instance_id
        }
        if not interaction_ids:
            raise ValueError("No reviewable interaction")
        for iid in interaction_ids:
            if not self.stopping and iid not in self.reviewed:
                self.reviewed.add(iid)
                await self._request_permission(records[iid])

    async def run(self, content: str) -> PromptResponse:
        async with asyncio.timeout(None) as deadline:
            self.drain = deadline
            try:
                return await self._execute(content)
            finally:
                self.drain = None

    async def _execute(self, content: str) -> PromptResponse:
        trusted = self._trust("enqueue", "subscribe_events")
        key = uuid4().hex
        command = ingress.map_run_request(
            session_id=self.sid,
            idempotency_key=key,
            invocation_id=key,
            content=content,
            trusted=trusted,
        )
        receipt = await ingress.submit_command(command, permit=trusted.permit)
        if receipt.status != "accepted" or not receipt.accepted_seq:
            raise RuntimeError("Prompt rejected")
        if self.history:
            self.history.append(UserMessageChunk(content=TextContentBlock(text=content)))
        owner = str(receipt.command_id)
        self.command_ids.add(owner)
        reply = ReplyText()
        tools = ToolExecutions()
        failed = False
        async for _, event in ingress.subscribe_projected(
            self.sid, trusted=trusted, after_seq=receipt.accepted_seq
        ):
            if event.session_id != self.sid:
                continue
            kind, data = event.event_type, event.payload
            if kind == "control.command_rejected" and data.get("command_id") in self.command_ids:
                raise RuntimeError("Kernel rejected the submitted command")
            if not self.run_id and kind == "control.run_transition" and event.causation_id == owner:
                self.run_id = event.run_id
                if self.stopping:
                    await self.cancel()
            if not self.run_id or event.run_id != self.run_id:
                continue
            if kind.startswith("run.") and data.get("parent_scope_id"):
                continue
            self.done = kind in ("run.completed", "run.canceled", "run.failed")
            if not failed and not self.stopping and (text := reply.append(event)):
                await self._publish(
                    AgentMessageChunk(
                        message_id=reply.message_id, content=TextContentBlock(text=text)
                    ),
                )
            if self.done:
                for update in tools.finish():
                    await self._publish(update)
                for iid in list(self.decisions):
                    await self._finish_permission(iid, "cancelled")
                if failed or kind == "run.failed":
                    raise RuntimeError("The local run failed")
                return PromptResponse(
                    stop_reason="cancelled" if kind == "run.canceled" else "end_turn"
                )
            if kind in ("interaction.resolved", "interaction.cancelled", "interaction.expired"):
                # A cancellation can race a consumed decision. Preserve its
                # actual outcome even when the rest of the run is stopped.
                await self._finish_permission(
                    data.get("interaction_id"), data.get("outcome", "cancelled")
                )
            elif update := tools.update(event):
                await self._publish(update)
            elif self.stopping:
                continue
            elif kind == "control.interaction_wait_ready":
                try:
                    await self._ready(trusted, data.get("interaction_ids"))
                except Exception:
                    # An unknown form, missing client or invalid decision must
                    # release the native wait without granting any capability.
                    failed = True
                    await self.cancel()
        raise RuntimeError("The session closed before reaching a terminal state")
