"""Trusted business-identity preparation for kernel worker starts."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from ksadk.conversations.runtime_persistence import ensure_conversation_session
from ksadk.kernel.contracts import AgentControlCommand
from ksadk.kernel.conversation_input import is_responses_attachment_turn
from ksadk.sessions.agent_identity import session_agent_ids
from ksadk.sessions.invocation_identity import identity_native_user_id


async def prepare_worker_identity(
    *,
    command: AgentControlCommand,
    defaults: Mapping[str, object],
    session_service: object | None,
) -> tuple[str, Mapping[str, Any] | None, str]:
    """Resolve storage user, admitted identity and Agent from one owner snapshot."""

    fallback_agent_id = str(defaults.get("agent_id") or command.agent_instance_id)
    invocation_identity = command.payload.get("invocation_identity")
    effective_user_id = str(command.tenant_id or "agent-kernel")
    if command.payload.get("teams_context_ref") is not None:
        # Teams preparation pins the session owner independently of the tenant
        # account. Passing the account as user_id would fail the per-run policy
        # fence even for a correctly authorized Server command. This is a
        # projection of persisted identity, never authority from model payload.
        existing = (
            await session_service.get_session_metadata(command.session_id)
            if session_service is not None
            else None
        )
        if existing is None or not existing.user_id:
            raise ValueError("prepared Teams session owner is unavailable")
        return existing.user_id, (
            invocation_identity if isinstance(invocation_identity, Mapping) else None
        ), fallback_agent_id
    if not isinstance(invocation_identity, Mapping):
        existing = (
            await session_service.get_session_metadata(command.session_id)
            if session_service is not None
            else None
        )
        if existing is not None:
            # Kernel ingress has authorized this exact session/instance. Tenant
            # is its authority scope, not the owner of the persisted session.
            # Only the host-owned record supplies the storage user, never payload.
            allowed_agent_ids = session_agent_ids(fallback_agent_id)
            # Older scheduled turns stored the launch project's name as AgentId.
            # Keep this fallback local to already-admitted scheduler commands.
            project_name = defaults.get("legacy_project_name")
            if command.source.kind == "scheduler" and project_name:
                allowed_agent_ids += (str(project_name),)
            if existing.agent_id not in allowed_agent_ids or not existing.user_id:
                raise ValueError("prepared session Agent differs from the Kernel Build")
            return existing.user_id, None, existing.agent_id
        return effective_user_id, None, fallback_agent_id
    if session_service is None:
        return identity_native_user_id(invocation_identity), invocation_identity, fallback_agent_id

    # Hosted runtimes have two stable identifiers: the platform deployment
    # instance (used by the Kernel command) and the public AgentId used by
    # CreateSession/RunAgent.  The admission path has already authorized the
    # command against this session; use the persisted session owner as the
    # canonical lookup key instead of treating the internal instance alias as
    # a different Agent.  This prevents a valid hosted turn from becoming a
    # misleading ``Session not found`` during worker startup.
    agent_id = str(defaults.get("agent_id") or command.agent_instance_id)
    existing = await session_service.get_session_metadata(command.session_id)
    if existing is not None and str(existing.agent_id or "").strip():
        agent_id = str(existing.agent_id)
    canonical_session = await ensure_conversation_session(
        agent_id=agent_id,
        user_id=effective_user_id,
        session_id=command.session_id,
        session_service_provider=lambda: session_service,
        invocation_identity=invocation_identity,
        allow_agent_alias=True,
    )
    # Use the same owner snapshot we just authorized; do not look up the
    # session again after a concurrent deletion/recreation could replace it.
    resolved_agent_id = (
        canonical_session.agent_id
        if command.source.kind == "agui" or is_responses_attachment_turn(command)
        else fallback_agent_id
    )
    return canonical_session.user_id, invocation_identity, resolved_agent_id
