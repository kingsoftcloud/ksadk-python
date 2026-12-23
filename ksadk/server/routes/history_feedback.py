"""Correlate a trailing partial turn without loading its potentially large snapshots."""
from __future__ import annotations

from ksadk.kernel.feedback import feedback_candidates, feedback_rows
from ksadk.sessions.base import SessionEventQuery

from .projection import _event_to_action_payload


async def annotate_feedback(rows: list[dict], service, session_id: str, snapshot: int) -> None:
    answers, finished = feedback_candidates(rows, session_id)
    if not answers:
        return
    # The worker serializes runs. Only the trailing open turn can have its
    # terminal beyond this page. Never look past the pinned session snapshot.
    run, seq = max(answers, key=lambda pair: pair[1])
    terminals = []
    if run not in finished and snapshot and seq < snapshot:
        extra = await service.query_events(SessionEventQuery(
            session_ids=[session_id], invocation_id=run, event_types=["run.completed"],
            after_seq_id=seq, before_seq_id=snapshot + 1, limit=1, order_by_seq=True, from_start=True,
        ))
        terminals = [_event_to_action_payload(event) for event in extra
                     if event.session_id == session_id and event.invocation_id == run and event.seq_id <= snapshot]
    for item, annotated in zip(rows, feedback_rows([*rows, *terminals], session_id)):
        if annotated is not item:
            item["Metadata"] = annotated["Metadata"]
