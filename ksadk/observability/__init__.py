"""Local observability exports and trajectory projections."""

from ksadk.observability.session_log import (
    SESSION_LOG_SCHEMA,
    SessionLogError,
    SessionLogResult,
    export_session_log,
    verify_session_log,
)
# The trajectory projector loads Studio. Keep the evidence exporter usable in SDK workers.
def __getattr__(name: str):
    if name in {"PROJECTION_VERSION", "encode_sse", "project_trajectory_event"}:
        from ksadk.observability import trajectory

        return getattr(trajectory, name)
    raise AttributeError(name)


__all__ = [
    "SESSION_LOG_SCHEMA",
    "PROJECTION_VERSION",
    "SessionLogError",
    "SessionLogResult",
    "export_session_log",
    "encode_sse",
    "project_trajectory_event",
    "verify_session_log",
]
