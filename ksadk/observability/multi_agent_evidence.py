"""Record facts at business boundaries. Every event belongs to its producing run."""

from __future__ import annotations

import hashlib
import json
import logging
import os
import threading
from contextlib import contextmanager, nullcontext
from contextvars import ContextVar

from opentelemetry import trace
from opentelemetry.sdk.trace import SpanProcessor

from .evidence_transport import (
    CONTEXT_KEY,
    RECEIPT_KEY,
    ROSTER_KEY,
    sign_child_roster,
    sign_delegation_context,
    start_evidence_delivery,
    verify_child_roster,
    verify_delegation_context,
)

__all__ = [
    "CONTEXT_KEY",
    "RECEIPT_KEY",
    "ROSTER_KEY",
    "current_evidence_run",
    "evidence_run",
    "sign_child_roster",
    "sign_delegation_context",
    "verify_child_roster",
    "verify_delegation_context",
]

logger = logging.getLogger(__name__)
_current = ContextVar("ksadk_multi_agent_evidence", default=None)
_UNSET = object()
_CONTENT_LIMIT = 32 * 1024
_MANAGED_CONTENT_EVENTS = {
    "a2a.delegation.started",
    "a2a.result.received",
    "a2a.result.consumed",
}
_COVERAGE = {
    "delegation": "partial",
    "child_link": "partial",
    "result_received": "partial",
    "result_consumed": "unsupported",
    "business_spans": "partial",
}


def current_evidence_run():
    return _current.get()


def _key(*parts) -> str:
    # Encode components before hashing; call and attempt IDs may contain arbitrary separators.
    return hashlib.sha256(
        json.dumps(parts, ensure_ascii=False, separators=(",", ":")).encode()
    ).hexdigest()


def _span_ref(span, delivery):
    if span is None or not span.is_recording():
        return None
    context = span.get_span_context()
    if not context.is_valid or not context.trace_flags.sampled:
        return None
    return {
        "source_id": delivery.source_id,
        "project_id": delivery.project_id,
        "trace_id": format(context.trace_id, "032x"),
        "span_id": format(context.span_id, "016x"),
    }


def _gap(code, path, detail):
    return {"code": code, "path": path, "detail": detail}


class EvidenceSpanInventory(SpanProcessor):
    """Census of business spans started under an active SDK execution on this provider."""

    def force_flush(self, timeout_millis=30000):
        return True  # Span registration is synchronous.

    def on_start(self, span, parent_context=None):
        run = current_evidence_run()
        if run is not None:
            run.observe_span(span)


class EvidenceRun:
    def __init__(self, delivery, receipt, producer, span, stream_id, managed_a2a_active=None):
        self.delivery = delivery
        self.store = delivery.store
        self.receipt = receipt
        self.run_id = producer["run_id"]
        self.producer = producer
        self.span = span
        self.local_root = None
        self.stream_id = stream_id
        self.linked = False
        self.coverage = _COVERAGE.copy()
        override = os.getenv("KSADK_EVIDENCE_EXCLUSIVE_A2A", "").strip().lower()
        self._managed_a2a_active = None if override else managed_a2a_active
        if override in {"1", "true"} or self._managed_a2a_active is not None:
            self.coverage.update(
                delegation="complete", child_link="complete", result_received="complete"
            )
        self.gaps = []
        self._lock = threading.Lock()
        self._active_attempts = 0
        self._close_pending = False

    def observe_model_inputs(self):
        self.coverage["result_consumed"] = "partial"
        try:
            self.store.observe_model_inputs(self.stream_id)
        except Exception as exc:
            self._failed("model_input_hook", exc)

    def observe_span(self, span):
        try:
            ref = _span_ref(span, self.delivery)
            if ref:
                self.store.register_span(self.stream_id, ref)
        except Exception as exc:
            self._failed("span_inventory", exc)

    @contextmanager
    def activate(self):
        token = _current.set(self)
        try:
            yield self
        finally:
            _current.reset(token)

    def _record_gap(self, gap, dimensions):
        if gap in self.gaps:
            return
        self.gaps.append(gap)
        for dimension in dimensions:
            if self.coverage[dimension] == "complete":
                self.coverage[dimension] = "partial"
        try:
            self.store.record_gap(self.stream_id, gap, dimensions=tuple(dimensions))
        except Exception as exc:
            logger.warning("could not persist evidence gap (%s)", type(exc).__name__)

    def incomplete_delegation(self, *, reason):
        self._record_gap(
            _gap(reason, "/data/delegation_manifest", "Unattributed A2A call"),
            ("delegation", "result_received", "child_link"),
        )

    def observe_tool_call(self, call_id):
        try:
            self.store.register_tool_call(self.stream_id, call_id)
        except Exception as exc:
            self._failed("tool_call_inventory", exc)

    def expect_output(self, ref, output_id):
        try:
            self.store.register_output(self.stream_id, ref, output_id)
        except Exception as exc:
            self._failed("result_inventory", exc)

    def _failed(self, event_type, exc):
        self._record_gap(
            _gap("recording_failed", event_type, type(exc).__name__),
            ("result_received",)
            if event_type in {"a2a.result.received", "result_inventory"}
            else tuple(self.coverage),
        )
        logger.warning("could not journal evidence %s (%s)", event_type, type(exc).__name__)

    def _append(self, kind, key, data, *, ref=None, content=_UNSET, field=None):
        try:
            kwargs = self._payload(kind, field, content)
            return self.store.append(
                self.stream_id, kind, data, fact_key=key, delegation_ref=ref, **kwargs
            )
        except Exception as exc:
            self._failed(kind, exc)
            return None

    def _payload(self, kind, field, content):
        kwargs = {}
        missing = []
        if field is not None:
            capture = self.delivery.capture
            if capture is None:
                capture = kind in _MANAGED_CONTENT_EVENTS
            path = "/data/" + (
                "consumer_input_ref" if kind == "a2a.result.consumed" else field + "_ref"
            )
            if content is _UNSET:
                missing.append(
                    _gap("content_unavailable", path, "No business payload was observed")
                )
            elif not capture:
                missing.append(_gap("content_redacted", path, "Content capture is disabled"))
                kwargs.update({field + "_value": None, "content_state": "redacted"})
            else:
                try:
                    size = len(json.dumps(content, ensure_ascii=False, allow_nan=False).encode())
                except (ValueError, TypeError, OverflowError, RecursionError):
                    size = None
                if size is None:
                    missing.append(
                        _gap("content_unavailable", path, "Business payload is not JSON")
                    )
                elif size > _CONTENT_LIMIT:
                    missing.append(
                        _gap(
                            "content_truncated", path, "Payload exceeded the evidence content limit"
                        )
                    )
                    kwargs.update({field + "_value": None, "content_state": "truncated"})
                else:
                    kwargs[field + "_value"] = content
        return {"missing_evidence": missing, **kwargs}

    @contextmanager
    def delegation(
        self,
        *,
        call_id,
        attempt_id,
        agent_id,
        version_id=None,
        scope_id=None,
        input=_UNSET,
        fresh_message_id=None,
    ):
        if self.producer["role"] != "main":
            self.incomplete_delegation(reason="unsupported_delegation_depth")
            yield None
            return
        ref = {"caller_run_id": self.run_id, "call_id": call_id, "attempt_id": attempt_id}
        if fresh_message_id is not None:
            try:
                claimed = self.store.claim_message(self.stream_id, ref, fresh_message_id)
            except Exception as exc:
                self._failed("wire_admission", exc)
                claimed = False
            if not claimed:
                self.incomplete_delegation(reason="attempt_identity_reused")
                yield None
                return
        key = _key("delegate", call_id, attempt_id)
        target = {"agent_id": agent_id, "version_id": version_id}
        delegate_span = None
        delegate = None
        with self._lock:
            self._active_attempts += 1
        try:
            self.store.register_attempt(self.stream_id, ref)
            started = self.store.fact(self.stream_id, key)
            if started is None:
                delegate_span = trace.get_tracer(__name__).start_span(
                    "a2a.delegate",
                    context=trace.set_span_in_context(self.span),
                    attributes={
                        "ksadk.a2a.call_id": call_id,
                        "ksadk.a2a.attempt_id": attempt_id,
                        "ksadk.a2a.target_agent_id": agent_id,
                    },
                )
                span_ref = _span_ref(delegate_span, self.delivery)
                if span_ref is None:
                    raise ValueError("delegate span is not recorded")
                self.store.register_span(self.stream_id, span_ref)
                self._append(
                    "a2a.delegation.started",
                    key,
                    {
                        "scope_id": scope_id,
                        "target": target,
                        "delegation_span": span_ref,
                        "input_ref": None,
                    },
                    ref=ref,
                    content=input,
                    field="input",
                )
                started = self.store.fact(self.stream_id, key)
            if (
                started
                and started["data"]["target"] == target
                and started["data"]["scope_id"] == scope_id
            ):
                context = {
                    **self.receipt,
                    "schema_version": "ksadk.delegation.context/v2",
                    "delegation_ref": ref,
                    "delegation_span": started["data"]["delegation_span"],
                }
                delegate = EvidenceDelegation(self, context, agent_id)
            elif started:
                self.incomplete_delegation(reason="attempt_target_conflict")
        except Exception as exc:
            self._failed("a2a.delegation.started", exc)
        try:
            yield delegate
        finally:
            if delegate_span is not None:
                delegate_span.end()
            with self._lock:
                self._active_attempts -= 1
                close = self._active_attempts == 0 and self._close_pending
            if close:
                try:
                    self.store.close_run(self.stream_id, self.coverage, missing_evidence=self.gaps)
                except Exception as exc:
                    self._failed("run.evidence.closed", exc)

    def consumed(self, *, delegation_ref, output_id, received_event, consumer_span, consumer_input):
        try:
            consumer = _span_ref(consumer_span, self.delivery)
            if not consumer or delegation_ref["caller_run_id"] != self.run_id:
                return
            self.store.register_span(self.stream_id, consumer)
            event = self._append(
                "a2a.result.consumed",
                _key("consumed", received_event, consumer),
                {
                    "output_id": output_id,
                    "received_event": received_event,
                    "consumer_span": consumer,
                    "consumer_input_ref": None,
                },
                ref=delegation_ref,
                content=consumer_input,
                field="input",
            )
            if event:
                self.coverage["result_consumed"] = "partial"
            return event
        except Exception as exc:
            self._failed("a2a.result.consumed", exc)
            return None

    def verify_managed_route(self):
        # Each activation must confirm ownership, including one that pauses for approval.
        check, self._managed_a2a_active = self._managed_a2a_active, None
        if check is None:
            return
        try:
            if not check():
                self.incomplete_delegation(reason="managed_a2a_unconfirmed")
        except Exception as exc:
            self._failed("managed_a2a_route", exc)

    def finish(self, status, output=_UNSET):
        data = {"status": status, "output_ref": None}
        try:
            self.verify_managed_route()
            with self._lock:
                if self._active_attempts:
                    ref = self.store.defer_close(
                        self.stream_id,
                        data=data,
                        fact_key="finish",
                        coverage=self.coverage,
                        close_gaps=self.gaps,
                        **self._payload("run.finished", "output", output),
                    )
                    self._close_pending = ref is not None
                    return ref
                return self.store.finish_and_close(
                    self.stream_id,
                    data=data,
                    fact_key="finish",
                    coverage=self.coverage,
                    close_gaps=self.gaps,
                    **self._payload("run.finished", "output", output),
                )
        except Exception as exc:
            self._failed("run.evidence.closed", exc)
            return None


class EvidenceDelegation:
    def __init__(self, run, context, agent_id):
        self.run = run
        self.context = context
        self.ref = context["delegation_ref"]
        self.agent_id = agent_id

    def signed_context(self, *, message_id):
        return sign_delegation_context(self.context, agent_id=self.agent_id, message_id=message_id)

    def status(self, *, status, remote_task_id=None):
        return self.run._append(
            "a2a.status.observed",
            _key("status", self.ref, remote_task_id, status),
            {"protocol": "a2a", "status": status, "remote_task_id": remote_task_id},
            ref=self.ref,
        )

    def received(self, *, output_id, output, child_run_id=None):
        return self.run._append(
            "a2a.result.received",
            _key("received", self.ref, output_id),
            {"output_id": output_id, "child_run_id": child_run_id, "output_ref": None},
            ref=self.ref,
            content=output,
            field="output",
        )

    def finish(self, status, reason=None):
        key = _key("finished", self.ref)
        try:
            previous = self.run.store.fact(self.run.stream_id, key)
        except Exception as exc:
            self.run._failed("a2a.delegation.finished", exc)
            return None
        if previous:
            # Later polling may learn a remote terminal after a local timeout.
            return {"event_id": previous["event_id"], "stream_id": previous["stream_id"]}
        return self.run._append(
            "a2a.delegation.finished", key, {"status": status, "reason": reason}, ref=self.ref
        )

    def link_child_receipt(self, envelope, *, message_id):
        try:
            return self.run.store.append_child_receipt(
                self.run.stream_id,
                envelope,
                context=self.context,
                agent_id=self.agent_id,
                message_id=message_id,
            )
        except Exception as exc:
            self.run._failed("a2a.child_run.linked", exc)
            return None

    def seal_children(self, run_ids, *, requires_peer_roots=False):
        try:
            self.run.store.record_children(
                self.run.stream_id,
                self.ref,
                run_ids,
                status="complete",
                requires_peer_roots=requires_peer_roots,
            )
        except Exception as exc:
            self.run._failed("delegation_manifest", exc)


def _start(
    delivery, run_id, session_id, agent_id, version_id, span, parent, *, managed_a2a_active=None
):
    business_root = _span_ref(span, delivery)
    if not business_root:
        return None
    saved = delivery.store.receipt_for_run(delivery.source_id, delivery.project_id, run_id)
    receipt = {
        "schema_version": "ksadk.execution.receipt/v2",
        "root_run_id": run_id,
        "root_trace_ref": {k: business_root[k] for k in ("source_id", "project_id", "trace_id")},
        "root_span_id": business_root["span_id"],
    }
    peer_parent = (
        parent if parent and parent["root_trace_ref"]["project_id"] != delivery.project_id else None
    )
    if parent is not None and peer_parent is None:
        receipt.update({k: parent[k] for k in ("root_run_id", "root_trace_ref", "root_span_id")})
    if saved:
        if parent is not None and peer_parent is None and saved != receipt:
            raise ValueError("parent receipt differs from saved receipt")
        receipt = saved
    producer = {
        "run_id": run_id,
        "agent": {"agent_id": agent_id, "version_id": version_id},
        "session_id": session_id,
        "role": "child" if parent is not None else "main",
    }
    stream = delivery.store.open_run(receipt, producer, peer_parent=peer_parent)
    run = EvidenceRun(
        delivery,
        receipt,
        producer,
        span,
        stream,
        managed_a2a_active=managed_a2a_active if parent is None else None,
    )
    run._close_pending = delivery.store.fact(stream, "finish") is not None
    delivery.store.register_span(stream, business_root)
    ref = parent["delegation_ref"] if parent else None
    started = delivery.store.fact(stream, "start")
    if started:
        for dimension, level in started["data"]["coverage"].items():
            if run.coverage[dimension] == "complete":
                run.coverage[dimension] = level
    original_root = started["data"]["root_span"] if started else business_root
    if saved and parent is None and not started:
        original_root = {**receipt["root_trace_ref"], "span_id": receipt["root_span_id"]}
        delivery.store.register_span(stream, original_root)
    if started and started["data"]["parent_delegation"] != ref:
        raise ValueError("parent delegation differs from saved run")
    if not started:
        if not run._append(
            "run.started",
            "start",
            {"root_span": original_root, "parent_delegation": ref, "coverage": run.coverage},
        ):
            return None
    # A same-project child shares the delegation receipt but has its own RunAgent root.
    # On takeover the local run.started fact still names the first conversation span.
    run.local_root = original_root
    if parent is not None:
        child = {
            "run_id": run_id,
            "agent": producer["agent"],
            "session_id": session_id,
            "root_span": original_root,
        }
        run.linked = bool(
            run._append(
                "a2a.child_run.linked",
                "linked",
                {
                    "delegation_span": parent["delegation_span"],
                    "child_run": child,
                },
                ref=ref,
            )
        )
    return run


@contextmanager
def evidence_run(
    *,
    run_id,
    session_id,
    agent_id,
    version_id=None,
    span=None,
    parent=None,
    activate=True,
    managed_a2a_active=None,
):
    """Parent is the verified private runtime context. Never pass user metadata here."""
    run = None
    delivery = start_evidence_delivery()
    if delivery:
        try:
            run = _start(
                delivery,
                run_id,
                session_id,
                agent_id,
                version_id,
                span,
                parent,
                managed_a2a_active=managed_a2a_active,
            )
        except Exception as exc:
            logger.warning("could not open evidence run (%s)", type(exc).__name__)
    with run.activate() if activate and run else nullcontext():
        try:
            yield run
        finally:
            if run is not None:
                run.verify_managed_route()
