"""Shared conversation preprocessing for RuntimeAdapter-backed transports."""

from __future__ import annotations

import asyncio
from collections.abc import Mapping
from dataclasses import asdict, dataclass
from typing import Any

from ksadk.conversations.runtime_input import (
    _build_runner_ambient_contexts,
    _build_runner_request_payload,
    _inject_runner_deferred_tools_for_request,
    _runner_type_name,
)
from ksadk.conversations.runtime_payloads import PreparedConversationTurn
from ksadk.conversations.runtime_preparation import build_run_input
from ksadk.runtime.adapter import (
    CONVERSATION_PREPROCESSING_METADATA_KEY,
    StartRequest,
)
from ksadk.runtime_context import (
    TRUSTED_IDENTITY_METADATA_KEY,
    PlatformIdentityContext,
    PlatformInvocationContext,
)
from ksadk.session_context import split_session_context


@dataclass
class PreparedRuntimeStart:
    """Runner payload plus the ContextVar/tracing identity used to execute it."""

    runner_input: dict[str, Any]
    context: PlatformInvocationContext
    input_text: str
    response_id: str | None = None


def _fallback_messages(input_value: Any) -> list[dict[str, Any]]:
    if isinstance(input_value, list) and all(isinstance(item, dict) for item in input_value):
        return [dict(item) for item in input_value]
    if isinstance(input_value, dict) and isinstance(input_value.get("messages"), list):
        return [dict(item) for item in input_value["messages"] if isinstance(item, dict)]
    return [{"role": "user", "content": input_value}]


async def prepare_runtime_start(request: StartRequest, runner: Any) -> PreparedRuntimeStart | None:
    """Prepare an opted-in StartRequest through the canonical conversation pipeline.

    Requests without ``conversation_request`` retain the frozen RuntimeAdapter v1
    behavior.  This keeps A2A, Harness and framework contract callers unchanged while
    allowing AG-UI and future transports to share the production input semantics.
    """

    conversation = request.conversation_preprocessing()
    if conversation is None:
        return None

    prepare_for_request = getattr(runner, "prepare_for_request", None)
    if callable(prepare_for_request):
        prepare_for_request(request.model)

    outer_metadata = {
        key: value
        for key, value in request.metadata.items()
        if key not in {CONVERSATION_PREPROCESSING_METADATA_KEY, "session_context"}
    }
    request_metadata = {**outer_metadata, **conversation.request_metadata}
    identity_payload: Any = request_metadata.get(TRUSTED_IDENTITY_METADATA_KEY)
    messages = conversation.messages or _fallback_messages(request.input)
    raw_prepared = (conversation.model_extra or {}).get("prepared_turn")
    if isinstance(raw_prepared, Mapping):
        prepared = PreparedConversationTurn(**dict(raw_prepared))
        merged_metadata = {
            **prepared.request_metadata,
            **request_metadata,
        }
        identity_payload = merged_metadata.pop(TRUSTED_IDENTITY_METADATA_KEY, identity_payload)
        snapshot, prepared.request_metadata = split_session_context(merged_metadata)
        controls = merged_metadata.get("agentengine")
        if isinstance(controls, Mapping) and "session_context" in controls:
            prepared.session_context = snapshot.to_payload()
    else:
        prepared = await build_run_input(
            agent_id=str(request.agent_id or "agent"),
            user_id=request.user_id,
            session_id=request.session_id,
            messages=messages,
            model=request.model,
            model_metadata=conversation.model_metadata or None,
            model_options=conversation.model_options or None,
            state_delta=conversation.state_delta or None,
            instructions=conversation.instructions,
            request_metadata=request_metadata,
            custom_metadata=conversation.custom_metadata,
            invocation_id=str(request.metadata.get("invocation_id") or "") or None,
            runner=runner,
            runtime_type=_runner_type_name(runner),
            # PR A：从 request.config 提取 agent_system/agent_task（Studio resolver 注入），
            # 编译真实 CompiledPrompt 供 hash/trace。不改 Runner 输入。
            agent_system=str(request.config.get("agent_system") or ""),
            agent_task=str(request.config.get("agent_task") or ""),
            # PR B：per-Build 接管标记（Studio resolver 据 prompt_ownership 注入）。
            # 非空（ksadk_hosted）→ ksadk 编译并接管 instructions（仅 ksadk-owned LangGraph）。
            prompt_integration_mode=str(request.config.get("prompt_integration_mode") or ""),
            context_engine_rollout=str(request.config.get("context_engine_rollout") or "") or None,
            memory_recall_enabled=request.config.get("memory_recall_enabled"),
            memory_write_rollout=str(request.config.get("memory_write_rollout") or "") or None,
            memory_enabled=request.config.get("memory_enabled"),
            memory_write_mode=str(request.config.get("memory_write_mode") or "candidate"),
            flush_before_compaction=bool(request.config.get("flush_before_compaction", True)),
            provider_ref=str(request.config.get("provider_ref") or "local-default"),
        )
        request_metadata.pop(TRUSTED_IDENTITY_METADATA_KEY, None)
    _inject_runner_deferred_tools_for_request(runner, prepared)
    if not isinstance(raw_prepared, Mapping):
        # A native interrupt resumes this prepared turn, not another user
        # turn. Freeze the SDK-produced preparation for durable restoration;
        # reusing it avoids another user echo, compaction or state mutation.
        original = dict(request.metadata[CONVERSATION_PREPROCESSING_METADATA_KEY])
        request.metadata[CONVERSATION_PREPROCESSING_METADATA_KEY] = {
            **original, "prepared_turn": asdict(prepared),
        }
    ambient_contexts = await asyncio.to_thread(
        _build_runner_ambient_contexts,
        runner=runner,
        user_id=prepared.user_id or request.user_id,
        user_input=prepared.user_input,
    )
    # Studio/平台控制面可以按 AgentVersion 的 providerRef 提前完成召回；它比仅依赖
    # 长期记忆环境变量产生的 ambient 结果更具体，不能被后者的空结果覆盖。
    if prepared.memory_context is not None:
        ambient_contexts["memory_context"] = prepared.memory_context
    if prepared.memory_recall_events:
        ambient_contexts["memory_recall_events"] = list(prepared.memory_recall_events)
    else:
        prepared.memory_recall_events = ambient_contexts.get("memory_recall_events", [])
    from ksadk.session_context import SessionContext

    runtime_context = PlatformInvocationContext(
        session=SessionContext.from_payload(prepared.session_context),
        agent_id=str(request.agent_id or "agent"),
        user_id=prepared.user_id or request.user_id,
        account_id=str(conversation.account_id or ""),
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
        metadata=dict(conversation.custom_metadata),
        model=request.model,
        model_options=prepared.model_options,
        kb_context=ambient_contexts.get("kb_context"),
        memory_context=ambient_contexts.get("memory_context"),
        tool_approval_mode=str(prepared.request_metadata.get("tool_approval_mode") or ""),
        identity=PlatformIdentityContext.from_payload(identity_payload),
    )
    canonical_payload = _build_runner_request_payload(
        prepared=prepared,
        model=request.model,
        runtime_context=runtime_context,
        runner=runner,
    )
    return PreparedRuntimeStart(
        runner_input={**request.config, **canonical_payload},
        context=runtime_context,
        input_text=prepared.user_input or prepared.user_display_input,
        response_id=conversation.response_id,
    )


__all__ = ["PreparedRuntimeStart", "prepare_runtime_start"]
