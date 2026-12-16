from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from ksadk.agui.a2ui_projection import project_a2ui_operations
from ksadk.conversations.projector import project_conversation_item
from ksadk.events.canonical import (
    ContinuationCreated,
    ContinuationResumed,
    InteractionRequested,
    InteractionResolved,
    ItemCompleted,
    ItemFailed,
    ItemStarted,
    ItemUpdated,
    RunCanceled,
    RunCompleted,
    RunFailed,
    RunInterrupted,
    RunProgress,
    RunStarted,
    RuntimeEvent,
    UsageReported,
    dump_runtime_event,
)
from ksadk.events.content import (
    ContentSnapshot,
    DataContent,
    TextContent,
    ToolCallContent,
    ToolResultContent,
)
from ksadk.events.usage import usage_mode


def _is_pause_interruption(event: RunInterrupted) -> bool:
    return event.reason == "user_pause" or (
        event.reason == "paused" and event.source.metadata.get("engine_kind") == "native"
    )


def project_runtime_event(
    event: RuntimeEvent,
    *,
    session_id: str | None = None,
    public_run_id: str | None = None,
) -> tuple[str, dict[str, Any]]:
    """Project the canonical RuntimeEvent into Studio's persisted event view.

    公开承诺字段（契约声明见 ``ksadk/events/projections.py``，执行形态为
    ``tests/protocol/test_cross_projection_golden.py``）：
    - 所有事件 payload 必含 ``runId``/``scopeId``；
    - ``message.*``/``thinking.*`` 含 ``itemId``（delta 另含 ``partId``）；
    - ``tool.*``/``command.*``/``approval.*``/``a2ui.*`` 含 ``itemId``；
    - ``a2ui.surface.*`` 含 ``surfaceId`` 与 ``a2uiOperations`` 列表。

    内部不保证字段：除上述外的 payload 附加键、事件类型枚举的完备性
    （新增 canonical 事件类型在未适配前可能整条丢弃）。
    """

    if isinstance(event, RunStarted):
        projected = "run.started"
        payload: dict[str, Any] = {}
    elif isinstance(event, RunProgress):
        projected = "run.progress"
        payload = {"progress": event.progress, "message": event.message}
    elif isinstance(event, RunCompleted):
        projected = "run.completed"
        payload = {}
    elif isinstance(event, RunFailed):
        projected = "run.failed"
        payload = {"error": event.error.message or ""}
    elif isinstance(event, RunCanceled):
        projected = "run.cancelled"
        payload = {"reason": event.reason or ""}
    elif isinstance(event, RunInterrupted):
        projected = "run.paused" if _is_pause_interruption(event) else "run.interrupted"
        payload = {"reason": event.reason or ""}
    elif isinstance(event, ItemStarted) and event.item_kind in {"message", "reasoning"}:
        # 首段文本随 ItemStarted 到达；不投影会让 live 流丢掉第一个 chunk
        # （增量在 ItemUpdated 里才开始出现）。
        text = ""
        if event.initial:
            for part in event.initial.parts:
                if isinstance(part, TextContent):
                    text += part.text
        is_thinking = event.item_kind == "reasoning"
        if text:
            projected = "thinking.delta" if is_thinking else "message.delta"
            payload = {"text": text}
        else:
            projected = "thinking.started" if is_thinking else "message.started"
            payload = {"itemId": event.item_id}
    elif isinstance(event, ItemUpdated) and event.item_kind in {"message", "reasoning"}:
        text = event.update.text if isinstance(event.update, TextContent) else ""
        is_thinking = event.item_kind == "reasoning"
        projected = "thinking.delta" if is_thinking else "message.delta"
        payload = {"text": text}
    elif isinstance(event, ItemCompleted) and event.item_kind in {"message", "reasoning"}:
        text = ""
        for part in event.snapshot.parts:
            if isinstance(part, TextContent):
                text = part.text
                break
        is_thinking = event.item_kind == "reasoning"
        projected = "thinking.completed" if is_thinking else "message.completed"
        payload = {"text": text}
    elif isinstance(event, ItemStarted) and event.item_kind == "tool_call":
        tool_part = _first_content(event.initial, ToolCallContent) if event.initial else None
        if tool_part is not None and tool_part.name == "codex.command":
            projected = "command.started"
            args = tool_part.arguments if isinstance(tool_part.arguments, dict) else {}
            payload = {
                "callId": tool_part.call_id,
                "command": str(args.get("command") or ""),
                "cwd": str(args.get("cwd") or ""),
                "commandActions": args.get("command_actions") or [],
            }
        elif tool_part is not None:
            projected = "tool.started"
            payload = {
                "callId": tool_part.call_id,
                "tool": tool_part.name,
                "args": tool_part.arguments,
            }
        else:
            projected = "tool.started"
            payload = {}
    elif (
        isinstance(event, ItemUpdated)
        and event.item_kind == "tool_call"
        and event.source.metadata.get("tool_display")
    ):
        projected = "tool.progress"
        payload = {
            "callId": event.source.metadata.get("call_id"),
            "tool": event.source.metadata.get("tool_name"),
            "status": "running",
        }
    elif isinstance(event, ItemCompleted) and event.item_kind == "tool_call":
        tool_call = _first_content(event.snapshot, ToolCallContent)
        tool_result = _first_content(event.snapshot, ToolResultContent)
        if tool_call is not None and tool_call.name == "codex.command":
            projected = "command.completed"
            result = (
                tool_result.result
                if tool_result is not None and isinstance(tool_result.result, dict)
                else {}
            )
            payload = {
                "callId": tool_call.call_id,
                "status": (
                    "failed"
                    if tool_result is not None and tool_result.is_error
                    else str(result.get("status") or "")
                ),
                "exitCode": result.get("exit_code"),
                "durationMs": result.get("duration_ms"),
                "output": str(result.get("output") or ""),
            }
        else:
            projected = "tool.completed"
            result = (
                tool_result.result
                if tool_result is not None and isinstance(tool_result.result, dict)
                else {}
            )
            tool_status = str(result.get("status") or "")
            if tool_result is not None and tool_result.is_error:
                tool_status = "failed"
            call_id = (tool_call or tool_result).call_id if (tool_call or tool_result) else ""
            payload = {
                "callId": call_id,
                "tool": tool_call.name if tool_call is not None else "",
                "status": tool_status,
                "durationMs": result.get("duration_ms"),
                "output": str(result.get("output") or ""),
            }
            if tool_result is not None and tool_result.is_error:
                payload["error"] = str(result.get("error") or "")
    elif (
        isinstance(event, (ItemStarted, ItemUpdated, ItemCompleted))
        and event.item_kind == "data"
        and event.source.protocol == "a2ui"
    ):
        projected, payload = _project_a2ui_surface(event)
    elif isinstance(event, InteractionRequested):
        if event.interaction_kind == "approval":
            projected = "approval.requested"
            payload = {
                "approvalId": event.interaction_id,
                "callId": event.request.call_id or "",
                "kind": event.request.kind,
                "detail": event.request.detail,
            }
        else:
            projected = "a2ui.interaction"
            payload = {
                "interactionId": event.interaction_id,
                "kind": "form",
                "inputSchema": event.request.schema_,
                "message": event.request.prompt or "",
                "callId": event.source.native_event_id or event.interaction_id,
            }
    elif isinstance(event, InteractionResolved):
        if event.interaction_kind == "approval":
            projected = "approval.resolved"
            payload = {
                "approvalId": event.interaction_id,
                "callId": str(event.source.metadata.get("call_id") or ""),
                "decision": event.response.decision,
            }
        else:
            projected = "a2ui.action"
            payload = {"interactionId": event.interaction_id}
    elif isinstance(event, ContinuationCreated):
        projected = "checkpoint.created"
        payload = {
            "checkpointId": event.continuation_id,
            "granularity": event.ref.get("granularity", "snapshot"),
            "resumable": event.resumable,
        }
    elif isinstance(event, ContinuationResumed):
        projected = "checkpoint.resumed"
        payload = {
            "checkpointId": event.continuation_id,
            "resumeAttemptId": event.resume_attempt_id,
        }
    elif isinstance(event, UsageReported):
        projected = "usage.reported"
        payload = {
            "inputTokens": event.input_tokens,
            "outputTokens": event.output_tokens,
            "totalTokens": event.total_tokens,
            "cachedTokens": event.cached_tokens,
            "reasoningTokens": event.reasoning_tokens,
            "mode": usage_mode(event),
        }
    else:
        projected = event.event_type
        payload = {}

    _attach_studio_identity(payload, event)
    if public_run_id and public_run_id != event.run_id:
        payload["runtimeRunId"] = event.run_id
        payload["runId"] = public_run_id
    payload["runtimeEvent"] = dump_runtime_event(event)
    # Additive only: legacy Studio/Web consumers keep reading the established
    # event type and payload keys.  New surfaces may opt into this typed,
    # identity-aware representation without reconstructing one from text.
    payload["conversationItem"] = project_conversation_item(
        event,
        session_id=session_id,
        run_id=public_run_id,
    ).model_dump(by_alias=True, exclude_none=True, mode="json")
    return projected, payload


def _first_content(snapshot: ContentSnapshot | None, content_type: type) -> Any | None:
    if snapshot is None:
        return None
    for part in snapshot.parts:
        if isinstance(part, content_type):
            return part
    return None


def _project_a2ui_surface(
    event: ItemStarted | ItemUpdated | ItemCompleted,
) -> tuple[str, dict[str, Any]]:
    if isinstance(event, ItemStarted):
        projected = "a2ui.surface.begin"
        data_parts = event.initial.parts if event.initial is not None else ()
    elif isinstance(event, ItemUpdated):
        projected = "a2ui.surface.update"
        data_parts = (event.update,) if isinstance(event.update, DataContent) else ()
    else:
        projected = "a2ui.surface.end"
        data_parts = event.snapshot.parts

    if event.source.metadata.get("operation_batch") is True and isinstance(event, ItemCompleted):
        # Completion closes the immutable canonical batch; it is not a request
        # to remove the surface that the batch just created.
        projected = "a2ui.surface.begin"

    surface_id = str(event.source.metadata.get("surface_id") or "")
    operations: list[dict[str, Any]] = []
    for part in data_parts:
        if isinstance(part, DataContent):
            data = part.data
            if isinstance(data, list):
                operations.extend(dict(op) for op in data if isinstance(op, Mapping))
            elif isinstance(data, Mapping):
                operations.extend(project_a2ui_operations(projected, data))
    if not operations:
        operations = project_a2ui_operations(projected, {"surface_id": surface_id})
    payload: dict[str, Any] = {
        "surfaceId": surface_id,
        "a2uiOperations": operations,
    }
    return projected, payload


def _attach_studio_identity(payload: dict[str, Any], event: RuntimeEvent) -> None:
    """Attach §8.4 identity fields (runId/scopeId/itemId/partId/operation)."""
    payload["runId"] = event.run_id
    payload["scopeId"] = event.scope_id
    if isinstance(event, (ItemStarted, ItemUpdated, ItemCompleted, ItemFailed)):
        payload["itemId"] = event.item_id
    if isinstance(event, ItemUpdated):
        payload["operation"] = event.op
    if isinstance(event, ItemUpdated) and hasattr(event.update, "part_id"):
        payload["partId"] = event.update.part_id
    if isinstance(event, ItemStarted) and event.initial is not None:
        for part in event.initial.parts:
            if hasattr(part, "part_id"):
                payload["partId"] = part.part_id
                break
    if isinstance(event, ItemCompleted):
        for part in event.snapshot.parts:
            if hasattr(part, "part_id"):
                payload["partId"] = part.part_id
                break
    if isinstance(event, (InteractionRequested, InteractionResolved)):
        payload["itemId"] = event.interaction_id
    if isinstance(event, (ContinuationCreated, ContinuationResumed)):
        payload["itemId"] = event.continuation_id
