# -*- coding: utf-8 -*-
"""RunAgent / Responses 入口的 kernel 路径（Kernel Task 8 Step 3-5）。

只在 ``kernel_route_active()`` 时启用（灰度 opt-in）；旧 HTTP 行为保持兼容：
- accepted -> 202、duplicate -> 200、rejected -> 400、unsupported -> 409、
  queue_full -> 429、persistence_uncertain -> 503（RECEIPT_HTTP_STATUS）。
- 旧响应 shape 不变；非流式在 receipt accepted 后才开始消费 stream。
- SSE 的 reconnect cursor 源自同一 Session seq（SessionEventSubscription）。
"""

from __future__ import annotations

import json
import logging
from typing import Any

from fastapi.responses import JSONResponse, StreamingResponse

from ksadk.conversations.runtime_observability import _responses_usage_payload
from ksadk.events.canonical import UsageReported
from ksadk.events.usage import apply_usage_report
from ksadk.kernel import ingress
from ksadk.kernel.approval_presentation import responses_approval_fields
from ksadk.kernel.contracts import AgentControlReceipt
from ksadk.runtime_context import PlatformIdentityContext
from ksadk.sessions.invocation_identity import identity_owner_payload

logger = logging.getLogger(__name__)


def _envelope_text(payload: dict[str, Any]) -> str:
    return str(payload.get("delta") or payload.get("text") or "")


async def _kernel_submit(
    *,
    mapper: str,
    session_id: str,
    idempotency_key: str,
    content: Any,
    correlation_ref: str | None,
    source_kind: str,
    runtime_options: dict[str, Any] | None = None,
    invocation_identity: PlatformIdentityContext | None = None,
    explicit_user_id: str | None = None,
    launch_context=None,
) -> tuple[AgentControlReceipt, ingress.TrustedRuntimeContext]:
    trusted = ingress.trusted_context(
        source_kind=source_kind,
        source_ref=idempotency_key,
        session_id=session_id,
        # A foreground compatibility request admits a mutation and then reads
        # the same session's canonical stream.  It remains session-bound, but
        # needs explicit authority for both operations.
        operations=("enqueue", "subscribe_events"),
        launch_context=launch_context,
    )
    correlation_kwarg = {
        "map_run_request": "invocation_id",
        "map_responses_request": "response_id",
        "map_agui_request": "run_id",
        "map_a2a_task": "task_id",
        "map_studio_request": "run_id",
    }[mapper]
    command = getattr(ingress, mapper)(
        trusted=trusted,
        session_id=session_id,
        idempotency_key=idempotency_key,
        content=content,
        **({correlation_kwarg: correlation_ref} if correlation_ref else {}),
        **({"runtime_options": runtime_options} if runtime_options else {}),
    )
    owner = identity_owner_payload(invocation_identity)
    if owner:
        command = command.model_copy(
            update={"payload": {**dict(command.payload), "invocation_identity": owner}}
        )
    elif explicit_user_id:
        from ksadk.kernel.contracts import TRACE_USER_ID_KEY

        # Only the admitted request field can supply the trace hint. The
        # worker still resolves the owner independently from the session.
        command = command.model_copy(
            update={"payload": {**dict(command.payload), TRACE_USER_ID_KEY: explicit_user_id}}
        )
    receipt = await ingress.submit_command(command, permit=trusted.permit)
    return receipt, trusted


def _kernel_error_response(receipt: AgentControlReceipt) -> JSONResponse:
    return JSONResponse(
        status_code=ingress.receipt_http_status(receipt),
        content={
            "error": ingress.receipt_error_payload(receipt),
        },
        headers=ingress.receipt_response_headers(receipt),
    )


def _sse_chunk(payload: dict[str, Any], *, event: str | None, seq: int) -> str:
    prefix = f"event: {event}\n" if event else ""
    return f"id: {seq}\n{prefix}data: {json.dumps(payload, ensure_ascii=False)}\n\n"


def _is_approval(kind: str, payload: dict[str, Any]) -> bool:
    return kind == "response.output_item.done" and (
        payload.get("item") or {}
    ).get("type") == "mcp_approval_request"


def kernel_stream_response(
    *,
    receipt: AgentControlReceipt,
    trusted: ingress.TrustedRuntimeContext,
    session_id: str,
    response_id: str | None = None,
) -> StreamingResponse:
    """Use the admitted command to identify the Run in the Session log."""

    async def generator():
        async for seq, projected in ingress.subscribe_projected(
            session_id,
            trusted=trusted,
            projector=_new_responses_projector(receipt=receipt, response_id=response_id),
        ):
            if projected is None:
                continue
            kind, payload = projected
            approval = _is_approval(kind, payload)
            if response_id and approval:
                payload = {**payload, "response_id": response_id}
            yield _sse_chunk(payload, event=kind, seq=seq)
            if kind == "interaction.requested" or approval:
                yield _sse_chunk(
                    {"type": "response.incomplete"},
                    event="response.incomplete",
                    seq=seq,
                )
                return
            # A foreground response stream is scoped to one admitted run.
            # SessionEventStore subscriptions are deliberately long-lived for
            # replay/SSE clients, so do not leave this HTTP response open after
            # the terminal fact has been projected.
            if kind in {
                "response.completed", "response.failed", "response.canceled", "response.incomplete",
            }:
                return

    return StreamingResponse(
        generator(), media_type="text/event-stream",
        headers=ingress.receipt_response_headers(receipt),
    )


def _responses_projector(envelope: Any) -> tuple[str, dict[str, Any]] | None:
    """Session envelope -> 旧 Responses SSE shape（cursor 仍用 envelope.seq）。"""

    payload = envelope.payload or {}
    event_type = envelope.event_type
    if event_type.startswith("mcp.authorization."):
        return event_type, {"event_type": event_type, "family": "control",
            "session_id": envelope.session_id, "run_id": envelope.run_id,
            "seq": envelope.seq, "payload": payload}
    if event_type == "interaction.requested":
        # Runtime facts precede the authoritative Kernel interaction record.
        # Projecting them as approvals closes the foreground stream before
        # the durable request schema and submission identity become available.
        if getattr(envelope, "family", None) == "runtime":
            return None
        request = payload.get("request") or {}
        if (payload.get("kind") or request.get("kind")) == "structured_input":
            return "interaction.requested", {
                "event_type": "interaction.requested",
                "family": "interaction",
                "session_id": str(
                    getattr(envelope, "session_id", "") or payload.get("session_id") or ""
                ),
                "run_id": str(getattr(envelope, "run_id", "") or payload.get("run_id") or ""),
                "seq": getattr(envelope, "seq", 0),
                "payload": payload,
            }
        presentation = request.get("presentation") or {}
        return "response.output_item.done", {
            "type": "response.output_item.done",
            "item": {
                "id": str(payload.get("interaction_id") or ""),
                "type": "mcp_approval_request",
                **({"run_id": envelope.run_id} if getattr(envelope, "run_id", None) else {}),
                "name": str(presentation.get("title") or payload.get("kind") or "approval"),
                **responses_approval_fields(presentation.get("description")),
            },
        }
    if event_type == "run.completed":
        text = str(payload.get("output_text") or "")
        return "response.completed", {
            "type": "response.completed",
            "output_text": text,
            "delta": text,
        }
    if event_type == "run.failed":
        return "response.failed", {
            "type": "response.failed",
            "error": payload.get("error") or {"code": "runtime_failed"},
        }
    if event_type == "run.interrupted":
        if payload.get("interaction_id"):
            return None  # The durable interaction owns this temporary wait.
        return "response.incomplete", {
            "type": "response.incomplete",
            "incomplete_details": {"reason": "interrupted"},
        }
    if event_type in {"run.canceled", "run.cancelled"}:
        return "response.canceled", {
            "type": "response.canceled",
            "reason": payload.get("reason") or event_type,
        }
    text = _envelope_text(payload)
    if text:
        return "response.output_text.delta", {
            "type": "response.output_text.delta",
            "delta": text,
        }
    return None


class _ResponseText:
    """Resolve canonical output references without mixing sibling scopes."""

    def __init__(self):
        self.items: dict[tuple[str, str, str], dict[str | int, str]] = {}
        self.seen: set[tuple[str, str]] = set()
        self.closed: set[tuple[str, str, str]] = set()
        self.private: set[tuple[str, str, str]] = set()

    @staticmethod
    def _key(run_id: str, value: dict[str, Any]) -> tuple[str, str, str]:
        return run_id, str(value.get("scope_id") or ""), str(value.get("item_id") or "")

    def apply(self, run_id: str, kind: str, payload: dict[str, Any]) -> None:
        item_id = payload.get("item_id")
        if not item_id:
            return
        key = self._key(run_id, payload)
        if key in self.closed or key in self.private:
            return
        metadata = (payload.get("source") or {}).get("metadata") or {}
        visibility = metadata.get("conversation_visibility", metadata.get("visibility"))
        if (
            visibility in ("hidden", "internal")
            or payload.get("item_kind") not in (None, "message", "artifact")
            or metadata.get("native_item_kind") == "userMessage"
        ):
            self.private.add(key)
            self.items.pop(key, None)
            return
        event_id = payload.get("event_id")
        if event_id:
            source = (run_id, str(event_id))
            if source in self.seen:
                return
            self.seen.add(source)
        if kind == "item.started" and key in self.items:
            return
        if kind == "item.updated":
            update = payload.get("update") or {}
            text = update.get("text")
            if not isinstance(text, str):
                return
            part = update.get("part_id") or 0
            parts = self.items.setdefault(key, {})
            parts[part] = text if payload.get("op") == "replace" else parts.get(part, "") + text
            return
        if kind == "item.completed":
            self.closed.add(key)
            if payload.get("snapshot") is None:
                return
        snapshot = payload.get("initial" if kind == "item.started" else "snapshot") or {}
        parts = snapshot.get("parts") or []
        # Older snapshots have no part IDs. Integer positions cannot collide
        # with canonical string IDs, and retain every part in source order.
        self.items[key] = {
            part.get("part_id") or index: part["text"]
            for index, part in enumerate(parts)
            if isinstance(part, dict) and isinstance(part.get("text"), str)
        }

    def resolve(self, run_id: str, ref: dict[str, Any]) -> str:
        parts = self.items.get(self._key(run_id, ref), {})
        if ref.get("part_id") is None:
            return "".join(parts.values())
        # Older single-part snapshots omitted part_id even on a named ref.
        return parts.get(str(ref["part_id"]), parts.get(0, "") if len(parts) == 1 else "")

    def output(self, run_id: str, payload: dict[str, Any]) -> str:
        refs = [ref for ref in payload.get("output_refs") or [] if isinstance(ref, dict)]
        text = "".join(self.resolve(run_id, ref) for ref in refs)
        if text or any(self._key(run_id, ref) in self.private for ref in refs):
            return text
        return str(payload.get("output_text") or "")


def _new_responses_projector(
    *, receipt: AgentControlReceipt | None = None, response_id: str | None = None,
):
    """Create a session-scoped canonical RuntimeEvent -> Responses projector.

    ``run.completed.output_refs`` deliberately point at canonical items instead
    of duplicating answer text.  A projector therefore keeps only the small
    item snapshot needed for this one HTTP/SSE response and resolves those
    refs when the terminal fact arrives.
    """

    item_text = _ResponseText()
    run_usage: dict[str, dict[str, int]] = {}
    seen_usage: set[str] = set()
    command_id = str(receipt.command_id) if receipt else None
    target_run = receipt.run_id if receipt else None

    def project(envelope: Any) -> tuple[str, dict[str, Any]] | None:
        nonlocal target_run
        payload = envelope.payload or {}
        event_type = envelope.event_type
        if command_id:
            if event_type == "control.run_transition" and envelope.causation_id == command_id:
                target_run = envelope.run_id
            if not target_run or envelope.run_id != target_run:
                return None
            if event_type == "control.run_transition" and payload.get("state") == "interrupted":
                # A pending start can be interrupted before a runtime exists.
                return "response.canceled", {
                    "type": "response.canceled",
                    "reason": "run.interrupted",
                }
        if event_type.startswith("run.") and payload.get("parent_scope_id"):
            return None
        run_id = str(getattr(envelope, "run_id", None) or payload.get("run_id") or "")
        if payload.get("run_id") and payload["run_id"] != run_id:
            return None
        if event_type == "usage.reported":
            report = UsageReported.model_validate(payload)
            if (
                report.event_id not in seen_usage
                and not report.parent_scope_id
                and not report.source.metadata.get("parent_run_id")
            ):
                seen_usage.add(report.event_id)
                run_usage[report.run_id] = apply_usage_report(
                    run_usage.get(report.run_id, {}), report
                )
            return None
        if event_type in {
            "item.started", "item.updated", "item.snapshot_replaced", "item.completed",
        }:
            item_text.apply(run_id, event_type, payload)
            return None
        if event_type == "run.completed":
            projected_payload = dict(payload)
            projected_payload["output_text"] = item_text.output(run_id, payload)
            kind, result = _responses_projector(
                type("Envelope", (), {"event_type": event_type, "payload": projected_payload})()
            )
            if usage := _responses_usage_payload(run_usage.get(str(payload.get("run_id") or ""))):
                result["usage"] = usage
            if target_run:
                result["kernel_run_id"] = target_run
                result["id"] = response_id or target_run
                result["session_id"] = envelope.session_id
            return kind, result
        return _responses_projector(envelope)

    return project


async def kernel_conversation_turn(
    *,
    receipt: AgentControlReceipt,
    trusted: ingress.TrustedRuntimeContext,
    session_id: str,
    build_payload,
):
    """非流式 kernel 路径：receipt accepted 后订阅聚合 output_text。"""

    if receipt.status not in ("accepted", "duplicate"):
        return _kernel_error_response(receipt)
    output_text = ""
    usage = None
    kernel_run_id = None
    async for _seq, projected in ingress.subscribe_projected(
        session_id,
        trusted=trusted,
        projector=_new_responses_projector(receipt=receipt),
    ):
        if not projected:
            continue
        kind, frame = projected
        if kind in {"interaction.requested", "response.incomplete"} or _is_approval(kind, frame):
            # The caller needs this identity before it can make the decision.
            payload = build_payload(output_text, usage)
            data = payload.get("Data", payload)
            data["status"] = "incomplete"
            data["incomplete_details"] = frame.get("incomplete_details") or {
                "reason": "interaction_required"
            }
            if kind == "interaction.requested":
                data["interaction"] = frame["payload"]
            elif _is_approval(kind, frame):
                items = data.get("output") or []
                data["output"] = [
                    item for item in items if output_text or item.get("type") != "message"
                ] + [frame["item"]]
            return JSONResponse(
                status_code=ingress.receipt_http_status(receipt), content=payload,
                headers=ingress.receipt_response_headers(receipt),
            )
        if kind == "response.completed":
            output_text = str(frame.get("output_text") or output_text)
            usage = frame.get("usage")
            kernel_run_id = frame.get("kernel_run_id")
            break
        if kind in {"response.failed", "response.canceled"}:
            return JSONResponse(status_code=502, content={"error": frame})
        output_text += str(frame.get("delta") or "")
    payload = build_payload(output_text, usage)
    data = payload.get("Data", payload)
    if kernel_run_id:
        data["kernel_run_id"] = kernel_run_id
    return JSONResponse(
        status_code=ingress.receipt_http_status(receipt),
        content=payload,
        headers=ingress.receipt_response_headers(receipt),
    )


__all__ = [
    "kernel_conversation_turn",
    "kernel_stream_response",
]
