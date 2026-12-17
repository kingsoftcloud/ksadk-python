"""Publish native waits only from a drained, persisted root snapshot."""

from __future__ import annotations

import time
from datetime import datetime
from typing import Any

from ksadk.events.canonical import (
    ApprovalRequest,
    ContinuationCreated,
    StructuredInputRequest,
)
from ksadk.events.identity import stable_event_id, stable_item_id
from ksadk.interaction.langgraph_observer import collect_native_waits
from ksadk.interaction.native_events import NativeInteractionRequested, NativeSubmissionProgress


def submission_progress(context, scope_id, source, observer):
    if observer is None:
        return None
    outcomes = observer.outcomes()
    attempt = observer.attempt_key
    event = NativeSubmissionProgress(
        schema_version=2,
        event_id=stable_event_id(
            "langgraph", scope_id, attempt, "run.progress", "native-consumption", attempt, 0
        ),
        seq=context.allocate_placeholder_seq(),
        timestamp=time.time(),
        run_id=context.run_id,
        scope_id=scope_id,
        source=source,
        status="running",
        message="Native submission processed",
    )
    event._outcomes = outcomes
    return event


async def native_resume_root(runner, config, resume_context):
    """Validate the submitted tasks at the root that published the wait."""
    expected = config.get("configurable") or {}
    snapshot, error = await runner._read_graph_state(config, include_subgraphs=True)
    root = (getattr(snapshot, "config", {}) or {}).get("configurable") or {}
    if (
        error
        or not expected.get("checkpoint_id")
        or any(
            str(root.get(key) or "") != str(expected.get(key) or "")
            for key in ("thread_id", "checkpoint_id", "checkpoint_ns")
        )
    ):
        raise ValueError("Native interaction checkpoint changed; reconciliation is required")
    waits = collect_native_waits(snapshot)
    positions = await wait_positions(runner, snapshot, waits)
    pending = {(wait.task_id, wait.interrupt.native_id): wait for wait in waits}
    for public_id, target in resume_context["submitted"].items():
        wait = pending.get((target["task_id"], target["call_id"]))
        if wait is None:
            raise ValueError("Native interaction is no longer waiting at its recorded task")
        # A node can call interrupt() twice with the same task and native ID.
        # Legacy IDs are bound to their verified occurrence during restoration.
        position = positions.get(wait.task_id, 0)
        if target.get("legacy_wait_position") != position and (
            public_id != checkpoint_wait_id(root, wait, position)
        ):
            raise ValueError("Native interaction is no longer waiting at its recorded occurrence")
    return root["checkpoint_id"]


async def wait_positions(runner, snapshot, waits):
    """按任务读取已持久化的 resume 序列；相同工具和参数也可能是两次等待。"""

    positions = {}
    wanted = {wait.task_id for wait in waits}

    async def visit(state):
        tasks = getattr(state, "tasks", ())
        local = [task.id for task in tasks if task.id in wanted]
        if local:
            saved = await runner._agent.checkpointer.aget_tuple(state.config)
            if saved is None:
                raise ValueError("Native interaction checkpoint is unavailable")
            for task_id, channel, value in saved.pending_writes or ():
                if channel == "__resume__" and task_id in local and isinstance(value, list):
                    positions[task_id] = len(value)
        for task in tasks:
            if hasattr(task.state, "tasks"):
                await visit(task.state)

    if wanted:
        await visit(snapshot)
    return positions


def checkpoint_wait_id(root, wait, position=0):
    # 首次等待保留已有 ID，后续等待加入同一任务中 interrupt 的序号。
    suffix = (str(position),) if position else ()

    return stable_item_id(
        "langgraph",
        str(root["thread_id"]),
        "wait",
        str(root["checkpoint_id"]),
        wait.task_id,
        wait.interrupt.native_id,
        *suffix,
    )


async def resolve_form_resume(runner, config, envelope, session_id, targets=None):
    value = runner._unwrap_resume_value(envelope)
    if not isinstance(envelope, dict) or envelope.get("type") not in {
        "ksadk_resume",
        "ksadk.approval_response",
    }:
        return value
    public_id = (
        envelope.get("interrupt_id") or envelope.get("approval_request_id") or envelope.get("id")
    )
    if not public_id or envelope.get("value") is None:
        return value
    snapshot, error = await runner._read_graph_state(config, include_subgraphs=True)
    root = (getattr(snapshot, "config", {}) or {}).get("configurable") or {}
    if (
        not error
        and root.get("checkpoint_id")
        and root.get("thread_id") == config["configurable"]["thread_id"]
    ):
        waits = collect_native_waits(snapshot)
        positions = await wait_positions(runner, snapshot, waits)
        matches = [
            wait
            for wait in waits
            if public_id
            in (
                checkpoint_wait_id(root, wait, positions.get(wait.task_id, 0)),
                wait.interrupt.native_id,
            )
        ]
        if not matches and str(public_id).startswith("item_"):
            # 旧卡使用原始运行 ID 生成。只用当前会话、同一 checkpoint 的原始事件重建映射。
            from ksadk.events.canonical import InteractionRequested
            from ksadk.events.run_authority import current_run_event_authority

            authority = current_run_event_authority()
            if authority is not None:
                events = await authority.list(session_id)
                runs = {
                    e.run_id
                    for e in events
                    if isinstance(e, ContinuationCreated)
                    and e.ref.get("checkpoint_id") == root["checkpoint_id"]
                    and e.ref.get("thread_id") == root["thread_id"]
                }
                for e in events:
                    if (
                        isinstance(e, InteractionRequested)
                        and e.run_id in runs
                        and e.interaction_id == public_id
                    ):
                        matches.extend(
                            wait
                            for wait in waits
                            if not positions.get(wait.task_id)
                            and stable_item_id(
                                "langgraph",
                                e.run_id,
                                "wait",
                                wait.interrupt.native_id,
                                wait.task_id,
                                "0",
                            )
                            == public_id
                        )
        if len(matches) == 1:
            wait = matches[0]
            if targets is not None and wait.interrupt.kind == "approval":
                targets[public_id] = {"task_id": wait.task_id}
            return {wait.interrupt.native_id: envelope["value"]}
    raise ValueError("表单已失效或不属于当前会话，请重新发起交互")


async def persisted_interactions(
    runner, config, context, scope_id, source, resume_context, *,
    root_interrupt=None, rejected=False,
):
    # Drain first, then read the root LangGraph actually paused on. An older
    # branch can advance inside a child without replacing the thread's head.
    # A validator can reject an answer without emitting a new root interrupt.
    # In that case the submitted wait still belongs to its original root.
    latest = config
    if (root_interrupt and root_interrupt.checkpoint_id) or (
        not rejected and not resume_context.get("submitted")
    ):
        latest = runner._latest_checkpoint_config(config, root_interrupt)
    snapshot, error = await runner._read_graph_state(latest, include_subgraphs=True)
    if error:
        raise RuntimeError("Native interaction checkpoint could not be read") from error
    waits = collect_native_waits(snapshot)
    if not waits:
        return []
    root = dict((getattr(snapshot, "config", {}) or {}).get("configurable") or {})
    checkpoint_id = root.get("checkpoint_id")
    if not checkpoint_id:
        raise RuntimeError("Native interaction has no persisted root checkpoint")
    ref = {key: str(root.get(key) or "") for key in ("thread_id", "checkpoint_id", "checkpoint_ns")}
    continuation_id = stable_item_id(
        "langgraph", scope_id, "continuation", *(f"{k}:{v}" for k, v in ref.items())
    )
    capability = runner.describe_checkpoint_capability()
    created_at = getattr(snapshot, "created_at", None)
    checkpoint_time = datetime.fromisoformat(created_at).timestamp() if created_at else time.time()
    continuation = ContinuationCreated(
        schema_version=2,
        event_id=stable_event_id(
            "langgraph",
            scope_id,
            continuation_id,
            "continuation.created",
            "checkpoint",
            checkpoint_id,
            0,
        ),
        seq=context.allocate_placeholder_seq(),
        timestamp=checkpoint_time,
        run_id=context.run_id,
        scope_id=scope_id,
        source=source.model_copy(
            update={
                "metadata": {
                    **source.metadata,
                    "checkpoint": True,
                    # A wait is a single decision. A follow-up publishes its own
                    # continuation. Ordinary time-travel checkpoints are unchanged.
                    "replay_allowed": False,
                    "capability": {
                        "backend": capability.get("Backend", "unknown"),
                        "scope": capability.get("Scope", "unknown"),
                        "durable": bool(capability.get("Durable")),
                        "is_resumable": True,
                        "is_terminal": False,
                        "resume_status": "resumable",
                    },
                }
            }
        ),
        continuation_id=continuation_id,
        continuation_kind="graph_checkpoint",
        resumable=True,
        ref=ref,
    )
    prior = resume_context.get("pending", {})
    consumed = set(resume_context.get("consumed", ()))
    events: list[Any] = [continuation]
    positions = await wait_positions(runner, snapshot, waits)
    for wait in waits:
        native = wait.interrupt
        previous = next(
            (
                (key, value)
                for key, value in prior.items()
                if value.get("call_id") == native.native_id and value.get("task_id") == wait.task_id
            ),
            None,
        )
        generation = int(previous[1].get("generation", 0)) if previous else 0
        if previous and previous[0] in consumed:
            generation += 1
        public_id = (
            previous[0]
            if previous and previous[0] not in consumed
            else checkpoint_wait_id(root, wait, positions.get(wait.task_id, 0))
        )
        requested_at = (
            previous[1]["requested_at"] if previous and previous[0] == public_id else time.time()
        )
        request = (
            StructuredInputRequest(prompt=native.prompt, schema=native.schema)
            if native.kind == "structured_input"
            else ApprovalRequest(call_id=public_id, kind="tool", detail=native.value)
        )
        event = NativeInteractionRequested(
            schema_version=2,
            event_id=stable_event_id(
                "langgraph", scope_id, public_id, "interaction.requested", "request", public_id, 0
            ),
            seq=context.allocate_placeholder_seq(),
            timestamp=requested_at,
            run_id=context.run_id,
            scope_id=scope_id,
            source=source,
            interaction_id=public_id,
            interaction_kind=native.kind,
            request=request,
        )
        event._native_target = {
            **ref,
            "call_id": native.native_id,
            "task_id": wait.task_id,
            "task_namespace": wait.task_namespace,
            "generation": generation,
            "requested_at": requested_at,
        }
        if native.kind == "approval":
            from ksadk.interaction.langgraph_approval import approval_contract

            contract = approval_contract(native.value)
            if contract is not None:
                event._native_target["approval_contract"] = contract
        event._presentation = native.presentation
        if (isinstance(native.value, dict) and isinstance(native.value.get("surface_id"), str)
            and "presentation" not in native.value):
            event._native_target["a2ui_surface_id"] = native.value["surface_id"]
        events.append(event)
    return events


__all__ = ["native_resume_root", "persisted_interactions", "submission_progress"]
