"""Deployment-owned evidence destination and authenticated A2A request metadata."""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import os
import threading

from .evidence_config import (
    EvidenceConfigurationError,
    content_capture_setting,
    enabled,
    evidence_destination,
    journal_path,
)
from .evidence_models import ChildRun, DelegationContext

logger = logging.getLogger(__name__)
CONTEXT_KEY = "ksadk.delegation_context"
ROSTER_KEY = "ksadk.child_run_manifest"
RECEIPT_KEY = "ksadk.child_run_receipt"


def _peer_projects():
    try:
        peers = json.loads(os.getenv("KSADK_EVIDENCE_PEER_PROJECTS", "{}"))
    except (ValueError, RecursionError):
        return {}
    if not isinstance(peers, dict) or not all(
        isinstance(project, str) and project and agent for agent, project in peers.items()
    ):
        return {}
    return peers


def _local_context(context, *, allow_peer=False) -> bool:
    if not enabled() or not isinstance(context, dict):
        return False
    try:
        parsed = DelegationContext.model_validate(context)
        source, project = evidence_destination()
    except ValueError:
        return False
    root = parsed.root_trace_ref
    return (
        root.source_id == source
        and (
            root.project_id == project
            or allow_peer
            and root.project_id in _peer_projects().values()
        )
        and parsed.delegation_span.source_id == root.source_id
        and parsed.delegation_span.project_id == root.project_id
        and parsed.delegation_ref.caller_run_id == parsed.root_run_id
    )


def _sign(kind, payload, agent_id, message_id):
    key = os.getenv("KSADK_EVIDENCE_CONTEXT_KEY", "")
    if not key or not agent_id or not message_id:
        return None
    raw = json.dumps(
        [kind, agent_id, message_id, payload],
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        allow_nan=False,
    ).encode()
    return hmac.new(key.encode(), raw, hashlib.sha256).hexdigest()


def sign_delegation_context(context, *, agent_id, message_id):
    if not _local_context(context):
        return None
    project = _peer_projects().get(agent_id)
    if project and project != context["root_trace_ref"]["project_id"]:
        signature = _sign(CONTEXT_KEY, [context, project], agent_id, message_id)
        return (
            {"context": context, "target_project_id": project, "signature": signature}
            if signature
            else None
        )
    signature = _sign(CONTEXT_KEY, context, agent_id, message_id)
    return {"context": context, "signature": signature} if signature else None


def _matches(signature, expected):
    return (
        isinstance(signature, str)
        and signature.isascii()
        and expected is not None
        and hmac.compare_digest(signature, expected)
    )


def verify_delegation_context(envelope, *, agent_id, message_id):
    if not isinstance(envelope, dict):
        return None
    context = envelope.get("context")
    if set(envelope) == {"context", "signature"} and _local_context(context):
        payload = context
    elif set(envelope) == {"context", "target_project_id", "signature"} and _local_context(
        context, allow_peer=True
    ):
        project = evidence_destination()[1]
        if (
            project != envelope["target_project_id"]
            or project == context["root_trace_ref"]["project_id"]
        ):
            return None
        payload = [context, project]
    else:
        return None
    expected = _sign(CONTEXT_KEY, payload, agent_id, message_id)
    return context if _matches(envelope["signature"], expected) else None


def _valid_child(context, child_run, agent_id):
    try:
        child = ChildRun.model_validate(child_run)
    except ValueError:
        return None
    if (
        child.agent.agent_id != agent_id
        or child.run_id == context["root_run_id"]
        or child.root_span.source_id != context["root_trace_ref"]["source_id"]
    ):
        return None
    return child


def sign_child_receipt(context, child_run, *, agent_id, message_id):
    """Attest an observed local business root. The caller supplies trusted runtime state."""
    if not _local_context(context, allow_peer=True):
        return None
    child = _valid_child(context, child_run, agent_id)
    if not child or child.root_span.project_id != evidence_destination()[1]:
        return None
    signature = _sign(RECEIPT_KEY, [context, child_run], agent_id, message_id)
    return {"child_run": child_run, "signature": signature} if signature else None


def verify_child_receipt(envelope, context, *, agent_id, message_id):
    if (
        not _local_context(context)
        or not isinstance(envelope, dict)
        or set(envelope) != {"child_run", "signature"}
    ):
        return None
    child_run = envelope["child_run"]
    child = _valid_child(context, child_run, agent_id)
    expected_project = _peer_projects().get(agent_id, context["root_trace_ref"]["project_id"])
    if not child or child.root_span.project_id != expected_project:
        return None
    expected = _sign(RECEIPT_KEY, [context, child_run], agent_id, message_id)
    return child_run if _matches(envelope["signature"], expected) else None


def _valid_ids(ids):
    return (
        isinstance(ids, list)
        and all(isinstance(i, str) and i for i in ids)
        and len(set(ids)) == len(ids)
    )


def sign_child_roster(context, run_ids, *, agent_id, message_id):
    if not _local_context(context, allow_peer=True) or not _valid_ids(run_ids):
        return None
    project = evidence_destination()[1]
    if project == context["root_trace_ref"]["project_id"]:
        signature = _sign(ROSTER_KEY, [context, run_ids], agent_id, message_id)
        return {"run_ids": run_ids, "signature": signature} if signature else None
    signature = _sign(ROSTER_KEY, [context, project, run_ids], agent_id, message_id)
    return (
        {"project_id": project, "run_ids": run_ids, "signature": signature} if signature else None
    )


def verify_child_roster(envelope, context, *, agent_id, message_id):
    if not isinstance(envelope, dict) or not _local_context(context):
        return None
    ids = envelope.get("run_ids")
    if not _valid_ids(ids):
        return None
    project = _peer_projects().get(agent_id, context["root_trace_ref"]["project_id"])
    if project != context["root_trace_ref"]["project_id"]:
        if (
            set(envelope) != {"run_ids", "signature", "project_id"}
            or envelope["project_id"] != project
        ):
            return None
        payload = [context, project, ids]
    else:
        if set(envelope) != {"run_ids", "signature"}:
            return None
        payload = [context, ids]
    expected = _sign(ROSTER_KEY, payload, agent_id, message_id)
    return ids if _matches(envelope["signature"], expected) else None


class EvidenceDelivery:
    """Drain the durable journal on startup and during traffic. Each process owns its worker."""

    def __init__(self):
        from ksadk.tracing.setup import _build_generic_otlp_http_config

        from .evidence_otlp import EvidenceOtlpExporter
        from .evidence_store import EvidenceStore

        self.source_id, self.project_id = evidence_destination()
        config = _build_generic_otlp_http_config()
        if not config:
            raise EvidenceConfigurationError(
                "configure a static http/protobuf OTLP traces endpoint"
            )
        self.store = EvidenceStore(journal_path(self.source_id, self.project_id))
        self.exporter = EvidenceOtlpExporter(
            config["endpoint"],
            headers=config["headers"],
            timeout=3,
            certificate_file=(
                os.getenv("OTEL_EXPORTER_OTLP_TRACES_CERTIFICATE", "").strip()
                or os.getenv("OTEL_EXPORTER_OTLP_CERTIFICATE", "").strip()
                or None
            ),
            source_id=self.source_id,
            project_id=self.project_id,
        )
        self.capture = content_capture_setting()
        self.stop = threading.Event()
        self.thread = threading.Thread(target=self._work, name="ksadk-evidence-otlp", daemon=True)
        self.thread.start()

    def _work(self):
        reported_error = None
        while not self.stop.is_set():
            try:
                self.store.close_expired(self.source_id, self.project_id)
                self.exporter.flush(self.store, limit=64, stop=self.stop)
                reported_error = None
            except Exception as exc:
                if type(exc) is not reported_error:
                    logger.warning(
                        "evidence export deferred (%s); check journal and OTLP CA",
                        type(exc).__name__,
                    )
                    reported_error = type(exc)
            self.stop.wait(1)


_lock = threading.Lock()
_delivery: EvidenceDelivery | None = None
_failed = False


def start_evidence_delivery():
    global _delivery, _failed
    if not enabled():
        return None
    with _lock:
        if _delivery is None:
            try:
                _delivery = EvidenceDelivery()
                _failed = False
            except Exception as exc:
                if not _failed:
                    logger.warning(
                        "evidence journal unavailable: %s",
                        str(exc)
                        if isinstance(exc, EvidenceConfigurationError)
                        else f"{type(exc).__name__}; check journal write permissions",
                    )
                    _failed = True
        return _delivery


def stop_evidence_delivery():
    global _delivery
    with _lock:
        delivery, _delivery = _delivery, None
    if delivery is not None:
        delivery.stop.set()
        delivery.thread.join(timeout=4)


def _after_fork():
    global _delivery, _lock
    _delivery = None
    _lock = threading.Lock()


if hasattr(os, "register_at_fork"):
    os.register_at_fork(after_in_child=_after_fork)
