"""Read-only user-message projection of admitted Kernel Inbox commands."""

from __future__ import annotations

import json
from dataclasses import replace
from typing import Any

from ksadk.conversations.message_projection import project_session_messages
from ksadk.sessions.base import SessionEvent
from ksadk.sessions.history_budget import CURRENT_MESSAGE_PROJECTION


def _input_text(value: Any) -> str:
    if isinstance(value, str):
        return value
    if isinstance(value, list):
        return "".join(_input_text(part) for part in value)
    if isinstance(value, dict):
        for key in ("text", "content", "parts"):
            if key in value:
                return _input_text(value[key])
    return ""


def _accepted_input(event: dict[str, Any], session_id: str) -> dict[str, Any] | None:
    content = event.get("Content")
    envelope = content.get("session_event") if isinstance(content, dict) else None
    payload = envelope.get("payload") if isinstance(envelope, dict) else None
    if (event.get("SessionId") == session_id and isinstance(payload, dict)
            and envelope.get("family") == "control"
            and envelope.get("event_type") == "control.command_accepted"
            and payload.get("command_type") == "enqueue"):
        return payload
    return None


async def _load_history_runs(runtime, session_id, storage_tenant, run_ids, runs):
    missing_runs = sorted(run_ids - runs.keys())
    batch_runs = getattr(runtime.kernel_store, "load_runs_for_history", None)
    if callable(batch_runs) and missing_runs:
        runs.update(await batch_runs(
            missing_runs, tenant_id=storage_tenant,
            agent_instance_id=runtime.config.agent_instance_id, session_id=session_id,
        ))
    else:
        for run_id in missing_runs:
            runs[run_id] = await runtime.kernel_store.load_run(run_id)
    for run_id in missing_runs:
        runs.setdefault(run_id, None)


def _verified_run_commands(runtime, session_id, effective_tenant, run_ids, runs):
    batch_runs = getattr(runtime.kernel_store, "load_runs_for_history", None)
    run_by_command: dict[str, str] = {}
    for run_id in run_ids:
        run = runs.get(run_id)
        run_tenant = getattr(run, "tenant_id", None)
        store_tenant = getattr(runtime.kernel_store, "tenant_id", None)
        if run_tenant is not None and run_tenant != effective_tenant:
            continue
        if (not callable(batch_runs) and store_tenant is not None
                and store_tenant != effective_tenant):
            continue
        if (run is not None and run.session_id == session_id
                and run.agent_instance_id == runtime.config.agent_instance_id):
            run_by_command[str(run.metadata.get("command_id") or "")] = run_id

    return run_by_command


async def _history_command_ids(runtime, session_id, run_ids, cache):
    """Use the store's scoped command IDs without transferring run checkpoints."""
    lookup = getattr(runtime.kernel_store, "history_input_command_ids", None)
    if not callable(lookup):
        return None
    commands = cache.setdefault("command_ids", {})
    missing = sorted(run_ids - commands.keys())
    if missing:
        found = await lookup(
            missing, agent_instance_id=runtime.config.agent_instance_id, session_id=session_id,
        )
        commands.update((run_id, found.get(run_id)) for run_id in missing)
    return {run_id: commands[run_id] for run_id in run_ids if commands[run_id]}


async def _native_bindings(runtime, session_id, tenant_id, accepted, run_by_command,
                           existing_users, messages, cache):
    """Only a readable page with a verified native input can skip the full Inbox read."""
    lookup = getattr(runtime.kernel_store, "history_native_message_ids", None)
    if not CURRENT_MESSAGE_PROJECTION.get() or not existing_users or not callable(lookup):
        return {}
    candidates = {}
    for payload in accepted:
        mid = str(payload.get("message_id") or "")
        cmd = str(payload.get("command_id") or "")
        if mid and cmd and mid not in messages and run_by_command.get(cmd) in existing_users:
            candidates[mid] = cmd
    # Cache proof only within this request. Recheck native presence for each
    # window; a narrower window may need the original input for recovery.
    verified = cache.setdefault("native_bindings", {})
    scope = (tenant_id, runtime.config.agent_instance_id, session_id)
    pending = {mid: cmd for mid, cmd in candidates.items() if verified.get(mid) != (scope, cmd)}
    if pending:
        found = await lookup(
            pending, tenant_id=tenant_id, agent_instance_id=runtime.config.agent_instance_id,
            session_id=session_id,
        )
        for mid in found:
            verified[mid] = (scope, pending[mid])
    return {mid: cmd for mid, cmd in candidates.items() if verified.get(mid) == (scope, cmd)}


async def project_inbox_inputs(
    events: list[dict[str, Any]], *, runtime: Any, session_id: str,
    tenant_id: str | None = None,
    request_cache: dict[str, dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """Use the acceptance fact's identity/cursor; never write another event.

    The caller has already authorized the Session. Inbox lookups are additionally
    bound to the runtime's instance and tenant, and to the admitted command ID.
    Native user items remain the message source when the provider supplies them.
    """
    if runtime is None or not any(_accepted_input(event, session_id) for event in events):
        return events
    existing_users = {
        message.get("InvocationId")
        for message in project_session_messages(events, include_attachments=False)
        if message.get("Role") == "user" and message.get("InvocationId")
    }
    cache = request_cache if request_cache is not None else {}
    messages = cache.setdefault("messages", {})
    effective_tenant = tenant_id or runtime.config.tenant_id
    # Kernel table tenant_id is the configured storage partition, not the
    # principal carried by the admitted command. Read only this store's
    # partition; validate the command principal below before exposing input.
    storage_tenant = getattr(runtime.kernel_store, "tenant_id", effective_tenant)
    run_ids = {str(event.get("InvocationId") or "") for event in events} - {""}
    command_ids = await _history_command_ids(runtime, session_id, run_ids, cache)
    if command_ids is None:
        runs = cache.setdefault("runs", {})
        await _load_history_runs(runtime, session_id, storage_tenant, run_ids, runs)
        run_by_command = _verified_run_commands(
            runtime, session_id, effective_tenant, run_ids, runs,
        )
    else:
        run_by_command = {command: run_id for run_id, command in command_ids.items()}
    accepted = [payload for event in events
                if (payload := _accepted_input(event, session_id)) is not None]
    message_ids = {str(payload.get("message_id") or "") for payload in accepted} - {""}
    native = await _native_bindings(
        runtime, session_id, effective_tenant, accepted, run_by_command,
        existing_users, messages, cache,
    )
    missing_messages = sorted(message_ids - messages.keys() - native.keys())
    batch_messages = getattr(runtime.kernel_store, "load_messages_for_history", None)
    if callable(batch_messages) and missing_messages:
        messages.update(await batch_messages(
            missing_messages, tenant_id=storage_tenant,
            agent_instance_id=runtime.config.agent_instance_id, session_id=session_id,
        ))
    else:
        for message_id in missing_messages:
            messages[message_id] = await runtime.kernel_store.load_message(message_id)
    for message_id in missing_messages:
        messages.setdefault(message_id, None)
    projected = []
    for event in events:
        payload = _accepted_input(event, session_id)
        if payload is None:
            projected.append(event)
            continue
        mid = str(payload.get("message_id") or "")
        cmd = str(payload.get("command_id") or "")
        if cmd and native.get(mid) == cmd:
            projected.append({**event, "InvocationId": run_by_command[cmd]})
            continue
        message = messages.get(mid)
        command = message.command if message is not None else None
        if (command is None or command.command_type != "enqueue"
                or command.session_id != session_id
                or command.agent_instance_id != runtime.config.agent_instance_id
                or command.tenant_id != effective_tenant
                or str(command.command_id) != str(payload.get("command_id") or "")):
            projected.append(event)
            continue
        run_id = run_by_command.get(str(command.command_id))
        if run_id in existing_users:
            # This admission belongs to the same pagination group as its
            # native input. Leaving it unassigned puts it on the older page,
            # where the input is absent and acceptance becomes a second user
            # bubble. Bind by the verified command, never by matching text.
            projected.append({**event, "InvocationId": run_id})
            continue
        projected.append({
            **event, "EventType": "user_message", "Author": "user",
            "InvocationId": run_id,
            "Content": {"parts": [{"text": _input_text(command.payload.get("content"))}]},
        })
    return projected


async def project_completed_inputs(
    events: list[SessionEvent], *, session_id: str, tenant_id: str,
) -> list[SessionEvent]:
    """Recover earlier Kernel questions for model context without writing new events."""
    from ksadk.kernel.bootstrap import get_agent_kernel_runtime

    runtime = get_agent_kernel_runtime()
    if runtime is None or runtime.config.authority_mode != "hosted":
        return events
    completed = {e.invocation_id for e in events if e.event_type == "run.completed" and e.invocation_id}
    if not completed:
        return events

    # Reuse the same scoped Inbox lookup and native-input deduplication as replay.
    # Current and queued commands can already have an acceptance but no completed run.
    rows = await project_inbox_inputs(
        [{"EventId": e.id, "SessionId": e.session_id, "SeqId": e.seq_id,
          "InvocationId": e.invocation_id, "EventType": e.event_type, "Content": e.content}
         for e in events],
        runtime=runtime, session_id=session_id, tenant_id=tenant_id,
    )
    return [
        replace(event, event_type="user_message", author="user", content=row["Content"],
                invocation_id=row["InvocationId"], metadata={})
        if event.event_type == "control.command_accepted" and row["EventType"] == "user_message"
        and row["InvocationId"] in completed else event
        for event, row in zip(events, rows)
    ]


async def item_inbox_chunks(events, *, runtime, session_id, tenant_id, offset, limit):
    if runtime is None:
        return {}
    accepted = {
        event["SeqId"]: fact for event in events
        if (fact := _accepted_input(event, session_id)) and fact.get("message_id")
        and fact.get("command_id")
    }
    if not accepted:
        return {}
    reader = getattr(runtime.kernel_store, "history_input_chunks", None)
    if callable(reader):
        commands = {str(fact["message_id"]): str(fact["command_id"]) for fact in accepted.values()}
        chunks = await reader(
            commands,
            tenant_id=tenant_id or runtime.config.tenant_id,
            agent_instance_id=runtime.config.agent_instance_id,
            session_id=session_id, offset=offset, limit=limit,
        )
        return {seq: chunks[str(fact["message_id"])] for seq, fact in accepted.items()
                if str(fact["message_id"]) in chunks
                and commands[str(fact["message_id"])] == str(fact["command_id"])}
    # Embedded/third-party Kernel stores may only support record reads. Reuse
    # their established identity checks and serialize just the visible text.
    projected = await project_inbox_inputs(
        [event for event in events if event["SeqId"] in accepted], runtime=runtime,
        session_id=session_id, tenant_id=tenant_id,
    )
    chunks = {}
    for event in projected:
        if event.get("EventType") == "user_message":
            value = json.dumps(_input_text(event["Content"]), ensure_ascii=False)
            end = offset + limit
            chunks[event["SeqId"]] = (value[offset:end], end if end < len(value) else None)
    return chunks


async def item_input_annotations(
    events: list[dict[str, Any]], *, runtime: Any, session_id: str, tenant_id: str | None,
) -> dict[int, dict[str, Any]]:
    """Bind accepted inputs and native user items by verified command, across item pages."""
    if runtime is None or not events:
        return {}
    accepted = [event for event in events if _accepted_input(event, session_id)]
    chunks = await item_inbox_chunks(
        accepted, runtime=runtime, session_id=session_id, tenant_id=tenant_id, offset=0, limit=2048,
    )
    annotations = {}
    for original in accepted:
        seq = original["SeqId"]
        if seq in chunks:
            value, next_offset = chunks[seq]
            command_id = _accepted_input(original, session_id)["command_id"]
            input_data = ({"ContentRef": {"SeqId": seq}} if next_offset is not None
                          else {"Text": _input_text(json.loads(value))})
            annotations[seq] = {"InboxInput": {"CommandId": str(command_id), **input_data}}
    effective_tenant = tenant_id or runtime.config.tenant_id
    storage_tenant = getattr(runtime.kernel_store, "tenant_id", effective_tenant)
    run_ids = {str(event["InvocationId"]) for event in events if event.get("InvocationId")}
    lookup = getattr(runtime.kernel_store, "history_input_command_ids", None)
    if not run_ids:
        return annotations
    if callable(lookup):
        by_run = await lookup(
            sorted(run_ids), agent_instance_id=runtime.config.agent_instance_id,
            session_id=session_id,
        )
    else:
        runs = {}
        await _load_history_runs(runtime, session_id, storage_tenant, run_ids, runs)
        by_command = _verified_run_commands(runtime, session_id, effective_tenant, run_ids, runs)
        by_run = {run_id: command for command, run_id in by_command.items() if command}
    for event in events:
        command = by_run.get(event.get("InvocationId"))
        if command:
            annotations.setdefault(event["SeqId"], {})["InputCommandId"] = command
    return annotations


async def complete_history_input_boundary(
    events, *, service, runtime, session_id, budget, after_seq_id=None, request_cache=None
):
    """Complete the first Kernel command by identity, across unassigned control facts.

    Run IDs alone cannot define the input boundary: claim/completion facts have
    no run_id, and acceptance precedes run creation. Do not guess associations
    from neighboring events; use the persisted run's command_id instead.
    """
    if runtime is None or not events:
        return events
    run_id = next((str(e.invocation_id) for e in events if e.invocation_id), "")
    if not run_id:
        return events
    store = runtime.kernel_store
    cache = request_cache if request_cache is not None else {}
    commands = await _history_command_ids(runtime, session_id, {run_id}, cache)
    if commands is not None:
        command_id = commands.get(run_id)
    else:
        command_id = await _history_run_command(runtime, session_id, run_id, cache)
    if not command_id:
        return events

    def is_acceptance(event):
        accepted = _accepted_input(
            {"Content": event.content, "SessionId": event.session_id}, session_id
        )
        return accepted is not None and str(accepted.get("command_id") or "") == command_id

    if any(is_acceptance(e) for e in events):
        return events

    cursor = events[0].seq_id
    locate = getattr(store, "history_input_start_seq", None)
    if callable(locate):
        start = await locate(
            command_id, agent_instance_id=runtime.config.agent_instance_id,
            session_id=session_id, after_seq_id=after_seq_id or 0, before_seq_id=cursor,
        )
        if start is not None:
            # The fallback scans backwards in fixed batches to find this
            # same acceptance. Once known, read its exact bounded prefix.
            prefix = await service.get_events(
                session_id, limit=budget.remaining_events + 1, before_seq_id=cursor,
                after_seq_id=start - 1,
            )
            budget.account(prefix)
            if prefix and is_acceptance(prefix[0]):
                return [*prefix, *events]

    # Older rows and embedded stores can lack a canonical Inbox position.
    prefix = []
    while cursor and cursor > (after_seq_id or 0) + 1:
        page = await service.get_events(
            session_id, limit=64, before_seq_id=cursor, after_seq_id=after_seq_id
        )
        if not page:
            break
        budget.account(page)
        found = next((i for i, e in enumerate(page) if is_acceptance(e)), None)
        prefix[0:0] = page[found:] if found is not None else page
        if found is not None:
            break
        cursor = page[0].seq_id
    return [*prefix, *events]


async def _history_run_command(runtime, session_id, run_id, cache):
    store = runtime.kernel_store
    run_cache = cache.setdefault("runs", {})
    batch = getattr(store, "load_runs_for_history", None)
    if run_id in run_cache:
        run = run_cache[run_id]
    elif callable(batch):
        runs = await batch(
            [run_id],
            tenant_id=getattr(store, "tenant_id", runtime.config.tenant_id),
            agent_instance_id=runtime.config.agent_instance_id,
            session_id=session_id,
        )
        run = runs.get(run_id)
    else:
        run = await store.load_run(run_id)
    run_cache[run_id] = run
    if (
        run is None
        or run.session_id != session_id
        or run.agent_instance_id != runtime.config.agent_instance_id
    ):
        return None
    return str(run.metadata.get("command_id") or "")
