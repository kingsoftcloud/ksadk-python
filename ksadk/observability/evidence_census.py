"""Reconcile independent A2A inventories in the evidence close transaction."""

from __future__ import annotations

from collections import Counter, defaultdict


def check_census(db, stream_id, manifest, incomplete):
    if any(item["child_enumeration"] != "complete" for item in manifest):
        incomplete(
            "child_link",
            "child_enumeration_incomplete",
            "/data/delegation_manifest",
            "At least one attempt lacks a sealed child run list.",
        )
    missing_root = db.execute(
        "SELECT 1 FROM ev_attempt a, json_each(a.children) child "
        "WHERE a.stream_id=? AND a.requires_peer_roots=1 AND NOT EXISTS ("
        "SELECT 1 FROM ev_fact f WHERE f.stream_id=a.stream_id "
        "AND f.event_type='a2a.child_run.linked' "
        "AND json_extract(f.event,'$.delegation_ref')=a.ref "
        "AND json_extract(f.event,'$.data.child_run.run_id')=child.value) LIMIT 1",
        (stream_id,),
    ).fetchone()
    if missing_root:
        incomplete(
            "child_link",
            "peer_child_receipt_missing",
            "/data/delegation_manifest",
            "A sealed peer roster includes a run without a verified business root.",
        )

    requested = {
        row[0]
        for row in db.execute("SELECT call_id FROM ev_managed_call WHERE stream_id=?", (stream_id,))
    }
    registered = {item["delegation_ref"]["call_id"] for item in manifest}
    attempts = Counter(
        row[0] for row in db.execute("SELECT ref FROM ev_attempt WHERE stream_id=?", (stream_id,))
    )
    expected = defaultdict(set)
    for ref, output_id in db.execute(
        "SELECT ref,output_id FROM ev_expected_output WHERE stream_id=?", (stream_id,)
    ):
        expected[ref].add(output_id)

    starts, finishes = Counter(), Counter()
    completed = set()
    received = defaultdict(list)
    observed = set()
    for kind, ref, status, output_id in db.execute(
        "SELECT event_type, json_extract(event,'$.delegation_ref'), "
        "json_extract(event,'$.data.status'), json_extract(event,'$.data.output_id') "
        "FROM ev_fact WHERE stream_id=? AND event_type LIKE 'a2a.%' "
        "AND NOT (event_type='a2a.child_run.linked' "
        "AND json_extract(event,'$.producer.role')='child')",
        (stream_id,),
    ):
        observed.add(ref)
        if kind == "a2a.delegation.started":
            starts[ref] += 1
        elif kind == "a2a.delegation.finished":
            finishes[ref] += 1
            if status == "completed":
                completed.add(ref)
        elif kind == "a2a.result.received":
            received[ref].append(output_id)

    if (
        not requested.issubset(registered)
        or starts != attempts
        or finishes != attempts
        or (observed | set(expected)) != attempts.keys()
    ):
        for dimension in ("delegation", "result_received"):
            incomplete(
                dimension,
                "attempt_evidence_incomplete",
                "/data/local_attempt_count",
                "A2A tool calls, registered attempts and start or finish events disagree.",
            )

    # One canonical item may contain multiple parts. Its single receipt must match
    # this attempt, even when body capture is disabled or only some items arrived.
    if (
        not completed.issubset(received)
        or any(set(received[ref]) != ids for ref, ids in expected.items())
        or any(len(ids) != len(set(ids)) for ids in received.values())
    ):
        incomplete(
            "result_received",
            "result_evidence_incomplete",
            "/data/coverage/result_received",
            "A completed attempt lacks a reply or the recorded outputs differ from the inventory.",
        )
