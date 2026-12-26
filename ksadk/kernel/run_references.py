"""Resolve public wire references through the original scoped admission."""

from hashlib import sha256
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from ksadk.kernel.store import AgentKernelStore

from ksadk.kernel.execution_grants import execution_grant_run_id


async def resolve_public_run_id(
    store: "AgentKernelStore", *, tenant_id: str, agent_instance_id: str,
    session_id: str | None, public_ref: str,
) -> str | None:
    if not session_id or not public_ref:
        return None
    run = await store.load_run(public_ref)
    if (run is not None and run.session_id == session_id
            and run.agent_instance_id == agent_instance_id
            and run.metadata.get("tenant_id") == tenant_id):
        return run.run_id
    # Hosted RunAgent and AG-UI both namespace enqueue keys. Local and older
    # Responses admissions can still store the original wire ID.
    # Neither alias authorizes selecting whichever run happens to be active.
    for key in (public_ref, "agui.enqueue:" + sha256(public_ref.encode()).hexdigest()):
        message = await store.load_by_idempotency(session_id, key)
        command = message.command if message is not None else None
        if (command is None or command.command_type != "enqueue"
                or command.tenant_id != tenant_id
                or command.agent_instance_id != agent_instance_id
                or command.session_id != session_id
                or (key != public_ref and command.source.kind not in {"agui", "responses"})):
            continue
        prior = await store.find_command_run(agent_instance_id, session_id, str(command.command_id))
        if prior is not None:
            return prior.run_id
        return execution_grant_run_id(command)
    return None
