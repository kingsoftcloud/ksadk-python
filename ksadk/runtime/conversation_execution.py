"""Conversation preparation and persistence around the canonical RuntimeExecutor."""

from __future__ import annotations

from ksadk.skills.request_connection import transient_skill_connection

import asyncio
import time
from collections.abc import AsyncIterator, Callable, Mapping, Sequence
from dataclasses import asdict
from typing import Any

from ksadk.conversations.run_kinds import RUN_MODE_FOREGROUND
from ksadk.conversations.runtime_compaction import preview_auto_compaction
from ksadk.conversations.runtime_input import auto_save_ltm_turn
from ksadk.conversations.runtime_metadata import (
    _update_session_metadata_after_assistant_turn,
)
from ksadk.conversations.runtime_persistence import append_run_status_event
from ksadk.conversations.runtime_preparation import build_run_input

from ksadk.events.canonical import (
    ContextCompactionCompleted,
    ContextCompactionStarted,
    ContinuationCreated,
    ContinuationResumed,
    InteractionRequested,
    ItemCompleted,
    ItemSnapshotReplaced,
    ItemStarted,
    ItemUpdated,
    RunCanceled,
    RunCompleted,
    RunFailed,
    RunInterrupted,
    RunStarted,
    RuntimeEvent,
    SourceRef,
)
from ksadk.events.content import TextContent, ToolCallContent, ToolResultContent
from ksadk.events.pipeline import CanonicalEventPipeline
from ksadk.events.reducer import RunProjection, StreamReducer
from ksadk.events.store import RuntimeEventStore
from ksadk.runtime.adapter import (
    CONVERSATION_PREPROCESSING_METADATA_KEY,
    RESUME_START_REQUEST_NATIVE_KEY,
    ResumePayload,
    ResumeTarget,
    RunHandle,
    StartRequest,
)
from ksadk.runtime.executor import RuntimeExecutor, RuntimeStartPreparation
from ksadk.runtime.factory import apply_runtime_start_request_defaults
from ksadk.runtime.launch import RuntimeLaunchContext
from ksadk.runtime.skill_eval_result import skill_eval_response_fields
from ksadk.runtime.timing import normalize_timing
from ksadk.runtime_context import TRUSTED_IDENTITY_METADATA_KEY, PlatformIdentityContext
from ksadk.sessions import resolve_session_service
from ksadk.tracing.identity import business_user_id, is_storage_only_turn

_TERMINAL_EVENTS = frozenset(
    {
        "run.completed",
        "run.failed",
        "run.canceled",
    }
)

_RUN_STATUS_BY_EVENT = {
    "run.started": "in_progress",
    "run.interrupted": "interrupted",
    "run.completed": "completed",
    "run.failed": "failed",
    "run.canceled": "cancelled",
}


@transient_skill_connection
async def iter_runtime_conversation_events(
    *,
    executor: RuntimeExecutor,
    launch_context: RuntimeLaunchContext,
    agent_id: str,
    user_id: str,
    messages: Sequence[dict[str, Any]],
    session_id: str | None,
    model: str | None,
    model_metadata: Mapping[str, Any] | None = None,
    model_options: Mapping[str, Any] | None = None,
    state_delta: dict[str, Any] | None = None,
    instructions: str | None = None,
    request_metadata: Mapping[str, Any] | None = None,
    custom_metadata: Mapping[str, Any] | None = None,
    resume_input: Mapping[str, Any] | None = None,
    response_id: str | None = None,
    account_id: str | None = None,
    invocation_id: str | None = None,
    session_service_provider: Callable[[], Any] | None = None,
    run_mode: str = RUN_MODE_FOREGROUND,
    runtime_preparation: RuntimeStartPreparation | None = None,
    _execution_context: dict[str, str] | None = None,
    _user_id_is_storage_only: bool = False,
) -> AsyncIterator[RuntimeEvent]:
    """Prepare once, execute through RuntimeExecutor, and persist RuntimeEvents."""

    turn_started_monotonic = time.monotonic()
    provider = session_service_provider or resolve_session_service
    context_runner = None
    if launch_context.runtime_type == "langgraph" and resume_input is None:
        if runtime_preparation is None:
            runtime_preparation = await executor.prepare_start(launch_context)
        candidate = getattr(getattr(runtime_preparation.adapter, "runtime", None), "runner", None)
        uses_model_context = getattr(candidate, "uses_ksadk_model_context", None)
        if callable(uses_model_context) and uses_model_context():
            context_runner = candidate
    compaction_preview = await preview_auto_compaction(
        agent_id=agent_id,
        user_id=user_id,
        session_id=session_id,
        messages=messages,
        model=model,
        model_metadata=model_metadata,
        session_service_provider=provider,
        compaction_owner="ksadk" if context_runner is not None else "",
    )
    prepared = await build_run_input(
        agent_id=agent_id,
        user_id=user_id,
        session_id=session_id,
        messages=messages,
        model=model,
        model_metadata=model_metadata,
        model_options=model_options,
        state_delta=state_delta,
        instructions=instructions,
        request_metadata=request_metadata,
        custom_metadata=custom_metadata,
        resume_input=resume_input,
        invocation_id=invocation_id,
        session_service_provider=provider,
        run_mode=run_mode,
        runtime_type=launch_context.runtime_type,
        runner=context_runner,
    )
    if _execution_context is not None:
        _execution_context["session_id"] = prepared.session_id
    canonical_messages = prepared.responses_history or [dict(item) for item in messages]
    conversation_request = {
        "messages": canonical_messages,
        "model_metadata": prepared.model_metadata,
        "model_options": prepared.model_options,
        "state_delta": dict(state_delta or {}),
        "instructions": prepared.instructions,
        "request_metadata": prepared.request_metadata,
        "custom_metadata": dict(custom_metadata or {}),
        "account_id": account_id,
        "response_id": response_id,
        "prepared_turn": asdict(prepared),
    }
    native_session_metadata = await _session_native_metadata(
        runtime_type=launch_context.runtime_type,
        session_id=prepared.session_id,
        session_service_provider=provider,
    )
    # build_run_input consumed the verified identity. Forward only its telemetry
    # projection, keeping private auth fields out of the persisted turn and runner.
    identity = PlatformIdentityContext.from_payload(
        (request_metadata or {}).get(TRUSTED_IDENTITY_METADATA_KEY)
    )
    storage_only = _user_id_is_storage_only or is_storage_only_turn(
        session_id, invocation_id, user_id
    )
    trace_user_id = "" if storage_only else None
    if not identity.is_empty:
        trace_user_id = business_user_id(identity)
    request = apply_runtime_start_request_defaults(
        launch_context,
        StartRequest(
            input=prepared.user_input,
            user_id=user_id,
            trace_user_id=trace_user_id,
            session_id=prepared.session_id,
            agent_id=agent_id,
            model=model,
            metadata={
                "invocation_id": prepared.invocation_id,
                CONVERSATION_PREPROCESSING_METADATA_KEY: conversation_request,
                **native_session_metadata,
            },
        ),
    )
    checkpoint_resume = _checkpoint_resume_input(prepared.resume_input)
    if checkpoint_resume is None:
        handle = await executor.start(
            launch_context,
            request,
            preparation=runtime_preparation,
        )
    else:
        handle = await _resume_runtime_handle(
            executor=executor,
            launch_context=launch_context,
            session_id=prepared.session_id,
            resume_input=checkpoint_resume,
            request=request,
        )
        request = request.model_copy(
            update={
                "metadata": {
                    **request.metadata,
                    "invocation_id": handle.run_id,
                }
            }
        )
    store = RuntimeEventStore(provider())
    pipeline = CanonicalEventPipeline(store, session_id=prepared.session_id)
    terminal = False
    interrupted = False
    completed_assistant_text = ""
    try:
        for context_event in _compaction_runtime_events(
            prepared=prepared,
            preview=compaction_preview,
        ):
            for persisted in await pipeline.ingest(context_event):
                yield persisted
        async for event in executor.stream(handle):
            _validate_event_scope(
                event,
                request,
                alternate_run_id=(
                    prepared.invocation_id if checkpoint_resume is not None else None
                ),
            )
            for persisted in await pipeline.ingest(event):
                terminal = persisted.event_type in _TERMINAL_EVENTS
                await _project_runtime_run_status(
                    persisted,
                    session_id=prepared.session_id,
                    author=agent_id,
                    invocation_id=(
                        prepared.invocation_id if checkpoint_resume is not None else None
                    ),
                    run_mode=prepared.run_mode,
                    run_trigger=prepared.run_trigger,
                    session_service_provider=provider,
                    terminal_usage=(
                        snapshot.model_dump()
                        if terminal and (snapshot := pipeline.reducer.usage_snapshot()) is not None
                        else None
                    ),
                )
                interrupted = persisted.event_type == "run.interrupted"
                if terminal and _execution_context is not None:
                    # HTTP may attach mid-run. Its live reducer only saw this
                    # stream; the ingestion reducer also read the saved prefix.
                    if (terminal_usage := pipeline.reducer.usage_snapshot()) is not None:
                        _execution_context["terminal_usage"] = terminal_usage
                if isinstance(persisted, RunCompleted):
                    completed_assistant_text = _selected_output_text(
                        pipeline.reducer.snapshot(), persisted
                    )
                yield persisted
        if not terminal and not interrupted:
            raise RuntimeError("runtime stream ended without a terminal or interrupted event")
    except asyncio.CancelledError:
        cancel_result = await executor.cancel(handle)
        cancel_run_id = (
            prepared.invocation_id if checkpoint_resume is not None else handle.run_id
        )
        cancelled_event = RunCanceled(
            schema_version=2,
            event_id=f"cancel:{cancel_run_id}:{cancel_result.value}",
            seq=0,
            timestamp=time.time(),
            run_id=cancel_run_id,
            scope_id=cancel_run_id,
            source=SourceRef(
                framework="ksadk", metadata={"cancel_result": cancel_result.value}
            ),
            status="canceled",
            reason=cancel_result.value,
        )
        persisted_cancelled = (await pipeline.ingest(cancelled_event))[-1]
        snapshot = pipeline.reducer.usage_snapshot()
        await _project_runtime_run_status(
            persisted_cancelled,
            session_id=prepared.session_id,
            author=agent_id,
            invocation_id=(
                prepared.invocation_id if checkpoint_resume is not None else None
            ),
            run_mode=prepared.run_mode,
            run_trigger=prepared.run_trigger,
            session_service_provider=provider,
            terminal_usage=snapshot.model_dump() if snapshot is not None else None,
        )
        await executor.close(handle)
        raise
    except BaseException:
        if not interrupted:
            await executor.close(handle)
        raise
    else:
        try:
            if terminal and completed_assistant_text:
                await _update_session_metadata_after_assistant_turn(
                    service=provider(),
                    session_id=prepared.session_id,
                    assistant_text=completed_assistant_text,
                    model=model,
                )
                await auto_save_ltm_turn(
                    agent_id=agent_id,
                    user_id=user_id,
                    prepared=prepared,
                    output_text=completed_assistant_text,
                    runner_type=launch_context.runtime_type,
                    model=model,
                )
            if terminal:
                usage = pipeline.reducer.usage_snapshot()
                _record_canonical_baseline_turn(
                    prepared=prepared,
                    model=model,
                    usage=usage.model_dump() if usage is not None else None,
                    turn_started_monotonic=turn_started_monotonic,
                )
        finally:
            if terminal:
                await executor.close(handle)


async def _session_native_metadata(
    *,
    runtime_type: str,
    session_id: str,
    session_service_provider: Callable[[], Any],
) -> dict[str, str]:
    """Resolve a provider-native continuation from the canonical Session log.

    The HTTP conversation path creates a fresh adapter transport for every
    terminal turn. Codex therefore needs the prior native thread id on the
    next ``StartRequest``; otherwise one AgentEngine Session becomes unrelated
    one-turn Codex threads.
    """

    if str(runtime_type or "").strip().lower() != "codex":
        return {}
    events = await RuntimeEventStore(session_service_provider()).list(
        session_id,
        limit=512,
    )
    for event in reversed(events):
        if not isinstance(event, (ContinuationCreated, ContinuationResumed)):
            continue
        if event.continuation_kind != "thread_resume":
            continue
        ref = getattr(event, "ref", None)
        thread_id = (
            str(ref.get("thread_id") or "").strip()
            if isinstance(ref, Mapping)
            else ""
        )
        if not thread_id:
            thread_id = str(event.source.metadata.get("thread_id") or "").strip()
        if thread_id:
            return {"thread_id": thread_id}
    return {}


def _compaction_runtime_events(
    *,
    prepared: Any,
    preview: Any,
) -> list[RuntimeEvent]:
    if not prepared.compaction_triggered:
        return []
    trigger = str(prepared.compaction_trigger or "auto")
    source = SourceRef(
        framework="ksadk",
        metadata={
            "total_chars": preview.total_chars,
            "total_estimated_tokens": preview.total_estimated_tokens,
            "group_count": preview.group_count,
            "threshold_percentage": preview.auto_compact_threshold_percentage,
        },
    )
    common = {
        "schema_version": 2,
        "seq": 0,
        "timestamp": time.time(),
        "run_id": prepared.invocation_id,
        "scope_id": prepared.invocation_id,
        "source": source,
        "trigger": trigger,
    }
    return [
        ContextCompactionStarted(
            event_id=f"compaction-start:{prepared.invocation_id}",
            **common,
        ),
        ContextCompactionCompleted(
            event_id=f"compaction-completed:{prepared.invocation_id}",
            compacted_until_seq=int(prepared.compacted_until_seq_id or 0),
            **common,
        ),
    ]


def _record_canonical_baseline_turn(
    *,
    prepared: Any,
    model: str | None,
    usage: Mapping[str, int] | None,
    turn_started_monotonic: float,
) -> None:
    """Keep v2 execution on the same env-gated measurement path as legacy runs."""

    from ksadk.context_engine.baseline import record_baseline_turn

    record_baseline_turn(
        getattr(prepared, "shadow_context_plan", None),
        session_id=prepared.session_id,
        invocation_id=prepared.invocation_id,
        model=str(model or ""),
        usage=usage,
        compaction_triggered=bool(getattr(prepared, "compaction_triggered", False)),
        compaction_trigger=str(getattr(prepared, "compaction_trigger", "") or ""),
        turn_latency_ms=int((time.monotonic() - turn_started_monotonic) * 1000),
    )


async def _project_runtime_run_status(
    event: RuntimeEvent,
    *,
    session_id: str,
    author: str,
    invocation_id: str | None = None,
    run_mode: str,
    run_trigger: str,
    session_service_provider: Callable[[], Any],
    terminal_usage: dict[str, Any] | None = None,
) -> None:
    """Project canonical lifecycle events into the session's active-run state."""

    status = _RUN_STATUS_BY_EVENT.get(event.event_type)
    if status is None:
        return
    detail = event.error.message if isinstance(event, RunFailed) else None
    await append_run_status_event(
        session_id=session_id,
        author=author,
        status=status,
        invocation_id=str(invocation_id or event.run_id),
        detail=str(detail) if detail else None,
        metadata={
            "runtime_event_id": event.event_id,
            "runtime_event_type": event.event_type,
            **({"token_usage": terminal_usage} if event.event_type in _TERMINAL_EVENTS else {}),
        },
        session_service_provider=session_service_provider,
        run_mode=run_mode,
        run_trigger=run_trigger,
    )


def _checkpoint_resume_input(value: Any) -> dict[str, Any] | None:
    if not isinstance(value, Mapping):
        return None
    if str(value.get("type") or "").strip() != "agentengine.resume_checkpoint":
        return None
    return dict(value)


async def _resume_runtime_handle(
    *,
    executor: RuntimeExecutor,
    launch_context: RuntimeLaunchContext,
    session_id: str,
    resume_input: Mapping[str, Any],
    request: StartRequest,
) -> RunHandle:
    run_id = str(resume_input.get("run_id") or "").strip()
    checkpoint_id = str(resume_input.get("checkpoint_id") or "").strip()
    if not run_id or not checkpoint_id:
        raise ValueError("checkpoint resume requires run_id and checkpoint_id")

    native_ref = _persisted_resume_native_ref(resume_input)
    target = _resume_target(resume_input, native_ref)
    handle = executor.find_handle(launch_context.runtime_type, run_id, session_id)
    if handle is None:
        native_ref.update({"agent_id": request.agent_id, "user_id": request.user_id})
        handle = RunHandle(
            run_id=run_id,
            session_id=session_id,
            runtime_type=launch_context.runtime_type,
            native_ref=native_ref,
        )
        handle.native_ref[RESUME_START_REQUEST_NATIVE_KEY] = request.model_dump(mode="python")
        handle = await executor.attach(launch_context, handle)
    else:
        handle.native_ref[RESUME_START_REQUEST_NATIVE_KEY] = request.model_dump(mode="python")

    instruction = str(resume_input.get("resume_instruction") or "").strip()
    payload = (
        ResumePayload(kind="free_text", data=instruction)
        if resume_input.get("resume_instruction_enabled") and instruction
        else None
    )
    return await executor.resume(handle, target, payload)


def _resume_target(resume_input: Mapping[str, Any], runtime_ref: Mapping[str, Any]) -> ResumeTarget:
    framework = str(resume_input.get("framework") or "").strip().lower()
    run_id = str(resume_input.get("run_id") or "").strip()
    if framework == "langgraph":
        # The public ID remains in session history. The adapter validates and
        # restores the native ID from the authorized checkpoint projection.
        target = ResumeTarget(kind="checkpoint_id", id=runtime_ref["checkpoint_id"])
        target._langgraph_checkpoint_ref = {
            key: runtime_ref[key]
            for key in ("thread_id", "checkpoint_ns", "checkpoint_id")
            if key in runtime_ref
        }
        return target
    if framework == "codex":
        thread_id = str(runtime_ref.get("thread_id") or runtime_ref.get("resume_thread_id") or "")
        return ResumeTarget(kind="thread_id", id=thread_id or run_id)
    invocation_id = str(runtime_ref.get("invocation_id") or run_id)
    return ResumeTarget(kind="invocation_id", id=invocation_id)


def _persisted_resume_native_ref(resume_input: Mapping[str, Any]) -> dict[str, Any]:
    framework = str(resume_input.get("framework") or "").strip().lower()
    checkpoint_id = str(resume_input.get("checkpoint_id") or "").strip()
    framework_ref = resume_input.get("framework_ref")
    normalized_ref = dict(framework_ref) if isinstance(framework_ref, Mapping) else {}
    native_ref = _runtime_ref_from_projection(framework, normalized_ref)
    native_ref["framework_ref"] = normalized_ref
    if framework == "langgraph":
        checkpoint_id = str(native_ref.get("checkpoint_id") or checkpoint_id).strip()
        native_ref["checkpoint_id"] = checkpoint_id
    elif checkpoint_id:
        native_ref.setdefault("checkpoint_id", checkpoint_id)
    if checkpoint_id:
        native_ref.setdefault("known_checkpoint_ids", [checkpoint_id])
    return native_ref


def _runtime_ref_from_projection(framework: str, framework_ref: Any) -> dict[str, Any]:
    """Flatten native refs wrapped by checkpoint REST/session projections."""

    if not framework or not isinstance(framework_ref, Mapping):
        return {}
    raw = framework_ref.get(framework)
    if not isinstance(raw, Mapping):
        return {}
    resolved = dict(raw)
    current = raw
    for _ in range(4):
        nested_ref: Mapping[str, Any] | None = None
        for key in ("framework_ref", "resume_target"):
            container = current.get(key)
            candidate = container.get(framework) if isinstance(container, Mapping) else None
            if isinstance(candidate, Mapping):
                nested_ref = candidate
                break
        if nested_ref is None:
            break
        resolved.update(nested_ref)
        current = nested_ref
    return resolved


def _validate_event_scope(
    event: RuntimeEvent,
    request: StartRequest,
    *,
    alternate_run_id: str | None = None,
) -> None:
    expected_run_id = str(request.metadata["invocation_id"])
    expected_run_ids = {expected_run_id}
    if alternate_run_id:
        expected_run_ids.add(str(alternate_run_id))
    if event.schema_version != 2 or event.run_id not in expected_run_ids:
        raise ValueError(
            "runtime event scope does not match request: "
            f"expected run_id in {sorted(expected_run_ids)!r}, got {event.run_id!r}"
        )


@transient_skill_connection
async def iter_runtime_conversation_semantic_events(
    **kwargs: Any,
) -> AsyncIterator[dict[str, Any]]:
    """Own the canonical source and its semantic projector for one turn."""

    include_control_events = bool(kwargs.pop("_include_control_events", False))
    execution_context: dict[str, str] = {}
    source_events = iter_runtime_conversation_events(
        **kwargs, _execution_context=execution_context
    )
    projector = _project_runtime_conversation_semantic_events(
        source_events,
        execution_context=execution_context,
        include_control_events=include_control_events,
        **kwargs,
    )
    try:
        async for event in projector:
            yield event
    finally:
        try:
            await projector.aclose()
        finally:
            await source_events.aclose()


async def _project_runtime_conversation_semantic_events(
    source_events: AsyncIterator[RuntimeEvent],
    *,
    execution_context: dict[str, str],
    include_control_events: bool = False,
    **kwargs: Any,
) -> AsyncIterator[dict[str, Any]]:
    """Project canonical RuntimeEvents into the transport-neutral serializer input."""

    reducer = StreamReducer()
    emitted_text = ""
    reasoning_parts: dict[tuple[str, str, str], str] = {}
    approval: dict[str, Any] | None = None
    # (scope_id, call_id) → tool_name：不同子运行可复用原生 call_id。
    # （ToolResultContent 不带 name，前端靠 name 关联 call/result）。
    _tool_name_by_call_id: dict[tuple[str, str], str] = {}
    # 按 scope 和 call_id 跨 ItemStarted/ItemCompleted 去重，保留其他子运行的调用。
    # 各 adapter 产生 ToolCallContent 的位置不一致：Codex 在 ItemStarted.initial 和
    # ItemCompleted.snapshot 都带（需去重）；LangGraph/ADK 的 ItemStarted.initial=None，
    # ToolCallContent 只出现在 ItemCompleted.snapshot（需在 Completed 补发，不能跳过）。
    _emitted_tool_call_ids: set[tuple[str, str]] = set()
    async for event in source_events:
        patch = reducer.apply(event)
        if not patch.applied:
            continue
        projection = reducer.snapshot()
        if isinstance(event, (ItemStarted, ItemUpdated, ItemSnapshotReplaced, ItemCompleted)):
            # Flat compatibility transports expose one output text buffer,
            # while native snapshots replace only one identified item/part.
            # Fold through the canonical reducer before emitting suffixes/edits;
            # repeated snapshots must not replay text or erase an earlier item.
            current = "".join(
                part.text
                for item in projection.items
                if item.item_kind != "reasoning" and item.phase != "commentary"
                for part in item.parts
                if isinstance(part, TextContent)
            )
            if current != emitted_text:
                append = current.startswith(emitted_text)
                yield {
                    "type": "text",
                    "delta": current[len(emitted_text):] if append else current,
                    "operation": "append" if append else "replace",
                    **({"replace": True} if not append else {}),
                }
                emitted_text = current
        if isinstance(event, RunStarted):
            started = {
                "type": "started",
                "session_id": execution_context.get("session_id", ""),
                "metadata": dict(event.source.metadata),
            }
            if include_control_events:
                started["run_id"] = event.run_id
            yield started
        elif isinstance(event, (ContextCompactionStarted, ContextCompactionCompleted)):
            semantic = {"type": "compaction", "trigger": event.trigger}
            # Distinguish start vs done for SSE projection (response.compaction.start/done)
            if isinstance(event, ContextCompactionStarted):
                semantic["phase"] = "start"
            else:
                semantic["phase"] = "done"
                semantic["compacted_until_seq_id"] = event.compacted_until_seq
            yield semantic
        elif isinstance(event, ItemUpdated) and isinstance(event.update, TextContent):
            item = next(
                item for item in projection.items
                if item.scope_id == event.scope_id and item.item_id == event.item_id
            )
            if item.item_kind == "reasoning" or item.phase == "commentary":
                key = (event.scope_id, event.item_id, event.update.part_id)
                previous = reasoning_parts.get(key, "")
                current = previous + event.update.text if event.op == "append" else event.update.text
                if current != previous:
                    reasoning_parts[key] = current
                    append = current.startswith(previous)
                    yield {
                        "type": "thinking", "delta": current[len(previous):] if append else current,
                        "scope_id": event.scope_id, "item_id": event.item_id,
                        "part_id": event.update.part_id, "operation": "append" if append else "replace",
                        **({"replace": True} if not append else {}),
                    }
        elif (isinstance(event, ItemStarted) and event.item_kind == "tool_call"
              and event.initial is None and event.source.native_item_id
              and event.source.metadata.get("tool_name")):
            yield {
                "type": "tool_call_started", "name": event.source.metadata["tool_name"],
                "run_id": event.source.native_item_id, "item_id": event.item_id,
                "scope_id": event.scope_id,
            }
        elif isinstance(event, ItemStarted) and event.initial is not None:
            for part in event.initial.parts:
                if isinstance(part, ToolCallContent):
                    # 记录 call_id → name，供后续 tool_result 反查 name
                    # （ToolResultContent 不带 name，否则前端渲染成 "tool"）。
                    if part.call_id and part.name:
                        _tool_name_by_call_id[(event.scope_id, part.call_id)] = part.name
                    if (event.scope_id, part.call_id) in _emitted_tool_call_ids:
                        continue
                    if part.call_id:
                        _emitted_tool_call_ids.add((event.scope_id, part.call_id))
                    yield _tool_call_semantic(part)
        elif isinstance(event, ItemCompleted):
            for part in event.snapshot.parts:
                if isinstance(part, ToolCallContent):
                    # Codex 的 ItemStarted.initial 已发过 tool_call → 去重跳过；
                    # LangGraph/ADK 的 ItemStarted.initial=None 没发过 → 在这里补发，
                    # 否则 tool_call 事件会丢失、tool_result 也反查不到 name。
                    if part.call_id and part.name:
                        _tool_name_by_call_id[(event.scope_id, part.call_id)] = part.name
                    if (event.scope_id, part.call_id) in _emitted_tool_call_ids:
                        continue
                    if part.call_id:
                        _emitted_tool_call_ids.add((event.scope_id, part.call_id))
                    yield {**_tool_call_semantic(part), "item_id": event.item_id, "scope_id": event.scope_id}
                elif isinstance(part, ToolResultContent):
                    # ToolResultContent 不带 name，用 call_id 反查 tool_call 的 name。
                    tool_name = _tool_name_by_call_id.get((event.scope_id, part.call_id), "")
                    yield {
                        "type": "tool_result",
                        "name": tool_name,
                        "output": part.result,
                        "run_id": part.call_id,
                    }
        elif isinstance(event, InteractionRequested):
            if include_control_events:
                yield {
                    "type": "interaction",
                    "run_id": event.run_id,
                    "session_id": execution_context.get("session_id", ""),
                    "interaction_id": event.interaction_id,
                    "interaction_kind": event.interaction_kind,
                    "request": event.request.model_dump(mode="json", by_alias=True),
                }
            if event.interaction_kind == "approval" and event.request.request_type == "approval":
                detail = event.request.detail
                approval = dict(detail) if isinstance(detail, Mapping) else {}
                # Live controls must use the same public identity as durable
                # resume; the detail may still contain a provider-native ID.
                approval["approval_request_id"] = event.interaction_id
                approval["id"] = event.interaction_id
                approval.setdefault("call_id", event.request.call_id)
                approval.setdefault("kind", event.request.kind)
        elif isinstance(event, RunInterrupted):
            interrupted = {
                "type": "interrupt",
                "interrupt_info": approval
                or {
                    "reason": event.reason,
                    "interaction_id": event.interaction_id,
                    "continuation_id": event.continuation_id,
                },
                "session_id": execution_context.get("session_id", ""),
            }
            if include_control_events:
                interrupted.update(
                    run_id=event.run_id,
                    interaction_id=event.interaction_id,
                    continuation_id=event.continuation_id,
                )
            yield interrupted
        elif isinstance(event, RunFailed):
            usage = execution_context.get("terminal_usage") or reducer.usage_snapshot()
            metrics = event.source.metadata.get("metrics")
            timing = normalize_timing(metrics.get("timing")) if isinstance(metrics, Mapping) else {}
            yield {
                "type": "error",
                "message": event.error.message or "Agent 运行失败",
                "session_id": execution_context.get("session_id", ""),
                "usage": usage.model_dump() if usage is not None else None,
                **({"timing": timing} if timing else {}),
                **skill_eval_response_fields(metrics),
            }
        elif isinstance(event, RunCanceled):
            usage = execution_context.get("terminal_usage") or reducer.usage_snapshot()
            metrics = event.source.metadata.get("metrics")
            timing = normalize_timing(metrics.get("timing")) if isinstance(metrics, Mapping) else {}
            yield {
                "type": "cancelled",
                "session_id": execution_context.get("session_id", ""),
                "usage": usage.model_dump() if usage is not None else None,
                **({"timing": timing} if timing else {}),
                **skill_eval_response_fields(metrics),
            }
        elif isinstance(event, RunCompleted):
            usage = execution_context.get("terminal_usage") or reducer.usage_snapshot()
            completion_metadata = dict(event.source.metadata)
            metrics = completion_metadata.get("metrics")
            metrics = metrics if isinstance(metrics, Mapping) else {}
            timing = normalize_timing(metrics.get("timing"))
            request_metadata = kwargs.get("request_metadata")
            requested_agentengine = (
                request_metadata.get("agentengine")
                if isinstance(request_metadata, Mapping)
                else None
            )
            if isinstance(requested_agentengine, Mapping):
                completion_metadata["agentengine"] = {
                    key: value
                    for key, value in requested_agentengine.items()
                    if key != "session_context"
                }
            completion_metadata["runtime"] = {
                "duration_ms": timing.get(
                    "agent_duration_ms",
                    metrics.get("duration_ms", event.source.metadata.get("duration_ms")),
                ),
                "runtime_type": kwargs["launch_context"].runtime_type,
            }
            yield {
                "type": "completed",
                "output_text": _selected_output_text(projection, event),
                "session_id": execution_context.get("session_id", ""),
                "usage": usage.model_dump() if usage is not None else None,
                "metadata": completion_metadata,
                **({"timing": timing} if timing else {}),
                **skill_eval_response_fields(metrics),
            }


def _tool_call_semantic(part: ToolCallContent) -> dict[str, Any]:
    return {
        "type": "tool_call",
        "name": part.name,
        "args": part.arguments if isinstance(part.arguments, dict) else {},
        "run_id": part.call_id,
    }


def _selected_output_text(projection: RunProjection, completed: RunCompleted) -> str:
    """Resolve final text exclusively through authoritative run output refs."""

    chunks: list[str] = []
    for ref in completed.output_refs:
        item = next(
            (
                candidate
                for candidate in projection.items
                if candidate.scope_id == ref.scope_id and candidate.item_id == ref.item_id
            ),
            None,
        )
        if item is None:
            continue
        for part in item.parts:
            if isinstance(part, TextContent) and (
                ref.part_id is None or ref.part_id == part.part_id
            ):
                chunks.append(part.text)
    return "".join(chunks)


@transient_skill_connection
async def invoke_runtime_conversation_once(
    *,
    return_interrupt: bool = False,
    **kwargs: Any,
) -> tuple[str, dict[str, Any]]:
    """Collect one RuntimeExecutor turn for non-streaming protocol responses."""

    session_id = str(kwargs.get("session_id") or "")
    output_text = ""
    usage: dict[str, Any] = {}
    metadata: dict[str, Any] = {}
    finished = False
    timing: dict[str, Any] = {}
    result_fields: dict[str, Any] = {}
    if return_interrupt:
        kwargs["_include_control_events"] = True
    interactions: dict[str, Any] = {}
    async for event in iter_runtime_conversation_semantic_events(**kwargs):
        event_type = event.get("type")
        if event_type == "started":
            session_id = str(event.get("session_id") or session_id)
        elif event_type == "text":
            delta = str(event.get("delta") or "")
            output_text = delta if event.get("replace") else output_text + delta
        elif event_type == "completed":
            finished = True
            session_id = str(event.get("session_id") or session_id)
            output_text = str(event.get("output_text") or output_text)
            usage = dict(event.get("usage") or {})
            metadata = dict(event.get("metadata") or {})
            timing = normalize_timing(event.get("timing"))
            result_fields = skill_eval_response_fields(event)
        elif event_type == "error":
            raise RuntimeError(str(event.get("message") or "Agent 运行失败"))
        elif event_type == "cancelled":
            raise asyncio.CancelledError
        elif event_type == "interaction" and return_interrupt:
            interactions[event["interaction_id"]] = event["request"]
        elif event_type == "interrupt":
            if not return_interrupt:
                raise RuntimeError("runtime input is required before this run can complete")
            # A second wait is a normal outcome of ResumeRun. Drain the stream
            # and return only the public identifiers for the next submission.
            info = dict(event.get("interrupt_info") or {})
            for key in ("run_id", "continuation_id", "interaction_id"):
                if event.get(key):
                    info[key] = event[key]
            request = interactions.get(info.get("interaction_id"))
            if request and request.get("request_type") == "structured_input":
                info.update(prompt=request.get("prompt"), schema=request.get("schema"))
            finished = True
            result_fields = {
                "status": "incomplete",
                "incomplete_details": {"reason": "approval_required", "ksadk_interrupt": info},
            }
    if not finished:
        raise RuntimeError("runtime did not produce a completed result")
    return session_id, {
        "output_text": output_text,
        **result_fields,
        "usage": usage,
        "metadata": metadata,
        **({"timing": timing} if timing else {}),
    }


__all__ = [
    "invoke_runtime_conversation_once",
    "iter_runtime_conversation_events",
    "iter_runtime_conversation_semantic_events",
]
