from __future__ import annotations

from ksadk.skills.request_connection import transient_skill_connection

import asyncio
import json
import time
from contextlib import AsyncExitStack, nullcontext
from typing import Any, Callable, Dict, Mapping, Optional, Sequence

from ksadk.conversations.reasoning_markup import strip_reasoning_markup
from ksadk.conversations.run_kinds import (
    RUN_MODE_FOREGROUND,
    trigger_from_resume_input,
    validate_run_mode,
)
from ksadk.conversations.runtime_constants import (
    PTL_RETRY_KEEP_TAIL_GROUPS,
)
from ksadk.conversations.runtime_governance import (
    RuntimeCircuitOpen,
    _compact_conversation_history_with_governance,
    _governance_record_turn_start,
    _runtime_governance_from_env,
)
from ksadk.conversations.runtime_input import (
    _auto_save_ltm_turn,
    _build_runner_ambient_contexts,
    _build_runner_request_payload,
    _inject_runner_deferred_tools_for_request,
    _is_prompt_too_long_error,
    _runner_name,
    _runner_type_name,
)
from ksadk.conversations.runtime_metadata import _update_session_metadata_after_assistant_turn
from ksadk.conversations.runtime_observability import (
    _conversation_span_scope,
    _span_current_context,
    conversation_evidence,
    describe_conversation_turn,
    receipt_fields,
    _normalize_usage_payload,
    _set_conversation_output_attributes,
    _set_conversation_usage_attributes,
    _set_prompt_cache_attributes,
    _set_prompt_source_attributes,
    _set_skill_eval_result_attributes,
    _span_feedback_metadata,
)
from ksadk.conversations.runtime_persistence import (
    append_conversation_event,
    append_run_checkpoint_event,
    append_run_status_event,
)
from ksadk.conversations.runtime_preparation import _refresh_history, build_run_input
from ksadk.conversations.runtime_resume import (
    _checkpoint_event_args_from_agentengine_metadata,
    _extract_agentengine_metadata,
    _failed_status_for_resume,
    _merge_agentengine_metadata,
)
from ksadk.model_policy import fallback_model_for_exception, model_policy_options_for_model
from ksadk.runtime.skill_eval_result import skill_eval_response_fields
from ksadk.runtime_context import (
    TRUSTED_IDENTITY_METADATA_KEY,
    PlatformIdentityContext,
    PlatformInvocationContext,
    platform_invocation_scope,
    tool_execution_scope,
)
from ksadk.sessions import resolve_session_service
from ksadk.tracing.identity import business_user_id, invocation_user_id


def _perf_monotonic() -> float:
    return time.monotonic()


def _record_baseline_turn(
    *,
    prepared: Any,
    model: str | None,
    usage: Mapping[str, Any] | None,
    ptl: bool,
    attempts: int,
    turn_start_monotonic: float | None,
) -> None:
    """env-gated 旁路采集：未启用时 no-op，启用时记录一条 turn 基线。

    只读 prepared.shadow_context_plan + usage + PTL/latency 信号，不进决策路径、不抛异常。
    """
    from ksadk.context_engine.baseline import record_baseline_turn

    latency_ms = None
    if turn_start_monotonic is not None:
        latency_ms = int((time.monotonic() - turn_start_monotonic) * 1000)
    record_baseline_turn(
        getattr(prepared, "shadow_context_plan", None),
        session_id=getattr(prepared, "session_id", ""),
        invocation_id=getattr(prepared, "invocation_id", ""),
        model=str(model or ""),
        usage=usage,
        compaction_triggered=bool(getattr(prepared, "compaction_triggered", False)),
        compaction_trigger=str(getattr(prepared, "compaction_trigger", "") or ""),
        prompt_too_long=ptl,
        retry_attempts=attempts,
        turn_latency_ms=latency_ms,
    )


@transient_skill_connection
async def invoke_conversation_once(
    *,
    runner: Any,
    agent_id: str,
    user_id: str,
    session_id: Optional[str],
    messages: Sequence[Dict[str, Any]],
    model: Optional[str],
    prepare_runner: Callable[[Any, Optional[str]], None],
    model_metadata: Mapping[str, Any] | None = None,
    model_options: Mapping[str, Any] | None = None,
    state_delta: Optional[dict[str, Any]] = None,
    instructions: Optional[str] = None,
    request_metadata: Mapping[str, Any] | None = None,
    custom_metadata: Mapping[str, Any] | None = None,
    resume_input: Mapping[str, Any] | None = None,
    response_id: str | None = None,
    account_id: str | None = None,
    invocation_id: Optional[str] = None,
    session_service_provider: Callable[[], Any] | None = None,
    run_mode: str = RUN_MODE_FOREGROUND,
    agent_system: str = "",
    agent_task: str = "",
    prompt_integration_mode: str = "",
    resume_lifecycle_prepared: bool = False,
) -> tuple[str, dict[str, Any]]:
    """非流式 turn 编排入口。

    顺序固定为：写用户事件 -> 需要时 compact -> 写 run_status(in_progress)
    -> 调 runner -> PTL 时 compact/retry -> 写 assistant 结果 -> 写 completed。
    """
    provider = session_service_provider or resolve_session_service
    prepare_runner(runner, model)
    governance = _runtime_governance_from_env()
    _governance_record_turn_start(governance)
    # 入口算 run_trigger（不依赖 prepared，build_run_input 失败时也能用）
    entry_run_mode = validate_run_mode(run_mode)
    entry_run_trigger = trigger_from_resume_input(resume_input)
    try:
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
            governance_state=governance,
            session_service_provider=provider,
            run_mode=entry_run_mode,
            runner=runner,
            runtime_type=_runner_type_name(runner),
            agent_system=agent_system,
            agent_task=agent_task,
            prompt_integration_mode=prompt_integration_mode,
            resume_lifecycle_prepared=resume_lifecycle_prepared,
        )
        # prepared 之后的 run_status 写入复用 prepared 的 mode/trigger
        run_mode = prepared.run_mode
        run_trigger = prepared.run_trigger
    except RuntimeCircuitOpen as exc:
        if session_id:
            await append_run_status_event(
                session_id=session_id,
                author=_runner_name(runner),
                status=_failed_status_for_resume(resume_input),
                invocation_id=invocation_id,
                detail=str(exc),
                metadata={"governance": exc.metadata},
                session_service_provider=provider,
                run_mode=entry_run_mode,
                run_trigger=entry_run_trigger,
            )
        raise
    _inject_runner_deferred_tools_for_request(runner, prepared)
    effective_user_id = prepared.user_id or user_id
    invocation_identity = PlatformIdentityContext.from_payload(
        dict(request_metadata or {}).get(TRUSTED_IDENTITY_METADATA_KEY)
    )
    ambient_contexts = await asyncio.to_thread(
        _build_runner_ambient_contexts,
        runner=runner,
        user_id=effective_user_id,
        user_input=prepared.user_input,
    )
    prepared.memory_recall_events = ambient_contexts.get("memory_recall_events", [])
    from ksadk.session_context import SessionContext

    runtime_context = PlatformInvocationContext(
        session=SessionContext.from_payload(prepared.session_context),
        agent_id=agent_id,
        user_id=effective_user_id,
        account_id=str(account_id or ""),
        session_id=prepared.session_id,
        history=list(prepared.history),
        input_content=list(prepared.input_content),
        input_messages=list(prepared.input_messages),
        input_parts=list(prepared.user_parts),
        attachments=list(prepared.attachments),
        attachment_results=list(prepared.attachment_results),
        current_attachments=list(prepared.current_attachments),
        current_attachment_results=list(prepared.current_attachment_results),
        has_current_files=prepared.has_current_files,
        runner_type=_runner_type_name(runner),
        metadata=dict(custom_metadata or {}),
        model=model,
        model_options=prepared.model_options,
        kb_context=ambient_contexts.get("kb_context"),
        memory_context=ambient_contexts.get("memory_context"),
        tool_approval_mode=str(prepared.request_metadata.get("tool_approval_mode") or ""),
        identity=invocation_identity,
        trace_user_id=business_user_id(invocation_identity, user_id),
    )
    runner_name = _runner_name(runner)
    async with AsyncExitStack() as scopes:
        span = await scopes.enter_async_context(_conversation_span_scope(runner_name))
        evidence = scopes.enter_context(conversation_evidence(prepared, agent_id, span))
        describe_conversation_turn(
            span, prepared, agent_id=agent_id, user_id=invocation_user_id(runtime_context),
            runner_name=runner_name, model=model, response_id=response_id,
        )
        trace_metadata = _span_feedback_metadata(span)
        _baseline_turn_start = _perf_monotonic()
        _baseline_ptl = False
        _baseline_attempts = 0
        await append_run_status_event(
            session_id=prepared.session_id,
            author=runner_name,
            status="in_progress",
            invocation_id=prepared.invocation_id,
            session_service_provider=provider,
            run_mode=run_mode,
            run_trigger=run_trigger,
        )

        result: dict[str, Any] | None = None
        last_invoke_error: Exception | None = None
        for attempt in range(2):
            try:
                last_invoke_error = None
                runtime_context.history = list(prepared.history)
                with (platform_invocation_scope(runtime_context),
                      evidence.activate() if evidence else nullcontext(),
                      _span_current_context(span) if evidence else nullcontext()):
                    with tool_execution_scope(
                        session_id=prepared.session_id,
                        run_id=prepared.invocation_id,
                        invocation_id=prepared.invocation_id,
                    ):
                        result = await runner.invoke(
                            _build_runner_request_payload(
                                prepared=prepared,
                                model=model,
                                runtime_context=runtime_context,
                                runner=runner,
                            )
                        )
                break
            except asyncio.CancelledError:
                if evidence:
                    evidence.finish(status="cancelled")
                await append_run_status_event(
                    session_id=prepared.session_id,
                    author=runner_name,
                    status="cancelled",
                    invocation_id=prepared.invocation_id,
                    detail="cancel_requested",
                    session_service_provider=provider,
                    run_mode=run_mode,
                    run_trigger=run_trigger,
                )
                raise
            except Exception as exc:
                if (
                    attempt == 0
                    and _is_prompt_too_long_error(exc)
                    and not getattr(exc, "ksadk_model_boundary_failure", False)
                ):
                    _baseline_ptl = True
                    _baseline_attempts = attempt + 1
                    try:
                        checkpoint = await _compact_conversation_history_with_governance(
                            governance,
                            session_id=prepared.session_id,
                            author=runner_name,
                            invocation_id=prepared.invocation_id,
                            model=model,
                            model_metadata=prepared.model_metadata,
                            force=True,
                            trigger="prompt_too_long",
                            keep_tail_groups=PTL_RETRY_KEEP_TAIL_GROUPS,
                            session_service_provider=provider,
                            # PR D1：PTL 路径仍 force=True（trigger_band=emergency），
                            # 透传 ownership 便于未来按门控调 PTL 策略；当前行为等价。
                            prompt_integration_mode=getattr(
                                prepared, "prompt_integration_mode", ""
                            ),
                            compaction_owner=str(
                                (getattr(prepared, "shadow_context_plan", None) or {}).get(
                                    "compaction_owner", ""
                                )
                            ),
                        )
                    except RuntimeCircuitOpen as circuit_exc:
                        await append_run_status_event(
                            session_id=prepared.session_id,
                            author=runner_name,
                            status=_failed_status_for_resume(resume_input),
                            invocation_id=prepared.invocation_id,
                            detail=str(circuit_exc),
                            metadata={"governance": circuit_exc.metadata},
                            session_service_provider=provider,
                            run_mode=run_mode,
                            run_trigger=run_trigger,
                        )
                        raise circuit_exc
                    if checkpoint:
                        prepared = await _refresh_history(
                            prepared, session_service_provider=provider
                        )
                        runtime_context.history = list(prepared.history)
                        continue
                fallback_model = fallback_model_for_exception(exc, current_model=model or "")
                if attempt == 0 and fallback_model:
                    model = fallback_model
                    runtime_context.model = fallback_model
                    runtime_context.model_options = {
                        **prepared.model_options,
                        **model_policy_options_for_model(fallback_model),
                    }
                    prepare_runner(runner, fallback_model)
                    await append_run_status_event(
                        session_id=prepared.session_id,
                        author=runner_name,
                        status="in_progress",
                        invocation_id=prepared.invocation_id,
                        detail=f"fallback_model:{fallback_model}",
                        session_service_provider=provider,
                        run_mode=run_mode,
                        run_trigger=run_trigger,
                    )
                    continue
                last_invoke_error = exc
                await append_run_status_event(
                    session_id=prepared.session_id,
                    author=runner_name,
                    status=_failed_status_for_resume(resume_input),
                    invocation_id=prepared.invocation_id,
                    detail=str(exc),
                    session_service_provider=provider,
                    run_mode=run_mode,
                    run_trigger=run_trigger,
                )
                break

        if last_invoke_error is not None:
            raise last_invoke_error
        result = result or {}
        result_fields = skill_eval_response_fields(result)
        if result_fields:
            _set_skill_eval_result_attributes(span, result_fields["skill_eval_result"])
        output_text = strip_reasoning_markup(str(result.get("output", "")))
        result_usage = _normalize_usage_payload(result.get("usage"))
        result_last_usage = _normalize_usage_payload(
            (result.get("metadata") or {}).get("last_usage")
        ) or (result_usage if result_usage else {})
        _set_conversation_output_attributes(span, output_text)
        _set_conversation_usage_attributes(span, result_usage)
        _set_prompt_cache_attributes(
            span,
            session_id=prepared.session_id,
            plan=prepared.shadow_context_plan,
            usage=result_usage,
        )
        _set_prompt_source_attributes(span, getattr(prepared, "compiled_prompt", None))
        _record_baseline_turn(
            prepared=prepared,
            model=model,
            usage=result_usage,
            ptl=_baseline_ptl,
            attempts=_baseline_attempts,
            turn_start_monotonic=_baseline_turn_start,
        )
        result_agentengine_metadata = _extract_agentengine_metadata(result)
        assistant_metadata: dict[str, Any] = {
            **trace_metadata,
            **_merge_agentengine_metadata(prepared.request_metadata, result_agentengine_metadata),
        }
        if prepared.request_metadata:
            request_metadata_without_agentengine = {
                key: value
                for key, value in prepared.request_metadata.items()
                if key != "agentengine"
            }
            if request_metadata_without_agentengine:
                assistant_metadata["request_metadata"] = request_metadata_without_agentengine
        if result_usage:
            assistant_metadata["usage"] = result_usage
        if result_last_usage:
            assistant_metadata["last_usage"] = result_last_usage
        if response_id:
            assistant_metadata["response_id"] = response_id
        checkpoint_args = _checkpoint_event_args_from_agentengine_metadata(
            (
                assistant_metadata.get("agentengine")
                if isinstance(assistant_metadata, Mapping)
                else None
            ),
            fallback_run_id=prepared.invocation_id,
        )
        if checkpoint_args:
            await append_run_checkpoint_event(
                session_id=prepared.session_id,
                author=runner_name,
                run_id=checkpoint_args["run_id"],
                checkpoint_id=checkpoint_args["checkpoint_id"],
                framework=checkpoint_args["framework"],
                framework_ref=checkpoint_args["framework_ref"],
                phase=checkpoint_args.get("phase") or "completed",
                invocation_id=prepared.invocation_id,
                metadata=checkpoint_args.get("metadata"),
                session_service_provider=provider,
            )
        await append_conversation_event(
            session_id=prepared.session_id,
            author=runner_name,
            role="model",
            text=output_text,
            invocation_id=prepared.invocation_id,
            event_type="assistant_message",
            metadata=assistant_metadata or None,
            session_service_provider=provider,
        )
        await _update_session_metadata_after_assistant_turn(
            service=provider(),
            session_id=prepared.session_id,
            assistant_text=output_text,
            model=model,
        )
        await _auto_save_ltm_turn(
            agent_id=agent_id,
            user_id=effective_user_id,
            prepared=prepared,
            output_text=output_text,
            runner_type=runtime_context.runner_type,
            model=model,
        )
        await append_run_status_event(
            session_id=prepared.session_id,
            author=runner_name,
            status="completed",
            invocation_id=prepared.invocation_id,
            session_service_provider=provider,
            run_mode=run_mode,
            run_trigger=run_trigger,
        )
        if evidence:
            evidence.finish(status="completed", output=output_text)
        result_payload: dict[str, Any] = {
            **receipt_fields(evidence),
            **result_fields,
            "output_text": output_text,
            "model": model,
            "metadata": {
                **trace_metadata,
                **receipt_fields(evidence),
                **{
                    key: value
                    for key, value in prepared.request_metadata.items()
                    if key not in {"agentengine", "execution_receipt"}
                },
                **_merge_agentengine_metadata(
                    prepared.request_metadata, result_agentengine_metadata
                ),
            },
        }
        if result_usage:
            result_payload["usage"] = result_usage
            result_payload["metadata"]["usage"] = result_usage
        if result_last_usage:
            result_payload["metadata"]["last_usage"] = result_last_usage
        if response_id:
            result_payload["response_id"] = response_id
        return prepared.session_id, result_payload


def _response_sse(event: str, data: Mapping[str, Any]) -> str:
    return f"event: {event}\ndata: {json.dumps(dict(data), ensure_ascii=False)}\n\n"
