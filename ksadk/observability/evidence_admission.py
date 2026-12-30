"""Keep verified A2A evidence bindings in runtime-owned task and resume storage."""

from __future__ import annotations

import logging

from . import multi_agent_evidence as evidence
from .evidence_store import authoritative_child_ledger_enabled
from .evidence_transport import RECEIPT_KEY, sign_child_receipt

logger = logging.getLogger(__name__)


def verified_binding(envelope, *, agent_id, version_id, message_id):
    if not isinstance(message_id, str) or not isinstance(agent_id, str):
        return None
    try:
        context = evidence.verify_delegation_context(
            envelope, agent_id=agent_id, message_id=message_id
        )
    except (TypeError, ValueError, RecursionError):
        # Metadata parsing errors cannot reject an otherwise valid business message.
        return None
    if context is None:
        return None
    return {
        "envelope": envelope,
        "agent_id": agent_id,
        "version_id": version_id,
        "message_id": message_id,
    }


def claim_task(binding, task_id):
    """Claim before business admission, including admissions which later fail."""
    if binding is None or not authoritative_child_ledger_enabled():
        return binding
    try:
        delivery = evidence.start_evidence_delivery()
        if delivery:
            ticket = delivery.store.admit_child_task(binding["envelope"]["context"], task_id)
            if ticket:
                return {**binding, "roster_ticket": ticket}
    except Exception as exc:
        logger.warning("A2A child admission evidence unavailable (%s)", type(exc).__name__)
    return None


def child_context(binding, run_id):
    """Revalidate even after loading an old native handle from durable storage."""
    if not binding:
        return None
    context = evidence.verify_delegation_context(
        binding.get("envelope"),
        agent_id=binding.get("agent_id"),
        message_id=binding.get("message_id"),
    )
    if context is None or not binding.get("roster_ticket"):
        return context
    try:
        delivery = evidence.start_evidence_delivery()
        if delivery and delivery.store.register_child_start(
            context, binding["roster_ticket"], run_id
        ):
            return context
    except Exception as exc:
        logger.warning("A2A child start evidence unavailable (%s)", type(exc).__name__)
    return None


def signed_kernel_child_receipt(binding, *, message_id, child_run):
    """Attest a child read from the local Kernel's admitted command and execution state."""
    if (
        not binding
        or not message_id
        or binding.get("message_id") != message_id
        or not isinstance(child_run, dict)
    ):
        return {}
    context = evidence.verify_delegation_context(
        binding.get("envelope"), agent_id=binding.get("agent_id"), message_id=message_id
    )
    if not context:
        return {}
    if binding.get("version_id") is not None and (
        not isinstance(child_run.get("agent"), dict)
        or binding["version_id"] != child_run["agent"].get("version_id")
    ):
        return {}
    envelope = sign_child_receipt(
        context, child_run, agent_id=binding["agent_id"], message_id=message_id
    )
    return {RECEIPT_KEY: envelope} if envelope else {}


def child_receipt_metadata(handle, *, message_id):
    binding = handle.native_ref.get("_ksadk_delegation")
    run_id = handle.native_ref.get("_ksadk_linked_run_id")
    if not binding or not run_id or binding.get("message_id") != message_id:
        return {}
    try:
        context = evidence.verify_delegation_context(
            binding.get("envelope"), agent_id=binding.get("agent_id"), message_id=message_id
        )
        delivery = evidence.start_evidence_delivery() if context else None
        if not delivery or delivery.project_id == context["root_trace_ref"]["project_id"]:
            return {}
        child = delivery.store.local_child_run(
            delivery.source_id, delivery.project_id, run_id, context
        )
        return (
            signed_kernel_child_receipt(binding, message_id=message_id, child_run=child)
            if child
            else {}
        )
    except Exception as exc:
        logger.warning("A2A child execution receipt unavailable (%s)", type(exc).__name__)
        return {}


def sealed_roster(handle, *, task_id, message_id):
    binding = handle.native_ref.get("_ksadk_delegation")
    if (
        not binding
        or binding.get("message_id") != message_id
        or not binding.get("roster_ticket")
        or not authoritative_child_ledger_enabled()
        or not handle.native_ref.get("_ksadk_linked_run_id")
    ):
        return {}
    try:
        context = evidence.verify_delegation_context(
            binding["envelope"],
            agent_id=binding["agent_id"],
            message_id=binding["message_id"],
        )
        delivery = evidence.start_evidence_delivery()
        ids = (
            delivery.store.seal_child_task(context, binding["roster_ticket"], task_id)
            if delivery and context
            else None
        )
        if ids and handle.native_ref["_ksadk_linked_run_id"] in ids:
            roster = evidence.sign_child_roster(
                context, ids, agent_id=binding["agent_id"], message_id=message_id
            )
            if roster:
                return {evidence.ROSTER_KEY: roster}
    except Exception as exc:
        logger.warning("A2A child enumeration unavailable (%s)", type(exc).__name__)
    return {}
