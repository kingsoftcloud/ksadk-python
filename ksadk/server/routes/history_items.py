"""Exclusive keyset paging of immutable session events inside or across turns."""
from __future__ import annotations

import base64
import binascii
import json

from fastapi import HTTPException

from ksadk.sessions.base import SessionEventQuery
from ksadk.sessions.errors import HistoryReloadRequired
from ksadk.sessions.history_tool_refs import DeferredToolEvent, tool_facts, tool_ref

from .history_feedback import annotate_feedback
from .projection import _event_to_action_payload


def _next_cursor(
    epoch: str, snapshot: int, boundary: int, forward: bool, *, timeline: bool = False,
) -> str:
    # Epoch includes the session and its durable source (or process-local identity).
    # The route independently checks session ownership on every request.
    payload = json.dumps(
        [2 if timeline else 1, epoch, snapshot, boundary, forward], separators=(",", ":"),
    )
    return base64.urlsafe_b64encode(payload.encode()).decode()


def _position(request, epoch: str, newest_seq: int) -> tuple[int, int, bool]:
    if request.ItemCursor is not None:
        try:
            value = json.loads(base64.b64decode(request.ItemCursor, altchars=b"-_", validate=True))
            version, source, snapshot, boundary, forward = value
            expected_version = 2 if request.HistoryView == "timeline-v1" else 1
            if (type(version) is not int or version != expected_version or type(source) is not str
                    or type(snapshot) is not int or type(boundary) is not int
                    or type(forward) is not bool or not 0 < boundary <= snapshot):
                raise ValueError
        except (ValueError, TypeError, binascii.Error, RecursionError):
            raise HTTPException(status_code=422, detail="Invalid item cursor") from None
        if (source != epoch or snapshot > newest_seq
                or request.SnapshotSeqId not in (None, snapshot)):
            raise HistoryReloadRequired("Item cursor snapshot or history source changed")
        return snapshot, boundary, forward

    snapshot = newest_seq if request.SnapshotSeqId is None else request.SnapshotSeqId
    if snapshot > newest_seq:
        raise HistoryReloadRequired("Item snapshot is ahead of the current source")
    if request.AfterSeqId is not None:
        if request.AfterSeqId > snapshot:
            raise HistoryReloadRequired("Resume position is ahead of the snapshot")
        # When both bounds are provided the upper bound also fixes the page chain.
        if request.BeforeSeqId is not None:
            snapshot = min(snapshot, request.BeforeSeqId - 1)
        return snapshot, request.AfterSeqId, True
    return snapshot, min(request.BeforeSeqId or snapshot + 1, snapshot + 1), False


_PAGE_BYTES = 512 * 1024
_CHUNK_CHARACTERS = 32 * 1024
_REASONING_EVENTS = 2048


def supports_timeline(service, session_id: str) -> bool:
    supports = getattr(service, "supports_history_timeline", None)
    if callable(supports):
        return supports(session_id)
    return callable(getattr(service, "get_history_reasoning_events", None))


def _reasoning_anchor(event) -> bool:
    if event.event_type not in ("item.started", "item.completed"):
        return False
    content = event.content or {}
    envelope = content.get("session_event") or {}
    frame = content.get("runtime_event") or envelope.get("payload") or {}
    return frame.get("item_kind") == "reasoning"


def _text_part(part: dict) -> list:
    return [part["part_id"], part.get("text") if part.get("content_type") == "text" else None]


async def read_reasoning_page(request, service, snapshot: int) -> dict:
    anchor, after = request.ContentSeqId, request.ContentOffset or 0
    if after and not anchor <= after <= snapshot:
        raise HTTPException(status_code=422, detail="Invalid reasoning cursor")
    events = await service.get_history_reasoning_events(
        request.SessionId, anchor, after, snapshot, _REASONING_EVENTS + 1,
    )
    if not events:
        raise HistoryReloadRequired("Reasoning item unavailable in this snapshot")
    patches = []
    for _, kind, op, body in events[:_REASONING_EVENTS]:
        if kind != "item.updated":
            # A canonical snapshot replaces the entire ordered part set.
            parts = [_text_part(part) for part in body.get("parts", [])]
            patches.append({"Op": "snapshot", "Parts": parts})
            continue
        part_id, value = _text_part(body)
        if (op == "append" and isinstance(value, str) and patches
                and patches[-1]["Op"] == "append" and patches[-1]["Parts"][0][0] == part_id):
            patches[-1]["Parts"][0][1].append(value)
        else:
            append = op == "append" and isinstance(value, str)
            patches.append({"Op": "append" if append else "replace",
                            "Parts": [[part_id, [value] if append else value]]})
    for patch in patches:
        if patch["Op"] == "append":
            patch["Parts"][0][1] = "".join(patch["Parts"][0][1])
    return {"ContentSeqId": anchor, "ContentPart": "reasoning", "ReasoningPatches": patches,
            "NextReasoningAfterSeqId": events[_REASONING_EVENTS - 1][0]
            if len(events) > _REASONING_EVENTS else None}


def _wire_bytes(value: dict) -> int:
    return len(json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode())


async def read_item_page(request, service, epoch, newest_seq, tenant_id):
    from ksadk.kernel.bootstrap import get_agent_kernel_runtime
    from ksadk.kernel.history_projection import item_inbox_chunks, item_input_annotations

    snapshot, boundary, forward = _position(request, epoch, newest_seq)
    timeline = request.HistoryView == "timeline-v1"
    common = {
        "SessionId": request.SessionId, "HistoryView": request.HistoryView,
        "SnapshotSeqId": snapshot, "HistoryEpoch": epoch, "DataSource": "runtime",
        "CursorSource": "runtime", "CursorCompatibleWithRuntime": True, "Degraded": False,
        "SessionContractVersion": 2,
    }
    if request.ContentSeqId is not None:
        if request.ContentPart == "reasoning":
            return {**common, **await read_reasoning_page(request, service, snapshot)}
        if request.ContentPart == "inbox":
            seq = request.ContentSeqId
            manifest = await service.get_history_item_manifest_window(SessionEventQuery(
                session_ids=[request.SessionId], after_seq_id=seq - 1, before_seq_id=seq + 1,
                from_start=True, order_by_seq=True, limit=1,
            ), byte_limit=_PAGE_BYTES)
            chunks = await item_inbox_chunks(
                [_event_to_action_payload(event) for event, deferred in manifest if not deferred],
                runtime=get_agent_kernel_runtime(), session_id=request.SessionId,
                tenant_id=tenant_id,
                offset=request.ContentOffset or 0, limit=_CHUNK_CHARACTERS,
            )
            chunk = chunks.get(seq)
        else:
            chunk = await service.get_history_item_content(
                request.SessionId, request.ContentSeqId, request.ContentOffset or 0,
                _CHUNK_CHARACTERS,
            )
        if chunk is None:
            raise HistoryReloadRequired("History item unavailable in this snapshot")
        content, next_offset = chunk
        if not content:
            raise HTTPException(status_code=422, detail="Content offset outside item")
        return {**common, "ContentSeqId": request.ContentSeqId, "ContentChunk": content,
                "NextContentOffset": next_offset,
                **({"ContentPart": request.ContentPart} if request.ContentPart else {})}
    before = snapshot + 1 if forward else boundary
    query = SessionEventQuery(
        session_ids=[request.SessionId], after_seq_id=boundary if forward else None,
        before_seq_id=before, limit=request.Limit, order_by_seq=True, from_start=forward,
        history_timeline=timeline, history_snapshot_seq_id=snapshot,
    )
    manifest = await service.get_history_item_manifest_window(query, byte_limit=_PAGE_BYTES)
    candidates = []
    for event, deferred in manifest:
        header = {
            "EventId": event.id, "SessionId": event.session_id, "SeqId": event.seq_id,
            "Author": event.author, "Timestamp": event.timestamp, "EventType": event.event_type,
            "InvocationId": event.invocation_id,
        }
        reasoning_ref = timeline and _reasoning_anchor(event)
        payload = header if deferred or reasoning_ref else _event_to_action_payload(event)
        # Legacy display text can duplicate a canonical field. Size the actual wire
        # representation, keeping headroom for a verified inbox annotation.
        if not deferred and _wire_bytes(payload) > _PAGE_BYTES - 16 * 1024:
            deferred = True
            payload = header
        item = {
            "ItemId": event.id, "InvocationId": payload.get("InvocationId"),
            "SeqId": event.seq_id, "EventType": payload["EventType"], "Event": payload,
        }
        if reasoning_ref:
            item["ReasoningRef"] = {"SeqId": event.seq_id}
        elif deferred:
            item["ContentRef"] = {"SeqId": event.seq_id}
            ref = (event.tool_ref if isinstance(event, DeferredToolEvent) else
                   tool_ref(event.event_type, tool_facts(event.event_type, event.content, event.metadata)))
            if ref:
                item["ToolRef"] = ref
        candidates.append(item)
    await annotate_feedback([item["Event"] for item in candidates], service, request.SessionId, snapshot)
    annotations = await item_input_annotations(
        [item["Event"] for item in candidates], runtime=get_agent_kernel_runtime(),
        session_id=request.SessionId, tenant_id=tenant_id,
    )
    items = []
    used = 0
    for item in candidates if forward else reversed(candidates):
        item.update(annotations.get(item["SeqId"], {}))
        size = _wire_bytes(item) + 1
        if items and used + size > _PAGE_BYTES:
            break
        items.append(item)
        used += size
    if not forward:
        items.reverse()
    next_cursor = None
    if items:
        edge = items[-1]["SeqId"] if forward else items[0]["SeqId"]
        if timeline:
            more = await service.has_history_timeline_events(request.SessionId, edge)
        else:
            more = await service.has_events(
                request.SessionId, after_seq_id=edge if forward else None,
                before_seq_id=snapshot + 1 if forward else edge,
            )
        if more:
            next_cursor = _next_cursor(epoch, snapshot, edge, forward, timeline=timeline)
    latest = items[-1]["SeqId"] if items else (boundary if forward else 0)
    if timeline and request.ItemCursor is None and request.BeforeSeqId is None:
        latest = snapshot
    return {
        **common, "Items": items,
        "NextItemCursor": next_cursor, "HasMore": next_cursor is not None,
        "LatestSeqId": latest,
    }
