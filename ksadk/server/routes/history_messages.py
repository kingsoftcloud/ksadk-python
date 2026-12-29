"""Wire envelope for default message pages. Item cursors use a separate protocol."""

from urllib.parse import quote


def message_page(
    request, page, *, epoch, is_live, snapshot_seq, latest_seq_id, has_more, next_cursor
):
    """Carry the validated agent and any live history epoch into inline downloads."""
    if request.IncludeAttachments:
        for msg in page:
            for att in msg.get("Attachments", []):
                if not att["file_uri"].startswith("ae-history://"):
                    continue
                if request.AgentId:
                    att["url"] += "&AgentId=" + quote(request.AgentId, safe="")
                if is_live:
                    att["url"] += "&HistoryEpoch=" + quote(epoch, safe="")
    return {
        "SessionId": request.SessionId,
        "Messages": page,
        "AttachmentProjectionVersion": 1,
        "LatestSeqId": latest_seq_id,
        "HasMore": has_more,
        "NextCursor": next_cursor,
        "DataSource": "runtime",
        "CursorSource": "runtime",
        "HistoryEpoch": epoch,
        "SnapshotSeqId": snapshot_seq,
        "PersistenceDegraded": is_live,
        "Degraded": False,
        "CursorCompatibleWithRuntime": True,
        "SessionContractVersion": 2,
    }
