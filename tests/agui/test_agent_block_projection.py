"""The admitted AG-UI stream must retain public remote execution facts."""
import json
from pathlib import Path
from uuid import uuid4

import pytest

from ksadk.agui import hosted
from ksadk.agui._agent_types import _ThreadRun
from ksadk.kernel.contracts import SessionEventEnvelope
from ksadk.runtime.adapter import RunHandle
from tests.agui.test_runtime_adapter import _Adapter, _agent_for, _input


@pytest.mark.parametrize("enabled", [True, False])
async def test_public_runtime_facts_keep_the_original_cursor_and_exclude_hidden_and_foreign_runs(monkeypatch, enabled):
    path = Path(__file__).parents[1] / "a2a/fixtures/remote_agent/v1/a2a_stream_tool_terminal.jsonl"
    frames = [row["payload"] for row in map(json.loads, path.read_text().splitlines())
              if row["kind"] == "runtime_event"]
    hidden = {**frames[1], "event_id": "hidden-item", "source": {
        **frames[1]["source"], "metadata": {"visibility": "hidden", "private_probe": "must-not-reach-ui"}}}
    foreign = {**frames[1], "run_id": "foreign-run", "event_id": "foreign-item"}
    sequence = [frames[0], hidden, foreign, *frames[1:]]

    async def events():
        for index, frame in enumerate(sequence, 1):
            envelope = SessionEventEnvelope(
                event_id=uuid4(), session_id="thread-1", seq=index, timestamp="2026-12-11T00:00:00Z",
                family="runtime", family_version=2, event_type=frame["event_type"],
                run_id=frame["run_id"], payload=frame)
            yield index, envelope

    async def observe(*args):
        return hosted.KernelStream("root-run-1",
            _ThreadRun(RunHandle(run_id="root-run-1", session_id="thread-1", runtime_type="ksadk")),
            events(), lambda key: None, readonly=True)

    monkeypatch.setattr(hosted, "observe", observe)
    request = _input().model_copy(update={"forwarded_props": {
        "ksadk.presentation": {"profile": "agent-block-v1"}} if enabled else {}})
    output = [event async for event in _agent_for(_Adapter())._kernel_run(request, admission={})]
    facts = [event.value for event in output if event.type == "CUSTOM"
             and event.name == "ksadk.session_event" and event.value.get("family") == "runtime"]
    assert output[-1].type == "RUN_FINISHED"
    assert output[-1].outcome.type == "success"
    if enabled:
        assert len(facts) == len(frames)
        assert [fact["seq"] for fact in facts] == [1, *range(4, len(sequence) + 1)]
        assert any(fact["payload"].get("item_id") == "scope-descriptor-1" for fact in facts)
        assert all(fact["run_id"] == "root-run-1" for fact in facts)
        assert "must-not-reach-ui" not in json.dumps(facts)
    else:
        assert facts == []


async def test_interruption_before_native_start_ends_only_the_admitted_stream(monkeypatch):
    async def events():
        for seq, (run_id, state) in enumerate([
            ("foreign", "interrupted"), ("mine", "pending"), ("mine", "interrupted"),
        ], 1):
            yield seq, SessionEventEnvelope(
                event_id=uuid4(), session_id="thread-1", seq=seq, timestamp="2026-12-11T00:00:00Z",
                family="control", family_version=1, event_type="control.run_transition",
                run_id=run_id, payload={"run_id": run_id, "state": state, "fencing_token": 1},
            )
            if seq == 1:
                seen.append("foreign ignored")
        pytest.fail("subscription stayed open after interruption")

    async def observe(*args):
        return hosted.KernelStream("mine",
            _ThreadRun(RunHandle(run_id="mine", session_id="thread-1", runtime_type="ksadk")),
            events(), lambda key: None, readonly=True)

    seen = []
    monkeypatch.setattr(hosted, "observe", observe)
    output = [event async for event in _agent_for(_Adapter())._kernel_run(_input(), admission={})]
    assert seen == ["foreign ignored"]
    assert [event.type for event in output] == ["RUN_STARTED", "RUN_ERROR"]
    assert output[-1].code == "RUN_INTERRUPTED"
