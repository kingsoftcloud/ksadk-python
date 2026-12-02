"""Exclusive keyset paging of immutable session events inside or across turns."""
from __future__ import annotations

import base64
import binascii
import json

from fastapi import HTTPException

from ksadk.sessions.base import SessionEventQuery
from ksadk.sessions.errors import HistoryReloadRequired
from ksadk.sessions.history_tool_refs import DeferredToolEvent, tool_facts, tool_ref

from .projection import _event_to_action_payload


def _next_cursor(epoch: str, snapshot: int, boundary: int, forward: bool) -> str:
    # Epoch includes the session and its durable source (or process-local identity).
    # The route independently checks session ownership on every request.
    payload = json.dumps([1, epoch, snapshot, boundary, forward], separators=(",", ":"))
    return base64.urlsafe_b64encode(payload.encode()).decode()


def _position(request, epoch: str, newest_seq: int) -> tuple[int, int, bool]:
    if request.ItemCursor is not None:
        try:
            value = json.loads(base64.b64decode(request.ItemCursor, altchars=b"-_", validate=True))
            version, source, snapshot, boundary, forward = value
            if (type(version) is not int or version != 1 or type(source) is not str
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


def _wire_bytes(value: dict) -> int:
    return len(json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode())


async def read_item_page(request, service, epoch, newest_seq, tenant_id):
    from ksadk.kernel.bootstrap import get_agent_kernel_runtime
    from ksadk.kernel.history_projection import item_inbox_chunks, item_input_annotations

    snapshot, boundary, forward = _position(request, epoch, newest_seq)
    common = {
        "SessionId": request.SessionId, "HistoryView": "items-v1",
        "SnapshotSeqId": snapshot, "HistoryEpoch": epoch, "DataSource": "runtime",
        "CursorSource": "runtime", "CursorCompatibleWithRuntime": True, "Degraded": False,
        "SessionContractVersion": 2,
    }
    if request.ContentSeqId is not None:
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
    )
    manifest = await service.get_history_item_manifest_window(query, byte_limit=_PAGE_BYTES)
    candidates = []
    for event, deferred in manifest:
        header = {
            "EventId": event.id, "SessionId": event.session_id, "SeqId": event.seq_id,
            "Author": event.author, "Timestamp": event.timestamp, "EventType": event.event_type,
            "InvocationId": event.invocation_id,
        }
        payload = header if deferred else _event_to_action_payload(event)
        # Legacy display text can duplicate a canonical field. Size the actual wire
        # representation, keeping headroom for a verified inbox annotation.
        if not deferred and _wire_bytes(payload) > _PAGE_BYTES - 16 * 1024:
            deferred = True
            payload = header
        item = {
            "ItemId": event.id, "InvocationId": payload.get("InvocationId"),
            "SeqId": event.seq_id, "EventType": payload["EventType"], "Event": payload,
        }
        if deferred:
            item["ContentRef"] = {"SeqId": event.seq_id}
            ref = (event.tool_ref if isinstance(event, DeferredToolEvent) else
                   tool_ref(event.event_type, tool_facts(event.event_type, event.content, event.metadata)))
            if ref:
                item["ToolRef"] = ref
        candidates.append(item)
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
        more = await service.has_events(
            request.SessionId, after_seq_id=edge if forward else None,
            before_seq_id=snapshot + 1 if forward else edge,
        )
        if more:
            next_cursor = _next_cursor(epoch, snapshot, edge, forward)
    return {
        **common, "Items": items,
        "NextItemCursor": next_cursor, "HasMore": next_cursor is not None,
        "LatestSeqId": items[-1]["SeqId"] if items else (boundary if forward else 0),
    }
