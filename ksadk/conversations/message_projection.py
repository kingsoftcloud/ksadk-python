from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any
from urllib.parse import quote

from ksadk.conversations.a2ui_projection import project_a2ui_activities as _project_a2ui_activities
from ksadk.conversations.message_projection_blocks import (
    _canonical_message_windows,
    _event_metadata,
    _event_text,
    _project_interleaved_blocks,
    _reconcile_part_updates,
)
from ksadk.conversations.message_projection_outcomes import (
    normalize_interaction_history_envelope,
    settle_unfinished_tool_history,
)


def project_session_messages(
    events: Sequence[Mapping[str, Any]],
    *,
    include_reasoning: bool = False,
    include_tool_events: bool = False,
    include_attachments: bool = True,
    session_id: str | None = None,
) -> list[dict[str, Any]]:
    """Project persisted runtime events into the chat history contract.

    公开承诺字段（契约声明见 ``ksadk/events/projections.py``，执行形态为
    ``tests/protocol/test_cross_projection_golden.py``）：
    - 每条消息含 ``Role``/``Content.text``/``SeqId``/``StartSeqId``；
    - 开启 include_reasoning 时含 ``Reasoning``；开启 include_tool_events 时
      含 ``ToolEvents``（approval 项含 ``ApprovalRequestId``）；
    - A2UI 项以 ``Activities`` 携带（内含 ``surfaceId``）。

    内部不保证字段：分组实现细节、事件归并产生的中间键、未经开关开启的
    可选区块。
    """

    if session_id and any(e.get("EventType") == "run.completed" for e in events):
        from ksadk.kernel.feedback import feedback_rows

        events = feedback_rows(events, session_id)
    agui_invocations = _agui_invocation_ids(events)
    normalized = [
        _normalize_runtime_event(event, agui_invocations=agui_invocations) for event in events
    ]
    approval_responses = _approval_response_events(normalized)
    groups: dict[str, list[Mapping[str, Any]]] = {}
    for event in sorted(normalized, key=lambda item: int(item.get("SeqId") or 0)):
        invocation_id = str(event.get("InvocationId") or f"seq:{event.get('SeqId')}")
        groups.setdefault(invocation_id, []).append(event)

    messages: list[dict[str, Any]] = []
    for group in groups.values():
        messages.extend(
            _project_event_group(
                group,
                include_reasoning=include_reasoning,
                include_tool_events=include_tool_events,
                include_attachments=include_attachments,
                approval_responses=approval_responses,
            )
        )
    projected = sorted(messages, key=lambda item: int(item.get("SeqId") or 0))
    if session_id:
        for message in projected:
            for attachment in message.get("Attachments") or []:
                file_uri = str(attachment.get("file_uri") or "")
                if file_uri.startswith(("ksadk-upload://", "ae-upload://")):
                    attachment["url"] = (
                        "/agentengine/api/v1/AttachmentContent?FileUri="
                        f"{quote(file_uri, safe='')}&SessionId={quote(str(session_id), safe='')}"
                    )
    return projected


def _project_event_group(
    events: Sequence[Mapping[str, Any]],
    *,
    include_reasoning: bool,
    include_tool_events: bool,
    include_attachments: bool,
    approval_responses: Mapping[str, Mapping[str, Any]],
) -> list[dict[str, Any]]:
    events = _reconcile_part_updates(events)
    reasoning = [
        {"text": _event_text(event), "SeqId": event.get("SeqId")}
        for event in events
        if event.get("EventType") == "reasoning" and _event_text(event)
    ]
    # Split tool events: approval-only events before first assistant_message
    # vs all tool events. When approval events precede a text completion, they
    # get their own assistant message placeholder.
    all_tool_events = (
        _project_tool_events(events, approval_responses=approval_responses)
        if include_tool_events
        else []
    )
    activities = _project_a2ui_activities(events)
    projected: list[dict[str, Any]] = []
    assistant_seen = False
    latest_snapshot: Mapping[str, Any] | None = None
    streamed_text = ""
    start_seq_id = min((int(event.get("SeqId") or 0) for event in events), default=0)

    # Check if there are approval events before the first assistant_message.
    # When approval events precede a text completion, they get their own
    # assistant message placeholder with empty text.
    has_assistant_message = any(
        str(e.get("EventType") or "") == "assistant_message" for e in events
    )
    pre_assistant_tool_events: list[dict[str, Any]] = []
    post_assistant_tool_events: list[dict[str, Any]] = []
    if has_assistant_message and all_tool_events:
        # Split: approval events go to pre_assistant, tool_call/tool_result
        # go to post_assistant.
        for te in all_tool_events:
            if te.get("Type") == "approval":
                pre_assistant_tool_events.append(te)
            else:
                post_assistant_tool_events.append(te)
    else:
        post_assistant_tool_events = list(all_tool_events)

    has_pre_assistant_approvals = bool(pre_assistant_tool_events)
    block_windows = (
        _canonical_message_windows(events) if include_reasoning or include_tool_events else {}
    )

    for event in events:
        event_type = str(event.get("EventType") or "")
        if event_type == "user_message":
            message = _base_message(event, "user")
            if include_attachments:
                attachments = _event_attachments(event)
                if attachments:
                    message["Attachments"] = attachments
            projected.append(message)
        elif event_type == "assistant_message":
            # If there are approval events that preceded this assistant_message,
            # emit a placeholder assistant message for them first.
            if has_pre_assistant_approvals and not assistant_seen:
                anchor = next(
                    (
                        e for e in events
                        if str(e.get("EventType") or "")
                        in {"approval_request", "interaction.requested"}
                    ),
                    events[0],
                )
                placeholder = _base_message(anchor, "assistant", content="")
                if include_tool_events and pre_assistant_tool_events:
                    placeholder["ToolEvents"] = pre_assistant_tool_events
                projected.append(placeholder)
                assistant_seen = True
                # Don't add tool_events/reasoning to the next message — they
                # belong to the placeholder.
            message = _base_message(event, "assistant")
            window = block_windows.get(event.get("_message_item_id"))
            row_reasoning = reasoning
            row_tools = post_assistant_tool_events
            if window:
                seq_ids = {entry.get("SeqId") for entry in window}
                row_reasoning = [part for part in reasoning if part["SeqId"] in seq_ids]
                row_tools = [tool for tool in row_tools if tool.get("SeqId") in seq_ids]
            if include_reasoning and row_reasoning:
                message["Reasoning"] = row_reasoning
            if include_tool_events and row_tools:
                message["ToolEvents"] = row_tools
            if include_reasoning:
                blocks = _project_interleaved_blocks(
                    window or events,
                    tool_events=row_tools,
                    expected_text=message["Content"]["text"],
                )
                if blocks:
                    message["Blocks"] = blocks
            projected.append(message)
            assistant_seen = True
        elif event_type == "assistant_stream_snapshot":
            latest_snapshot = event
        elif event_type == "assistant_stream_delta":
            streamed_text += _event_text(event)

    if not assistant_seen and (
        latest_snapshot is not None or streamed_text or reasoning or all_tool_events or activities
    ):
        anchor = next(
            (
                event
                for event in reversed(events)
                if event.get("EventType")
                in {
                    "assistant_stream_snapshot",
                    "assistant_stream_delta",
                    "approval_request",
                    "interaction.requested",
                    "tool_call",
                    "reasoning",
                    "a2ui.surface.begin",
                    "a2ui.surface.update",
                    "a2ui.surface.end",
                }
            ),
            events[-1],
        )
        message = _base_message(
            anchor,
            "assistant",
            content=(
                _event_text(latest_snapshot) if latest_snapshot is not None else streamed_text
            ),
        )
        if include_reasoning and reasoning:
            message["Reasoning"] = reasoning
        if all_tool_events:
            message["ToolEvents"] = all_tool_events
        if include_reasoning:
            blocks = _project_interleaved_blocks(
                events,
                tool_events=all_tool_events,
                expected_text=message["Content"]["text"],
            )
            if blocks:
                message["Blocks"] = blocks
        projected.append(message)

    if activities:
        assistant = next(
            (message for message in reversed(projected) if message.get("Role") == "assistant"),
            None,
        )
        if assistant is not None:
            assistant["Activities"] = activities

    for message in projected:
        message["StartSeqId"] = start_seq_id
    return projected


def _base_message(
    event: Mapping[str, Any],
    role: str,
    *,
    content: str | None = None,
) -> dict[str, Any]:
    metadata = _event_metadata(event)
    message: dict[str, Any] = {
        "MessageId": event.get("EventId"),
        "Role": role,
        "Content": {"text": _event_text(event) if content is None else content},
        "Timestamp": event.get("Timestamp"),
        "SeqId": event.get("SeqId"),
        "InvocationId": event.get("InvocationId"),
    }
    for target, *sources in (
        ("ResponseId", "response_id", "ResponseId"),
        ("TraceId", "trace_id", "TraceId"),
        ("RootSpanId", "root_span_id", "rootSpanId", "RootSpanId"),
    ):
        value = next((metadata.get(source) for source in sources if metadata.get(source)), None)
        if value:
            message[target] = str(value)
    return message


def _project_tool_events(
    events: Sequence[Mapping[str, Any]],
    *,
    approval_responses: Mapping[str, Mapping[str, Any]],
) -> list[dict[str, Any]]:
    projected: list[dict[str, Any]] = []
    pending_calls: list[tuple[str, Any, dict[str, Any]]] = []
    pending_by_key: dict[str, dict[str, Any]] = {}
    seen_result_receipts: set[str] = set()

    for event in events:
        event_type = str(event.get("EventType") or "")
        metadata = _event_metadata(event)
        if event_type == "tool_call":
            pair_key = _tool_pair_key(metadata)
            existing = pending_by_key.get(pair_key) if pair_key else None
            if existing is not None and metadata.get("canonical_tool_call_snapshot"):
                # Native streams can publish arguments only in the terminal
                # snapshot. Enrich the original call without adding another
                # tool or resetting an already observed result to running.
                existing["Name"] = str(metadata.get("tool_name") or existing["Name"])
                existing["Args"] = metadata.get("tool_args")
                continue
            entry = _tool_event_from_call(event, metadata)
            projected.append(entry)
            pending_calls.append((pair_key, metadata.get("run_id"), entry))
            if pair_key:
                pending_by_key[pair_key] = entry
            continue
        if event_type != "tool_result":
            continue

        receipt = metadata.get("tool_receipt")
        receipt_key = (
            str(receipt.get("idempotency_key") or "") if isinstance(receipt, Mapping) else ""
        )
        if receipt_key and receipt_key in seen_result_receipts:
            continue
        if receipt_key:
            seen_result_receipts.add(receipt_key)

        name = str(metadata.get("tool_name") or "tool")
        pair_key = _tool_pair_key(metadata)
        match = pending_by_key.get(pair_key) if pair_key else None
        if match is None or match["Status"] != "running":
            # Old runtimes sometimes only recorded a tool name. Use it when
            # the remaining association is unambiguous, never across known IDs.
            candidates = [
                item for key, run_id, item in pending_calls
                if item["Name"] == name and item["Status"] == "running"
                and not (pair_key.startswith("call:") and key.startswith("call:"))
                and not (run_id and metadata.get("run_id") and run_id != metadata["run_id"])
            ]
            match = candidates[0] if len(candidates) == 1 else None
        if match is None:
            entry = _tool_event_from_call(event, metadata)
            projected.append(entry)
        else:
            entry = match
            if result_call_id := _explicit_tool_call_id(metadata):
                entry["ToolCallId"] = result_call_id
        output = metadata.get("tool_output", _event_text(event))
        entry["Status"] = (
            "failed" if metadata.get("tool_is_error") is True
            or (isinstance(output, Mapping) and output.get("ok") is False)
            else "completed"
        )
        entry["Result"] = output
        entry["ResultSeqId"] = event.get("SeqId")

    settle_unfinished_tool_history(projected, events)
    projected.extend(_project_approval_events(events, responses=approval_responses))
    return projected


def _explicit_tool_call_id(metadata: Mapping[str, Any]) -> Any:
    receipt = metadata.get("tool_receipt")
    return (metadata.get("call_id") or metadata.get("tool_call_id")
            or (receipt.get("tool_call_id") if isinstance(receipt, Mapping) else None))


def _tool_pair_key(metadata: Mapping[str, Any]) -> str:
    call_id = _explicit_tool_call_id(metadata)
    if call_id:
        return f"call:{call_id}"
    run_id = metadata.get("run_id")
    if run_id:
        return f"run:{run_id}:{metadata.get('tool_name') or 'tool'}"
    return ""


def _tool_event_from_call(event: Mapping[str, Any], metadata: Mapping[str, Any]) -> dict[str, Any]:
    call_id = _explicit_tool_call_id(metadata) or metadata.get("run_id")
    return {
        "SeqId": event.get("SeqId"),
        "Type": "tool_call",
        "Name": str(metadata.get("tool_name") or "tool"),
        "Args": metadata.get("tool_args"),
        "Status": "running",
        "ToolCallId": call_id,
    }


def _approval_status_from_resume(response: Any, resume_input: Mapping[str, Any]) -> str:
    """从 approval_response 事件的 resume_input 判断审批结果状态。

    支持两种协议：
    - mcp_approval_response: resume_input 含 approve/approved bool
    - ksadk_resume + decisions: resume_input.value.decisions[0].type 为
      approve/edit/reject（HumanInTheLoopMiddleware 协议）
    """
    if response is None:
        return "paused"
    outcome = str(resume_input.get("decision") or "")
    if outcome in {"submitted", "cancelled", "expired"}:
        return "completed" if outcome == "submitted" else outcome
    # ksadk_resume + decisions 协议
    value = resume_input.get("value")
    if isinstance(value, Mapping):
        decisions = value.get("decisions")
        if isinstance(decisions, list) and decisions:
            first = decisions[0]
            if isinstance(first, Mapping):
                decision_type = str(first.get("type") or "").strip().lower()
                if decision_type in {"approve", "edit"}:
                    return "approved"
                if decision_type in {"reject", "respond"}:
                    return "denied"
    # mcp_approval_response 协议
    if resume_input.get("approve") or resume_input.get("approved"):
        return "approved"
    return "denied"


def _project_approval_events(
    events: Sequence[Mapping[str, Any]],
    *,
    responses: Mapping[str, Mapping[str, Any]],
) -> list[dict[str, Any]]:
    approvals: list[dict[str, Any]] = []
    for request in events:
        event_type = str(request.get("EventType") or "")
        # 识别归一化后的 approval_request，以及未归一化的 canonical interaction.requested。
        if event_type not in {"approval_request", "interaction.requested"}:
            continue
        metadata = _event_metadata(request)
        # 归一化路径：interrupt_info 在 metadata；canonical 路径在
        # Content.runtime_event.request.detail。
        interrupt_info = metadata.get("interrupt_info")
        if not isinstance(interrupt_info, Mapping):
            # 尝试从 canonical event 的 Content.runtime_event 提取
            raw_content = request.get("Content")
            content = raw_content if isinstance(raw_content, Mapping) else {}
            runtime_event = content.get("runtime_event")
            if isinstance(runtime_event, Mapping):
                req = runtime_event.get("request") or {}
                if isinstance(req, Mapping):
                    detail = req.get("detail")
                    if isinstance(detail, Mapping):
                        # 从 detail.action_requests[0] 提取（HumanInTheLoopMiddleware 结构）
                        action_requests = detail.get("action_requests")
                        first_action = (
                            action_requests[0]
                            if isinstance(action_requests, list) and action_requests
                            else {}
                        )
                        if not isinstance(first_action, Mapping):
                            first_action = {}
                        interaction_id = runtime_event.get("interaction_id") or req.get("call_id")
                        interrupt_info = {
                            "approval_request_id": interaction_id,
                            "id": interaction_id,
                            "tool_name": detail.get("tool_name")
                            or first_action.get("name")
                            or req.get("kind"),
                            "arguments": detail.get("arguments")
                            or detail.get("args")
                            or first_action.get("args")
                            or first_action.get("arguments"),
                            "description": detail.get("description")
                            or first_action.get("description"),
                            "review_configs": detail.get("review_configs"),
                            "approval_message": detail.get("message")
                            or first_action.get("description"),
                        }
        if not isinstance(interrupt_info, Mapping):
            interrupt_info = {}
        request_id = str(
            interrupt_info.get("approval_request_id") or interrupt_info.get("id") or ""
        )
        response = responses.get(request_id)
        response_metadata = _event_metadata(response) if response is not None else {}
        resume_input = response_metadata.get("resume_input")
        if not isinstance(resume_input, Mapping):
            resume_input = {}
        status = _approval_status_from_resume(response, resume_input)
        # HumanInTheLoopMiddleware 的 interrupt_info 把 tool_name 嵌在
        # action_requests[0].name 里，runtime path 存的事件可能没有顶层 tool_name。
        # 这里统一提取，避免 Name fallback 成 "approval" 导致前端显示不对。
        action_requests = interrupt_info.get("action_requests")
        first_action = (
            action_requests[0] if isinstance(action_requests, list) and action_requests else {}
        )
        if not isinstance(first_action, Mapping):
            first_action = {}
        tool_name = interrupt_info.get("tool_name") or first_action.get("name") or "approval"
        entry: dict[str, Any] = {
            "SeqId": request.get("SeqId"),
            "Type": "approval",
            "Name": str(tool_name),
            "Status": status,
            "ApprovalRequestId": request_id or None,
        }
        if metadata.get("protocol") == "ag-ui":
            entry["Protocol"] = "ag-ui"
        # arguments/description 优先从顶层取（_get_interrupt_info/归一化已提取），
        # fallback 到 action_requests[0]（runtime path 存的原始 interrupt_info）。
        arguments = (
            interrupt_info.get("arguments")
            or interrupt_info.get("tool_args")
            or interrupt_info.get("args")
            or first_action.get("args")
            or first_action.get("arguments")
        )
        if arguments is not None:
            entry["Args"] = arguments
        description = interrupt_info.get("description") or first_action.get("description")
        if description:
            entry["Description"] = str(description)
        review_configs = interrupt_info.get("review_configs")
        if isinstance(review_configs, list) and review_configs:
            first_review = review_configs[0]
            if isinstance(first_review, Mapping):
                allowed = first_review.get("allowed_decisions")
                if isinstance(allowed, list) and allowed:
                    entry["AllowedDecisions"] = [str(d) for d in allowed]
        approval_level = interrupt_info.get("approval_level") or interrupt_info.get("risk_level")
        if approval_level:
            entry["ApprovalLevel"] = str(approval_level)
        approval_message = interrupt_info.get("approval_message") or interrupt_info.get("message")
        if approval_message:
            entry["ApprovalMessage"] = str(approval_message)
        approvals.append(entry)
    return approvals


def _approval_response_events(
    events: Sequence[Mapping[str, Any]],
) -> dict[str, Mapping[str, Any]]:
    responses: dict[str, Mapping[str, Any]] = {}
    for event in events:
        if event.get("EventType") != "approval_response":
            continue
        metadata = _event_metadata(event)
        resume_input = metadata.get("resume_input")
        if not isinstance(resume_input, Mapping):
            continue
        request_id = str(
            resume_input.get("approval_request_id")
            or resume_input.get("interrupt_id")
            or resume_input.get("id")
            or ""
        )
        if request_id:
            responses[request_id] = event
    return responses




def _agui_invocation_ids(events: Sequence[Mapping[str, Any]]) -> set[str]:
    """Locate AG-UI runs so history written before ``payload.protocol`` remains usable."""
    invocation_ids: set[str] = set()
    for event in events:
        if str(event.get("EventType") or "") != "run.started":
            continue
        if not _event_metadata(event).get("ksadk_runtime_event"):
            continue
        content = event.get("Content")
        payload = content.get("payload") if isinstance(content, Mapping) else None
        if isinstance(payload, Mapping) and payload.get("source") == "ag-ui":
            invocation_id = str(event.get("InvocationId") or "")
            if invocation_id:
                invocation_ids.add(invocation_id)
    return invocation_ids


_CANONICAL_EVENT_TYPE_MAP = {
    "run.started": "run.started",
    "run.completed": "run.completed",
    "run.failed": "run.failed",
    "run.canceled": "run.canceled",
    "run.interrupted": "run.interrupted",
    "item.started": "item.started",
    "item.updated": "item.updated",
    "item.completed": "item.completed",
    "interaction.requested": "approval.requested",
}


def _normalize_canonical_event(
    event: Mapping[str, Any],
    content: Mapping[str, Any],
    metadata: Mapping[str, Any],
) -> Mapping[str, Any]:
    """Project a canonical v2 SessionEvent into the legacy v1 wire shape."""
    runtime_event = content.get("runtime_event")
    if not isinstance(runtime_event, Mapping):
        return event
    event_type = str(runtime_event.get("event_type") or "")
    item_kind = str(runtime_event.get("item_kind") or "")
    raw_source = runtime_event.get("source") or {}
    source = raw_source if isinstance(raw_source, Mapping) else {}
    source_metadata = source.get("metadata")
    if isinstance(source_metadata, Mapping) and source_metadata.get(
        "conversation_visibility", source_metadata.get("visibility")
    ) in ("internal", "hidden"):
        return {**event, "EventType": "runtime.internal", "Content": {}}
    normalized = dict(event)
    normalized_metadata = dict(metadata)
    if event_type in {"run.completed", "run.failed", "run.canceled"}:
        normalized_metadata["runtime_parent_scope_id"] = runtime_event.get("parent_scope_id")

    if event_type == "run.started":
        source_metadata = source.get("metadata") if isinstance(source, Mapping) else None
        if isinstance(source_metadata, Mapping) and source_metadata.get("source") == "ag-ui":
            normalized["EventType"] = "user_message"
            normalized["Content"] = {"text": _input_text(source_metadata.get("input"))}
            normalized["Author"] = "user"
            normalized["Metadata"] = normalized_metadata
            return normalized
        normalized["EventType"] = "run.started"
        normalized["Content"] = {"status": runtime_event.get("status", "running")}
    elif event_type == "run.completed":
        normalized["EventType"] = "run.completed"
        normalized["Content"] = {"status": "completed"}
    elif event_type == "run.failed":
        normalized["EventType"] = "run.failed"
        error = runtime_event.get("error") or {}
        normalized["Content"] = {"status": "failed", "error": error.get("message", "")}
    elif event_type == "run.canceled":
        normalized["EventType"] = "run.canceled"
        normalized["Content"] = {"status": "canceled"}
    elif event_type == "run.interrupted":
        normalized["EventType"] = "run.interrupted"
        normalized["Content"] = {"status": "interrupted"}
    elif event_type == "item.started":
        if item_kind == "tool_call":
            initial = runtime_event.get("initial") or {}
            parts = initial.get("parts") if isinstance(initial, Mapping) else None
            part = parts[0] if isinstance(parts, list) and parts else {}
            call_id = part.get("call_id", "")
            name = part.get("name", "")
            args = part.get("arguments", {})
            if (not parts and source.get("framework") == "langgraph"
                    and isinstance(source_metadata, Mapping)):
                # Native LangGraph publishes the call ID and name at start;
                # the completed snapshot supplies the arguments for this row.
                call_id = source.get("native_item_id")
                name = source_metadata.get("tool_name")
            if not call_id or not name:
                # The completed snapshot will supply the stable identity.
                # A run-id fallback here would merge unrelated native tools.
                return event
            normalized["EventType"] = "tool_call"
            normalized["Content"] = {"call_id": call_id, "name": name, "args": args}
            normalized_metadata.update({"call_id": call_id, "tool_name": name, "tool_args": args})
        elif item_kind == "data" and source.get("protocol") == "a2ui":
            surface_id = str(source.get("metadata", {}).get("surface_id") or "")
            source_metadata = source.get("metadata")
            initial = runtime_event.get("initial") or {}
            parts = initial.get("parts") if isinstance(initial, Mapping) else []
            data: Any = {}
            for part in parts or []:
                if isinstance(part, Mapping) and part.get("content_type") == "data":
                    data = part.get("data")
                    break
            if (
                isinstance(data, list)
                and isinstance(source_metadata, Mapping)
                and source_metadata.get("operation_batch") is True
            ):
                normalized["Content"] = {
                    "surface_id": surface_id,
                    "a2ui_operations": data,
                    **({"interactionId": source_metadata["interaction_id"]}
                       if source_metadata.get("interaction_id") else {}),
                }
            elif isinstance(data, list):
                normalized["Content"] = {"surface_id": surface_id, "components": data}
            elif isinstance(data, Mapping):
                normalized["Content"] = data
            else:
                normalized["Content"] = {"surface_id": surface_id}
            normalized["EventType"] = "a2ui.surface.begin"
        else:
            return event
    elif event_type == "item.completed":
        if item_kind == "message":
            snapshot = runtime_event.get("snapshot")
            parts = snapshot.get("parts") if isinstance(snapshot, Mapping) else None
            if not isinstance(parts, list) or any(not isinstance(part, Mapping) for part in parts):
                return event
            texts = [part.get("text") for part in parts if part.get("content_type") == "text"]
            # Empty text/parts are authoritative; absent or non-text snapshots
            # retain their preceding compatibility behavior.
            if (parts and not texts) or any(not isinstance(text, str) for text in texts):
                return event
            text = "".join(texts)
            if isinstance(item_id := runtime_event.get("item_id"), str):
                normalized["_message_item_id"] = item_id
            normalized["EventType"] = "assistant_message"
            normalized["Content"] = {"role": "model", "parts": [{"text": text}]}
            normalized["Author"] = "assistant"
        elif item_kind == "tool_call":
            snapshot = runtime_event.get("snapshot") or {}
            parts = snapshot.get("parts") if isinstance(snapshot, Mapping) else None
            part = next((part for part in parts or [] if isinstance(part, Mapping)
                         and part.get("content_type") == "tool_call"), {})
            call_id = part.get("call_id", "")
            name = part.get("name", "")
            if not call_id or not name:
                return event
            args = part.get("arguments", {})
            normalized["EventType"] = "tool_call"
            normalized["Content"] = {"call_id": call_id, "name": name, "args": args}
            normalized_metadata.update({
                "call_id": call_id, "tool_name": name, "tool_args": args,
                "canonical_tool_call_snapshot": True,
            })
        elif item_kind == "tool_result":
            snapshot = runtime_event.get("snapshot") or {}
            parts = snapshot.get("parts") if isinstance(snapshot, Mapping) else None
            part = parts[0] if isinstance(parts, list) and parts else {}
            call_id = part.get("call_id", "")
            result = part.get("result", "")
            name = normalized_metadata.get("tool_name")
            if not name and isinstance(source_metadata, Mapping):
                name = source_metadata.get("tool_name")
            name = name if isinstance(name, str) else ""
            normalized["EventType"] = "tool_result"
            normalized["Content"] = {"call_id": call_id, "name": name, "result": result}
            normalized_metadata.update({
                "call_id": call_id, "tool_output": result,
                "tool_is_error": part.get("is_error") is True,
            })
            if name:
                normalized_metadata["tool_name"] = name
        elif item_kind == "data" and source.get("protocol") == "a2ui":
            source_metadata = source.get("metadata")
            if (
                isinstance(source_metadata, Mapping)
                and source_metadata.get("operation_batch") is True
            ):
                return event
            surface_id = str(source.get("metadata", {}).get("surface_id") or "")
            normalized["EventType"] = "a2ui.surface.end"
            normalized["Content"] = {"surface_id": surface_id}
        else:
            return event
    elif event_type == "item.updated":
        if item_kind in {"message", "reasoning"}:
            update = runtime_event.get("update") or {}
            text = update.get("text", "") if isinstance(update, Mapping) else ""
            item_id = runtime_event.get("item_id")
            if isinstance(item_id, str) and item_id:
                if item_kind == "message":
                    normalized["_message_item_id"] = item_id
                part_id = update.get("part_id") if isinstance(update, Mapping) else None
                if isinstance(part_id, str):
                    scope = str(runtime_event.get("scope_id") or "")
                    normalized["_stream_part"] = (scope, item_id, part_id)
                    normalized["_replace_part"] = runtime_event.get("op") == "replace"
            normalized["EventType"] = (
                "assistant_stream_delta" if item_kind == "message" else "reasoning"
            )
            normalized["Content"] = {"role": "model", "parts": [{"text": text}]}
        elif item_kind == "data" and source.get("protocol") == "a2ui":
            surface_id = str(source.get("metadata", {}).get("surface_id") or "")
            update = runtime_event.get("update") or {}
            update_data = update.get("data") if isinstance(update, Mapping) else None
            if isinstance(update_data, list):
                normalized["Content"] = {"surface_id": surface_id, "components": update_data}
            elif isinstance(update_data, Mapping):
                normalized["Content"] = update_data
            else:
                normalized["Content"] = {"surface_id": surface_id}
            normalized["EventType"] = "a2ui.surface.update"
        else:
            return event
    elif event_type == "interaction.requested":
        interaction_kind = str(runtime_event.get("interaction_kind") or "approval")
        request = runtime_event.get("request") or {}
        if not isinstance(request, Mapping):
            request = {}
        if interaction_kind == "approval":
            interaction_id = str(runtime_event.get("interaction_id") or "")
            call_id = str(request.get("call_id") or "")
            kind = str(request.get("kind") or "approval")
            detail = request.get("detail")
            if not isinstance(detail, Mapping):
                detail = {}
            # HumanInTheLoopMiddleware 的 detail 把 tool_name/arguments/description
            # 嵌在 action_requests[0] 里，detail 顶层没有，需要提取。
            action_requests = detail.get("action_requests")
            first_action = (
                action_requests[0] if isinstance(action_requests, list) and action_requests else {}
            )
            if not isinstance(first_action, Mapping):
                first_action = {}
            review_configs = detail.get("review_configs")
            normalized["EventType"] = "approval_request"
            normalized["Content"] = {"detail": detail}
            normalized_metadata["interrupt_info"] = {
                "approval_request_id": interaction_id or call_id,
                "id": interaction_id or call_id,
                "tool_name": detail.get("tool_name") or first_action.get("name") or kind,
                "arguments": detail.get("arguments")
                or detail.get("args")
                or first_action.get("args")
                or first_action.get("arguments"),
                "description": detail.get("description") or first_action.get("description"),
                "review_configs": review_configs if isinstance(review_configs, list) else None,
                "approval_level": detail.get("approval_level")
                or first_action.get("approval_level"),
                "approval_message": detail.get("message") or first_action.get("description"),
            }
            # Preserve ag-ui protocol tag from source metadata.
            source = runtime_event.get("source") or {}
            source_metadata = source.get("metadata") if isinstance(source, Mapping) else None
            if isinstance(source_metadata, Mapping) and source_metadata.get("protocol") == "ag-ui":
                normalized_metadata["protocol"] = "ag-ui"
        else:
            # structured_input: project as approval_request but with
            # structured input schema in detail.
            interaction_id = str(runtime_event.get("interaction_id") or "")
            normalized["EventType"] = "approval_request"
            normalized["Content"] = {"detail": request}
            normalized_metadata["interrupt_info"] = {
                "approval_request_id": interaction_id,
                "id": interaction_id,
                "tool_name": "structured_input",
                "arguments": None,
            }
    elif event_type == "interaction.resolved":
        interaction_kind = str(runtime_event.get("interaction_kind") or "")
        response = runtime_event.get("response") or {}
        if not isinstance(response, Mapping):
            response = {}
        response_type = str(response.get("response_type") or "")
        interaction_id = str(runtime_event.get("interaction_id") or "")
        if response_type == "approval":
            decision = str(response.get("decision") or "")
            normalized["EventType"] = "approval_response"
            normalized["Content"] = {"detail": response}
            normalized_metadata["resume_input"] = {
                "approval_request_id": interaction_id,
                "approve": decision in ("approved", "approve", True),
                "decision": decision,
            }
            source = runtime_event.get("source") or {}
            source_metadata = source.get("metadata") if isinstance(source, Mapping) else None
            if isinstance(source_metadata, Mapping) and source_metadata.get("protocol") == "ag-ui":
                normalized_metadata["protocol"] = "ag-ui"
        else:
            normalized["EventType"] = "approval_response"
            normalized["Content"] = {"detail": response}
            normalized_metadata["resume_input"] = {
                "approval_request_id": interaction_id,
                "approve": interaction_kind != "structured_input",
                "decision": "submitted" if interaction_kind == "structured_input" else "approved",
            }
    else:
        return event

    normalized["Metadata"] = normalized_metadata
    return normalized


def _normalize_runtime_event(
    event: Mapping[str, Any],
    *,
    agui_invocations: set[str],
) -> Mapping[str, Any]:
    metadata = _event_metadata(event)
    raw_content = event.get("Content")
    content = raw_content if isinstance(raw_content, Mapping) else {}
    interaction_event = normalize_interaction_history_envelope(event, content, metadata)
    if interaction_event is not None:
        return interaction_event
    runtime_event = content.get("runtime_event")
    is_canonical = metadata.get("ksadk_canonical_runtime_event") or (
        metadata.get("ksadk_session_event_envelope") is True
        and metadata.get("family") == "runtime"
        and isinstance(runtime_event, Mapping)
        and runtime_event.get("schema_version") == 2
    )
    if not metadata.get("ksadk_runtime_event") and not is_canonical:
        return event
    if is_canonical:
        return _normalize_canonical_event(event, content, metadata)
    payload = content.get("payload")
    payload = payload if isinstance(payload, Mapping) else {}
    event_type = str(event.get("EventType") or "")
    normalized = dict(event)
    normalized["Content"] = dict(payload)
    normalized_metadata = dict(metadata)

    if event_type == "run.started" and payload.get("source") == "ag-ui":
        normalized["EventType"] = "user_message"
        normalized["Content"] = {"text": _input_text(payload.get("input"))}
        normalized["Author"] = "user"
    elif event_type == "text.completed":
        normalized["EventType"] = "assistant_message"
    elif event_type == "text.delta":
        normalized["EventType"] = "assistant_stream_delta"
    elif event_type in {"reasoning.delta", "reasoning.completed"}:
        normalized["EventType"] = "reasoning"
    elif event_type == "tool.call.begin":
        normalized["EventType"] = "tool_call"
        normalized_metadata.update(
            {
                "call_id": payload.get("call_id"),
                "tool_name": payload.get("name"),
                "tool_args": payload.get("args"),
            }
        )
    elif event_type == "tool.call.end":
        normalized["EventType"] = "tool_result"
        normalized_metadata.update(
            {
                "call_id": payload.get("call_id"),
                "tool_name": payload.get("name"),
                "tool_output": payload.get("result", payload.get("error")),
            }
        )
    elif event_type == "approval.requested":
        detail = payload.get("detail")
        detail = detail if isinstance(detail, Mapping) else {}
        approval_request = detail.get("approval_requests")
        approval_request = approval_request if isinstance(approval_request, Mapping) else detail
        action_requests = approval_request.get("action_requests")
        action = (
            next(
                (item for item in action_requests if isinstance(item, Mapping)),
                {},
            )
            if isinstance(action_requests, list)
            else {}
        )
        normalized["EventType"] = "approval_request"
        normalized_metadata["interrupt_info"] = {
            "approval_request_id": payload.get("approval_id") or payload.get("call_id"),
            "id": payload.get("approval_id") or payload.get("call_id"),
            "tool_name": action.get("name")
            or approval_request.get("tool_name")
            or detail.get("tool_name")
            or payload.get("kind")
            or "approval",
            "arguments": action.get("args")
            or action.get("arguments")
            or approval_request.get("arguments")
            or approval_request.get("args")
            or detail.get("arguments")
            or detail.get("args"),
            "description": action.get("description")
            or approval_request.get("description")
            or detail.get("description"),
            "review_configs": approval_request.get("review_configs")
            or detail.get("review_configs"),
            "approval_level": action.get("approval_level")
            or approval_request.get("approval_level")
            or detail.get("approval_level")
            or payload.get("approval_level"),
            "approval_message": action.get("description")
            or approval_request.get("message")
            or detail.get("message")
            or payload.get("message"),
        }
        is_agui_approval = payload.get("protocol") == "ag-ui" or (
            str(event.get("InvocationId") or "") in agui_invocations
        )
        if is_agui_approval:
            normalized_metadata["protocol"] = "ag-ui"
    elif event_type == "approval.resolved":
        decision = payload.get("decision")
        normalized["EventType"] = "approval_response"
        normalized_metadata["resume_input"] = {
            "approval_request_id": payload.get("approval_id") or payload.get("call_id"),
            "approve": _approval_decision_is_approved(decision),
            "decision": decision,
        }
    normalized["Metadata"] = normalized_metadata
    return normalized


def _approval_decision_is_approved(decision: Any) -> bool:
    """Accept the historical AG-UI decision envelopes during transcript replay."""

    if decision is True:
        return True
    if isinstance(decision, Mapping):
        for key in ("approve", "approved"):
            if key in decision:
                return bool(decision[key])
        return _approval_decision_is_approved(decision.get("decision"))
    return isinstance(decision, str) and decision.strip().lower() in {"approve", "approved"}


def _input_text(value: Any) -> str:
    if isinstance(value, str):
        return value
    if isinstance(value, Mapping):
        if value.get("text") is not None:
            return str(value.get("text") or "")
        if value.get("content") is not None:
            return _input_text(value.get("content"))
    if isinstance(value, list):
        return "".join(_input_text(item) for item in value)
    return "" if value is None else str(value)


def _event_attachments(event: Mapping[str, Any]) -> list[dict[str, Any]]:
    metadata = _event_metadata(event)
    attachments: list[dict[str, Any]] = []
    seen: set[str] = set()
    for item in metadata.get("attachments") or []:
        if not isinstance(item, Mapping):
            continue
        file_uri = str(item.get("file_uri") or item.get("fileUri") or "")
        if not file_uri or file_uri in seen:
            continue
        mime = str(item.get("mime_type") or item.get("mimeType") or "")
        attachments.append(
            {
                "file_uri": file_uri,
                "name": str(item.get("display_name") or item.get("displayName") or ""),
                "mime": mime,
                "size": int(item.get("size_bytes") or item.get("sizeBytes") or 0),
                "is_image": mime.startswith("image/"),
                "url": "/agentengine/api/v1/AttachmentContent?FileUri=" + quote(file_uri, safe=""),
            }
        )
        seen.add(file_uri)
    return attachments
