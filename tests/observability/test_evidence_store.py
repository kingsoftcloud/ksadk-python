from concurrent.futures import ThreadPoolExecutor

import pytest

from ksadk.observability.evidence_store import EvidenceStore

TRACE = {"source_id": "local", "project_id": "test", "trace_id": "1" * 32}
ROOT = {**TRACE, "span_id": "a" * 16}
RECEIPT = {
    "schema_version": "ksadk.execution.receipt/v2",
    "root_run_id": "parent",
    "root_trace_ref": TRACE,
    "root_span_id": ROOT["span_id"],
}
PRODUCER = {
    "run_id": "parent",
    "role": "main",
    "agent": {"agent_id": "agent", "version_id": None},
    "session_id": None,
}
ATTEMPT = {"caller_run_id": "parent", "call_id": "call", "attempt_id": "a"}
COVERAGE = dict.fromkeys(
    ["delegation", "child_link", "result_received", "result_consumed", "business_spans"], "complete"
)


def started(store):
    stream = store.open_run(RECEIPT, PRODUCER)
    store.register_span(stream, ROOT)
    store.append(
        stream,
        "run.started",
        {
            "root_span": ROOT,
            "parent_delegation": None,
            "coverage": COVERAGE,
        },
        fact_key="start",
    )
    return stream


def test_evidence_timestamp_preserves_utc_and_nanoseconds(tmp_path, monkeypatch):
    store = EvidenceStore(tmp_path / "facts.sqlite")
    monkeypatch.setattr("time.time_ns", lambda: 1_704_067_200_000_000_123)
    stream = started(store)
    assert store.fact(stream, "start")["occurred_at"] == "2024-01-01T00:00:00.000000123Z"


def test_concurrent_journal_replay_and_conflict(tmp_path):
    path = tmp_path / "facts.sqlite"
    stream = started(EvidenceStore(path))

    def replay(i):
        store = EvidenceStore(path)
        assert store.open_run(RECEIPT, PRODUCER) == stream
        return store.append(
            stream,
            "a2a.status.observed",
            {
                "protocol": "A2A",
                "status": "working",
                "remote_task_id": f"task-{i % 3}",
            },
            fact_key=f"status/{i % 3}",
            delegation_ref=ATTEMPT,
        )

    with ThreadPoolExecutor(6) as pool:
        refs = list(pool.map(replay, range(12)))
    assert len({ref["event_id"] for ref in refs}) == 3
    store = EvidenceStore(path)
    events = store.events(stream)
    assert [event["seq"] for event in events] == [1, 2, 3, 4]
    assert events[0]["missing_evidence"][0]["code"] == "version_unknown"
    with pytest.raises(ValueError, match="conflict"):
        store.append(
            stream,
            "a2a.status.observed",
            {
                "protocol": "A2A",
                "status": "done",
                "remote_task_id": "task-0",
            },
            fact_key="status/0",
            delegation_ref=ATTEMPT,
        )
    with pytest.raises(ValueError, match="conflict"):
        store.open_run({**RECEIPT, "root_span_id": "b" * 16}, PRODUCER)


def test_independent_manifest_and_late_write(tmp_path):
    store = EvidenceStore(tmp_path / "db")
    stream = started(store)
    retry = {**ATTEMPT, "attempt_id": "b"}
    for attempt in (ATTEMPT, retry, retry):
        store.register_attempt(stream, attempt)
    store.record_children(stream, ATTEMPT, ["child-2"], status="partial")
    store.record_children(stream, ATTEMPT, ["child-1", "child-2"], status="complete")
    with pytest.raises(ValueError):
        store.record_children(stream, ATTEMPT, [], status="complete")
    store.register_span(stream, {**TRACE, "span_id": "b" * 16})
    close = store.close_run(stream, COVERAGE)
    assert close == store.close_run(stream, COVERAGE)
    event = store.events(stream)[-1]
    data = event["data"]
    assert data["final_seq"] == event["seq"] == 2
    assert data["local_attempt_count"] == 2
    assert data["delegation_manifest"] == [
        {
            "delegation_ref": ATTEMPT,
            "child_enumeration": "complete",
            "child_run_ids": ["child-1", "child-2"],
        },
        {"delegation_ref": retry, "child_enumeration": "partial", "child_run_ids": []},
    ]
    assert data["coverage"]["child_link"] == "partial"
    assert data["span_inventory"] == {
        "status": "complete",
        "spans": [ROOT, {**TRACE, "span_id": "b" * 16}],
    }
    with pytest.raises(ValueError, match="closed"):
        store.register_span(stream, {**TRACE, "span_id": "c" * 16})
    with pytest.raises(ValueError, match="closed"):
        store.append(
            stream, "run.finished", {"status": "failed", "output_ref": None}, fact_key="late"
        )


def test_result_refs_preserve_null_and_verify_consumption(tmp_path):
    store = EvidenceStore(tmp_path / "db")
    stream = started(store)
    received = store.append(
        stream,
        "a2a.result.received",
        {
            "output_id": "o1",
            "child_run_id": "child",
        },
        fact_key="o1",
        delegation_ref=ATTEMPT,
        output_value=None,
    )
    event = store.events(stream)[-1]
    assert event["data"]["output_ref"] == {
        "span_ref": event["evidence_span"],
        "field": "output",
        "state": "complete",
    }
    consumption = {"output_id": "o2", "received_event": received, "consumer_span": ROOT}
    with pytest.raises(ValueError, match="received"):
        store.append(
            stream,
            "a2a.result.consumed",
            consumption,
            fact_key="consume",
            delegation_ref=ATTEMPT,
            input_value={"parts": [None]},
        )
    store.append(
        stream,
        "a2a.result.consumed",
        {**consumption, "output_id": "o1"},
        fact_key="consume",
        delegation_ref=ATTEMPT,
        input_value={"parts": [None]},
    )
    assert store.events(stream)[-1]["data"]["consumer_input_ref"]["field"] == "input"
    assert store.events(stream)[-1]["seq"] == 3


def test_invalid_facts_rollback(tmp_path):
    store = EvidenceStore(tmp_path / "db")
    stream = started(store)
    for data in [
        {"status": "timed_out", "output_ref": None},
        {"status": "failed", "extra": 1, "output_ref": None},
        {"status": "failed"},
    ]:
        with pytest.raises(ValueError):
            store.append(stream, "run.finished", data, fact_key="invalid")
    with pytest.raises(ValueError):
        store.register_span(stream, {**ROOT, "project_id": "other"})
    assert len(store.events(stream)) == 1


def test_child_link_matches_started_parent_and_business_root(tmp_path):
    store = EvidenceStore(tmp_path / "db")
    child = {**PRODUCER, "role": "child", "run_id": "remote"}
    root = {**ROOT, "trace_id": "2" * 32}
    stream = store.open_run(RECEIPT, child)
    store.append(
        stream,
        "run.started",
        {"root_span": root, "parent_delegation": ATTEMPT, "coverage": COVERAGE},
        fact_key="start",
    )
    child_run = {k: child[k] for k in ("run_id", "agent", "session_id")}
    payload = {"child_run": {**child_run, "root_span": root}, "delegation_span": ROOT}
    with pytest.raises(ValueError):
        store.append(
            stream,
            "a2a.child_run.linked",
            payload,
            fact_key="link",
            delegation_ref={**ATTEMPT, "call_id": "other"},
        )
    store.append(stream, "a2a.child_run.linked", payload, fact_key="link", delegation_ref=ATTEMPT)
    assert store.events(stream)[-1]["evidence_span"]["trace_id"] == TRACE["trace_id"]


def test_default_gap_and_evidence_copy_redaction(tmp_path):
    store = EvidenceStore(tmp_path / "db")
    stream = started(store)
    store.append(
        stream,
        "a2a.result.received",
        {"output_id": "1", "child_run_id": None},
        fact_key="r",
        output_value="[redacted]",
        delegation_ref=ATTEMPT,
        content_state="redacted",
    )
    received = store.fact(stream, "r")
    assert received["data"]["output_ref"]["state"] == "redacted"
    assert any(gap["code"] == "content_redacted" for gap in received["missing_evidence"])
    store.append(stream, "run.finished", {"status": "failed", "output_ref": None}, fact_key="f")
    assert store.fact(stream, "f")["data"]["output_ref"] is None
    assert any(
        gap["code"] == "content_unavailable" for gap in store.fact(stream, "f")["missing_evidence"]
    )
    assert store.receipt_for_run("local", "test", "parent") == RECEIPT
    assert store.receipt_for_run("local", "other", "parent") is None


def test_exporter_scope_and_lease_expiry(tmp_path, monkeypatch):
    store = EvidenceStore(tmp_path / "db")
    stream = started(store)
    event = store.events(stream)[0]
    ref = {"stream_id": stream, "event_id": event["event_id"]}
    monkeypatch.setattr("ksadk.observability.evidence_store.time.time", lambda: 100)
    assert store.ready_ids(1, "local", "other") == []
    (identity,) = store.ready_ids(1, "local", "test")
    first = store.claim(identity, 5)
    recovered = EvidenceStore(tmp_path / "db")
    assert recovered.claim(identity, 5) is None
    monkeypatch.setattr("ksadk.observability.evidence_store.time.time", lambda: 106)
    second = recovered.claim(identity, 5)
    assert second["lease"] != first["lease"]
    store.settle(first, "accepted", "")
    assert recovered.delivery(ref) == "pending"
    recovered.settle(second, "accepted", "warning")
    assert recovered.delivery_info(ref) == {
        "status": "accepted",
        "detail": "warning",
        "attempts": 2,
    }


def test_full_coverage_requires_registered_root_and_children(tmp_path):
    store = EvidenceStore(tmp_path / "db")
    stream = started(store)
    store.append(stream, "run.finished", {"status": "failed"}, output_value=None, fact_key="finish")
    store.close_run(stream, COVERAGE)
    zero = store.events(stream)[-1]["data"]
    assert zero["coverage"] == COVERAGE
    assert zero["local_attempt_count"] == 0
    assert zero["delegation_manifest"] == []


def delegation_context():
    return {
        **RECEIPT,
        "schema_version": "ksadk.delegation.context/v2",
        "delegation_ref": ATTEMPT,
        "delegation_span": {**TRACE, "span_id": "b" * 16},
    }


def test_target_seals_independent_census_across_restart(tmp_path):
    path = tmp_path / "target"
    store = EvidenceStore(path)
    parent = delegation_context()
    ticket = store.admit_child_task(parent, "task")
    assert ticket
    assert store.register_child_start(parent, ticket, "resumed")
    restored = EvidenceStore(path)
    assert restored.register_child_start(parent, ticket, "initial")
    assert restored.register_child_start(parent, ticket, "resumed")
    assert restored.seal_child_task(parent, ticket, "wrong-task") is None
    assert restored.seal_child_task(parent, ticket, "task") == ["initial", "resumed"]
    assert restored.register_child_start(parent, ticket, "initial")
    assert not restored.register_child_start(parent, ticket, "late")
    assert restored.admit_child_task(parent, "another-task") is None
    assert restored.seal_child_task(parent, ticket, "task") == ["initial", "resumed"]


def test_conflicting_target_claim_permanently_loses_seal(tmp_path):
    path = tmp_path / "target"
    store = EvidenceStore(path)
    parent = delegation_context()
    with ThreadPoolExecutor(4) as pool:
        claims = list(
            pool.map(lambda i: EvidenceStore(path).admit_child_task(parent, str(i)), range(4))
        )
    (owner,) = [i for i, token in enumerate(claims) if token is not None]
    ticket = claims[owner]
    assert not store.register_child_start(parent, "wrong-ticket", "forged")
    assert store.register_child_start(parent, ticket, "child")
    assert store.seal_child_task(parent, ticket, str(owner)) is None
    assert not store.register_child_start(parent, ticket, "late")


def test_target_cannot_seal_unseen_run_or_change_context(tmp_path, monkeypatch):
    from ksadk.observability.evidence_store import authoritative_child_ledger_enabled

    monkeypatch.delenv("KSADK_EVIDENCE_AUTHORITATIVE_CHILD_LEDGER", raising=False)
    assert not authoritative_child_ledger_enabled()
    monkeypatch.setenv("KSADK_EVIDENCE_AUTHORITATIVE_CHILD_LEDGER", "true")
    assert authoritative_child_ledger_enabled()
    store = EvidenceStore(tmp_path / "target")
    parent = delegation_context()
    ticket = store.admit_child_task(parent, "task")
    changed = {**parent, "root_span_id": "c" * 16}
    assert not store.register_child_start(changed, ticket, "forged")
    assert store.seal_child_task(parent, ticket, "task") is None
    assert not store.register_child_start(parent, ticket, "late")


def test_finish_and_close_commit_together_or_rollback(tmp_path):
    path = tmp_path / "terminal"
    store = EvidenceStore(path)
    stream = started(store)
    args = dict(
        data={"status": "completed", "output_ref": None},
        fact_key="finish",
        coverage=COVERAGE,
        output_value=None,
    )
    with pytest.raises(ValueError):
        store.finish_and_close(stream, **args, close_gaps=[{"code": "missing_fields"}])
    assert [e["event_type"] for e in EvidenceStore(path).events(stream)] == ["run.started"]
    first = store.finish_and_close(stream, **args)
    assert EvidenceStore(path).finish_and_close(stream, **args) == first
    finish, closed = store.events(stream)[-2:]
    assert finish["event_type"] == "run.finished" and closed["data"]["final_seq"] == 3
    assert finish["data"]["output_ref"]["span_ref"] == finish["evidence_span"]
    with pytest.raises(ValueError, match="conflict"):
        store.finish_and_close(stream, **{**args, "output_value": 1})


@pytest.mark.parametrize("atomic_finish", [False, True])
def test_persisted_gap_caps_coverage_after_restart(tmp_path, atomic_finish):
    path = tmp_path / "journal"
    store = EvidenceStore(path)
    stream = started(store)
    gap = {"code": "external_delegate", "path": "/calls/123", "detail": "External URL delegate"}
    store.record_gap(stream, gap, dimensions=("child_link",))
    store.record_gap(stream, gap, dimensions=("result_received", "child_link"))
    with pytest.raises(ValueError):
        store.record_gap(stream, gap, dimensions=["other"])
    recovered = EvidenceStore(path)
    levels = {**COVERAGE, "result_received": "unsupported"}
    if atomic_finish:
        recovered.finish_and_close(
            stream,
            data={"status": "completed"},
            fact_key="done",
            output_value=None,
            coverage=levels,
            close_gaps=[gap],
        )
    else:
        recovered.close_run(stream, levels)
    closed = recovered.events(stream)[-1]
    assert closed["missing_evidence"].count(gap) == 1
    assert closed["data"]["coverage"] == {**levels, "child_link": "partial"}
    with pytest.raises(ValueError, match="closed"):
        recovered.record_gap(stream, gap)


def test_deferred_close_survives_restart_and_replay_does_not_extend_grace(tmp_path, monkeypatch):
    path = tmp_path / "journal"
    store = EvidenceStore(path)
    stream = started(store)
    gap = {"code": "async_pending", "path": "/call", "detail": "Waiting for a local callback"}
    levels = {**COVERAGE, "result_consumed": "unsupported"}
    args = dict(
        data={"status": "completed"},
        fact_key="finish",
        coverage=levels,
        close_gaps=[gap],
        output_value="ok",
    )
    monkeypatch.setattr("ksadk.observability.evidence_store.time.time", lambda: 100)
    finish = store.defer_close(stream, **args)
    assert finish["event_id"] == store.fact(stream, "finish")["event_id"]
    recovered = EvidenceStore(path)
    monkeypatch.setattr("ksadk.observability.evidence_store.time.time", lambda: 399)
    assert recovered.defer_close(stream, **args) == finish
    assert recovered.close_expired("local", "test") == 0
    monkeypatch.setattr("ksadk.observability.evidence_store.time.time", lambda: 400)
    assert recovered.close_expired("local", "unrelated") == 0
    assert recovered.close_expired("local", "test") == 1
    assert recovered.close_expired("local", "test") == 0
    assert recovered.defer_close(stream, **args) == finish
    closed = recovered.events(stream)[-1]
    assert closed["data"]["final_seq"] == 3
    assert closed["data"]["coverage"] == {
        **dict.fromkeys(COVERAGE, "partial"),
        "result_consumed": "unsupported",
    }
    assert gap in closed["missing_evidence"]
    assert any(g["code"] == "close_window_expired" for g in closed["missing_evidence"])


@pytest.mark.parametrize("declared", ["complete", "unsupported"])
def test_early_close_preserves_hook_and_declared_ceiling(tmp_path, declared):
    path = tmp_path / "journal"
    store = EvidenceStore(path)
    stream = started(store)
    store.observe_model_inputs(stream)
    store.defer_close(
        stream,
        data={"status": "failed"},
        output_value=None,
        fact_key="finish",
        coverage={**COVERAGE, "business_spans": "partial", "result_consumed": "unsupported"},
    )
    store = EvidenceStore(path)
    store.close_run(stream, {**COVERAGE, "result_consumed": declared})
    closed = store.events(stream)[-1]
    assert closed["data"]["coverage"]["result_consumed"] == "partial"
    assert closed["data"]["coverage"]["business_spans"] == "partial"
    assert not any(g["code"] == "close_window_expired" for g in closed["missing_evidence"])
    assert store.close_expired("local", "test") == 0


def test_invalid_close_intent_rolls_back_result(tmp_path):
    store = EvidenceStore(tmp_path / "journal")
    stream = started(store)
    with pytest.raises(ValueError):
        store.defer_close(
            stream,
            data={"status": "completed"},
            output_value=None,
            fact_key="finish",
            coverage=COVERAGE,
            close_gaps=[{"code": "bad"}],
        )
    assert store.fact(stream, "finish") is None
