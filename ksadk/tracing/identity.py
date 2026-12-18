"""Business identities for spans only. Never use these values to open a session."""

from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
from typing import TYPE_CHECKING, Any, Iterator, NamedTuple

from ksadk.runtime_context import (
    PlatformIdentityContext,
    PlatformInvocationContext,
    get_current_invocation_context,
)

if TYPE_CHECKING:
    from ksadk.runtime.adapter import StartRequest

USER_ATTRIBUTES = ("ksadk.user_id", "user.id", "langfuse.user.id")
# Only for persisted owners written before we recorded the source. A new
# request can legitimately use any of these strings as its business user.
_LEGACY_STORAGE_DEFAULTS = {
    "user",
    "ksadk_user",
    "agent-kernel",
    "agui-user",
    "local-user",
    "draft-user",
    "local",
    "unknown",
}


class TraceIdentity(NamedTuple):
    session_id: str
    user_id: str


def business_user_id(identity: PlatformIdentityContext | None, user_id: object = "") -> str:
    """A verified principal is authoritative, including when it is not a user."""
    if identity is not None and not identity.is_empty:
        if not identity.is_complete or identity.subject_type != "user":
            return ""
        return identity.subject_id.strip()
    return user_id.strip() if isinstance(user_id, str) else ""


def legacy_session_user_id(
    owner: str, account_id: str | None = None, *, tenant_id: str | None = None
) -> str:
    """Best effort only when the original request is unavailable."""
    value = business_user_id(None, owner)
    if (
        value in _LEGACY_STORAGE_DEFAULTS
        or value in (account_id, tenant_id)
        or value.startswith(("aeu_", "aei_"))
    ):
        return ""
    return value


def invocation_user_id(invocation: PlatformInvocationContext) -> str:
    if not invocation.identity.is_empty:
        return business_user_id(invocation.identity)
    if invocation.trace_user_id is not None:
        return invocation.trace_user_id
    return legacy_session_user_id(invocation.user_id, invocation.account_id)


def runtime_user_id(
    request: StartRequest | None, invocation: PlatformInvocationContext | None
) -> str:
    """Keep a verified principal authoritative over any telemetry projection."""
    if invocation is not None and not invocation.identity.is_empty:
        return invocation_user_id(invocation)
    if request is not None:
        if request.trace_user_id is not None:
            return request.trace_user_id
        return business_user_id(None, request.user_id)
    return invocation_user_id(invocation) if invocation is not None else ""


# A Studio PluginHost call crosses a provider interface that only accepts the
# storage user. Keep the marker out of public request metadata and limit it to
# the originating turn, even if the plugin starts another agent.
_storage_only_turn: ContextVar[tuple[str, str, str] | None] = ContextVar(
    "ksadk_storage_only_turn", default=None
)


@contextmanager
def storage_only_turn(session_id: str, invocation_id: str, owner: str) -> Iterator[None]:
    token = _storage_only_turn.set((session_id, invocation_id, owner))
    try:
        yield
    finally:
        _storage_only_turn.reset(token)


def is_storage_only_turn(session_id: str | None, invocation_id: str | None, owner: str) -> bool:
    return _storage_only_turn.get() == (session_id, invocation_id, owner)


# A bare RuntimeAdapter start has no platform context. Keep the trace projection
# separate so adding observability cannot change native session bindings or auth.
_runtime_identity: ContextVar[tuple[PlatformInvocationContext | None, TraceIdentity] | None] = (
    ContextVar("ksadk_runtime_trace_identity", default=None)
)


@contextmanager
def runtime_trace_scope(session_id: str, user_id: str) -> Iterator[None]:
    token = _runtime_identity.set(
        (get_current_invocation_context(), TraceIdentity(session_id, user_id))
    )
    try:
        yield
    finally:
        _runtime_identity.reset(token)


def current_trace_identity() -> TraceIdentity | None:
    invocation = get_current_invocation_context()
    runtime = _runtime_identity.get()
    if runtime is not None and runtime[0] is invocation:
        return runtime[1]
    if invocation is None:
        return None
    return TraceIdentity(invocation.session_id, invocation_user_id(invocation))


def set_user_attributes(span: Any, user_id: str) -> None:
    # A direct conversation may start while the caller's invocation is active.
    # Clear the inherited id before the anonymous conversation is exported.
    if not user_id and (getattr(span, "attributes", None) or {}).get("ksadk.user_id"):
        span.set_attribute("ksadk.user_id", "")
    if user_id:
        for key in USER_ATTRIBUTES:
            span.set_attribute(key, user_id)
