"""Scope storage-side filtering to reads used to prepare model input."""

from contextvars import ContextVar

from ksadk.sessions.base import BaseSessionService, SessionEvent

READING_MODEL_HISTORY: ContextVar[bool] = ContextVar("ksadk_reading_model_history", default=False)


async def read_model_history(
    service: BaseSessionService, session_id: str, *, after_seq_id: int | None = None,
) -> list[SessionEvent]:
    """Use the normal session backend and failover policy, including on suffix reads."""
    token = READING_MODEL_HISTORY.set(True)
    try:
        if after_seq_id is None:
            return await service.get_events(session_id)
        return await service.get_events(session_id, after_seq_id=after_seq_id)
    finally:
        READING_MODEL_HISTORY.reset(token)
