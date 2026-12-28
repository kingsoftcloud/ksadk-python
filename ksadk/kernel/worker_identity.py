"""Trusted business-identity preparation for kernel worker starts."""

from __future__ import annotations

import os
from collections.abc import Mapping
from typing import Any

from ksadk.conversations.runtime_persistence import ensure_conversation_session
from ksadk.kernel.contracts import AgentControlCommand
from ksadk.kernel.conversation_input import is_langgraph_chat, is_responses_attachment_turn
from ksadk.sessions.agent_identity import session_agent_ids
from ksadk.sessions.invocation_identity import identity_native_user_id


def worker_trace_user_id(
    command: AgentControlCommand, owner: str, *, account_id: str | None = None
) -> str:
    """Project telemetry after authorization, independently of the storage key."""
    from ksadk.kernel.contracts import TRACE_USER_ID_KEY
    from ksadk.runtime_context import PlatformIdentityContext
    from ksadk.tracing.identity import business_user_id, legacy_session_user_id

    identity = PlatformIdentityContext.from_payload(command.payload.get("invocation_identity"))
    if not identity.is_empty:
        return business_user_id(identity)
    if TRACE_USER_ID_KEY in command.payload:
        explicit = business_user_id(None, command.payload[TRACE_USER_ID_KEY])
        if command.source.kind == "agui":
            return explicit
        if command.source.kind in {"system", "responses"} and explicit == owner.strip():
            return explicit
    return legacy_session_user_id(owner, account_id, tenant_id=command.tenant_id)


async def prepare_worker_identity(
    *,
    command: AgentControlCommand,
    defaults: Mapping[str, object],
    session_service: object | None,
    runtime_type: str | None = None,
) -> tuple[str, Mapping[str, Any] | None, str]:
    """Resolve storage user, admitted identity and Agent from one owner snapshot."""

    fallback_agent_id = str(defaults.get("agent_id") or command.agent_instance_id)
    invocation_identity = command.payload.get("invocation_identity")
    effective_user_id = str(command.tenant_id or "agent-kernel")
    existing = (
        await session_service.get_session_metadata(command.session_id)
        if session_service is not None
        else None
    )
    if command.payload.get("teams_context_ref") is not None:
        # Teams preparation pins the session owner independently of the tenant
        # account. Passing the account as user_id would fail the per-run policy
        # fence even for a correctly authorized Server command. This is a
        # projection of persisted identity, never authority from model payload.
        if existing is None or not existing.user_id:
            raise ValueError("prepared Teams session owner is unavailable")
        return existing.user_id, (
            invocation_identity if isinstance(invocation_identity, Mapping) else None
        ), fallback_agent_id

    hosted = fallback_agent_id == os.getenv("AGENT_RUNTIME_ID", "").strip()
    has_identity = isinstance(invocation_identity, Mapping)
    if existing is not None and (hosted or not has_identity):
        # Admission binds the command to a session and instance. Older turns
        # used the launch project name, which is not unique across deployments.
        allowed_agent_ids = session_agent_ids(fallback_agent_id)
        if hosted:
            instance_id = os.getenv("AGENT_INSTANCE_ID", "").strip()
            if instance_id and instance_id != command.agent_instance_id:
                raise ValueError("prepared session instance differs from the Kernel Build")
            project_name = defaults.get("legacy_project_name")
            if instance_id and project_name:
                allowed_agent_ids += (str(project_name),)
        if existing.agent_id not in allowed_agent_ids or not existing.user_id:
            raise ValueError("prepared session Agent differs from the Kernel Build")

    if not has_identity:
        if existing is not None:
            return existing.user_id, None, existing.agent_id
        return effective_user_id, None, fallback_agent_id
    if session_service is None:
        return identity_native_user_id(invocation_identity), invocation_identity, fallback_agent_id

    agent_id = existing.agent_id if existing is not None and existing.agent_id else fallback_agent_id
    canonical_session = await ensure_conversation_session(
        agent_id=agent_id,
        user_id=effective_user_id,
        session_id=command.session_id,
        session_service_provider=lambda: session_service,
        invocation_identity=invocation_identity,
        allow_agent_alias=not hosted,
    )
    # Use the same owner snapshot we just authorized; do not look up the
    # session again after a concurrent deletion/recreation could replace it.
    resolved_agent_id = (
        canonical_session.agent_id
        if (
            hosted
            or is_langgraph_chat(command, runtime_type)
            or command.source.kind == "agui"
            or is_responses_attachment_turn(command)
        )
        else fallback_agent_id
    )
    return canonical_session.user_id, invocation_identity, resolved_agent_id
