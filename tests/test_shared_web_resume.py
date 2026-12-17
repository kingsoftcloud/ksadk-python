"""Responses continuation through the local run ledger, without a model."""

import asyncio
import json
from types import SimpleNamespace

import pytest

from ksadk.studio.contracts import RunRecord, RunStatus
from ksadk.studio.errors import StudioError
from ksadk.studio.run_service import StudioRunService
from ksadk.studio.shared_web import StudioSharedWebBridge
from ksadk.studio.workspace import Workspace


def scenario(root, *, outcome=RunStatus.WAITING_INPUT, second_call="call_second"):
    decisions = []

    async def submit(handle, payload):
        decisions.append((payload.call_id, payload.data["decision"]))

    service = StudioRunService(
        Workspace(root),
        SimpleNamespace(
            is_attached=lambda _: True,
            submit=submit,
            attached_capabilities=lambda _: SimpleNamespace(
                child_input=None, child_promotion=None, child_cancellation=None
            ),
        ),
    )
    store = service.event_store
    store.create(
        RunRecord(
            id="run_demo",
            session_id="session_demo",
            agent_id="demo",
            build_id="build",
            trace_id="trace",
            input="review",
            status=RunStatus.WAITING_INPUT,
        )
    )
    service._active_handles["run_demo"] = object()

    def request(key):
        service._waiting_modes["run_demo"] = "live"
        run = store.get("run_demo")
        run.status = RunStatus.WAITING_INPUT
        store.append_record_events(
            run,
            [
                (
                    "a2ui.interaction",
                    {
                        "interactionId": key,
                        "callId": "call_first" if key == "first" else second_call,
                        "kind": "approval",
                        "revision": 1,
                        "detail": {
                            "name": "check",
                            "risk": "high",
                            "args": {"step": key, "token": "private-marker"},
                            "checkpoint": "private-marker",
                        },
                        "runId": run.id,
                    },
                )
            ],
        )

    request("first")

    async def advance(*args, **kwargs):
        before = len(decisions)
        receipt = await service_submit(*args, **kwargs)
        if len(decisions) == before:
            return receipt
        run = store.get("run_demo")
        if len(decisions) == 1:
            store.append(
                run.id,
                "tool.completed",
                {
                    "callId": "call_first",
                    "tool": "review",
                    "output": "checked",
                },
            )
            store.append(run.id, "message.delta", {"text": "Step 1 done"})
            if outcome == RunStatus.WAITING_INPUT:
                request("second")
            else:
                run.status = outcome
                store.save(run)
        else:
            run.status = RunStatus.COMPLETED
            run.output = "Review complete"
            store.save(run)

        return receipt

    service_submit = service.submit_interaction
    service.submit_interaction = advance
    bridge = StudioSharedWebBridge(
        SimpleNamespace(
            event_store=store,
            run_service=service,
            workspace=service.workspace,
        )
    )
    return bridge, decisions


def resume(key, approve=True):
    return dict(
        previous_response_id="run_demo" if key == "first" else "resp_first",
        response_id=f"resp_{key}",
        resume_input={
            "type": "mcp_approval_response",
            "approval_request_id": key,
            "approve": approve,
        },
    )


async def collect(stream):
    async with asyncio.timeout(2):
        return [
            json.loads(frame.split("data: ", 1)[1])
            async for frame in stream
            if not frame.startswith(":")
        ]


@pytest.mark.asyncio
async def test_two_decisions(tmp_path):
    bridge, decisions = scenario(tmp_path)
    first = await collect(bridge.stream_response_resume(**resume("first")))
    assert first[-1]["type"] == "response.incomplete"
    assert first[-1]["response"]["output"][-1]["id"] == "second"
    assert first[-1]["response"]["output"][-1]["risk"] == "high"
    assert "private-marker" not in json.dumps(first)
    assert first[-1]["response"]["output"][0]["content"][0]["text"] == "Step 1 done"
    assert [f["item"]["output"] for f in first if f["type"] == "response.output_item.done"] == [
        "checked"
    ]
    second = await collect(bridge.stream_response_resume(**resume("second", False)))
    assert second[-1]["response"]["output"][0]["content"][0]["text"] == "Review complete"
    assert decisions == [("call_first", "approve"), ("call_second", "reject")]


@pytest.mark.asyncio
async def test_slow_reader_does_not_reopen_a_decided_wait(tmp_path):
    bridge, decisions = scenario(tmp_path)
    stream = bridge.stream_response_resume(**resume("first"))
    async with asyncio.timeout(2):
        async for frame in stream:
            if "response.output_text.delta" in frame:
                break
        result = await bridge.invoke_response_resume(**resume("second"))
        assert result["status"] == "completed"
        tail = await collect(stream)
    assert tail[-1]["type"] == "response.completed"
    assert tail[-1]["response"]["output"][0]["content"][0]["text"] == "Review complete"
    assert not any(f.get("item", {}).get("type") == "mcp_approval_request" for f in tail)
    assert decisions == [("call_first", "approve"), ("call_second", "approve")]


@pytest.mark.asyncio
async def test_http_resume_checks_owner_and_replays_the_receipt(tmp_path, monkeypatch):
    from httpx import ASGITransport, AsyncClient

    from ksadk.studio import api

    bridge, decisions = scenario(tmp_path)
    bridge.studio.dsh_capabilities = SimpleNamespace()
    monkeypatch.setattr(api, "__file__", str(tmp_path / "api.py"))
    app = api.create_studio_app(tmp_path, service=bridge.studio)
    headers = {
        "X-AgentKit-Session": app.state.session_token,
        "X-CSRF-Token": app.state.csrf_token,
    }
    body = {
        "input": [resume("first")["resume_input"]],
        "previous_response_id": "run_demo",
        "metadata": {"invocation_id": "resp_first", "agent_id": "demo", "session_id": "other"},
    }
    async with AsyncClient(transport=ASGITransport(app), base_url="http://127.0.0.1") as client:
        assert (await client.get("/studio-shell/", headers=headers)).status_code == 404
        assert (await client.get("/static/index.html", headers=headers)).status_code == 404
        wrong = await client.post("/v1/responses", headers=headers, json=body)
        assert wrong.status_code == 404
        assert decisions == []
        body["metadata"]["session_id"] = "session_demo"
        first = await client.post("/v1/responses", headers=headers, json=body)
        assert first.status_code == 200
        assert first.json()["status"] == "incomplete"
        assert first.json()["output"][-1]["id"] == "second"
        repeated = await client.post("/v1/responses", headers=headers, json=body)
        assert repeated.json() == first.json()
        assert decisions == [("call_first", "approve")]


@pytest.mark.asyncio
async def test_snapshot_wait(tmp_path):
    bridge, _ = scenario(tmp_path)
    async with asyncio.timeout(2):
        result = await bridge.invoke_response_resume(**resume("first"))
        assert result["status"] == "incomplete"
        assert result["output"][-1]["id"] == "second"


@pytest.mark.asyncio
async def test_same_receipt_retry_does_not_consume_the_next_wait(tmp_path):
    bridge, decisions = scenario(tmp_path)
    original = await bridge.invoke_response_resume(**resume("first"))
    repeated = await bridge.invoke_response_resume(**resume("first"))
    assert original == repeated
    with pytest.raises(StudioError) as failure:
        await bridge.invoke_response_resume(**resume("first", approve=False))
    assert failure.value.code == "INTERACTION_IDEMPOTENCY_CONFLICT"
    assert decisions == [("call_first", "approve")]
    assert bridge.studio.event_store.get("run_demo").status == RunStatus.WAITING_INPUT


@pytest.mark.asyncio
async def test_reused_call_id_is_not_permission_to_decide_a_new_request(tmp_path):
    bridge, decisions = scenario(tmp_path, second_call="call_first")
    legacy = resume("first")
    legacy["resume_input"]["approval_request_id"] = "call_first"
    await bridge.invoke_response_resume(**legacy)
    with pytest.raises(StudioError):
        await bridge.invoke_response_resume(**{**legacy, "response_id": "resp_late"})
    assert len(decisions) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "field,value", [("approve", "false"), ("approve", None), ("approval_request_id", "")]
)
async def test_missing_or_ambiguous_consent_fails_closed(tmp_path, field, value):
    bridge, decisions = scenario(tmp_path)
    args = resume("first")
    args["resume_input"][field] = value
    frames = await collect(bridge.stream_response_resume(**args))
    assert [frame["type"] for frame in frames] == ["response.failed"]
    assert not decisions


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "status",
    [
        RunStatus.PAUSED,
        RunStatus.INTERRUPTED,
        RunStatus.CANCELLED,
        RunStatus.FAILED,
        RunStatus.TIMED_OUT,
    ],
)
async def test_resume_publishes_exactly_one_matching_stop(tmp_path, status):
    bridge, decisions = scenario(tmp_path, outcome=status)
    frames = await collect(bridge.stream_response_resume(**resume("first")))
    terminal = {
        RunStatus.CANCELLED: "response.cancelled",
        RunStatus.FAILED: "response.failed",
        RunStatus.TIMED_OUT: "response.failed",
    }.get(status, "response.incomplete")
    assert [
        frame["type"]
        for frame in frames
        if frame["type"]
        in {
            "response.failed",
            "response.incomplete",
            "response.cancelled",
            "response.completed",
        }
    ] == [terminal]
    assert len(decisions) == 1


@pytest.mark.asyncio
async def test_observer_disconnect_keeps_execution_and_does_not_poll_old_runs(
    tmp_path, monkeypatch
):
    bridge, decisions = scenario(tmp_path, outcome=RunStatus.RUNNING)
    service = bridge.studio.run_service
    reads = 0
    events = service.events

    async def count(*args, **kwargs):
        nonlocal reads
        reads += 1
        return await events(*args, **kwargs)

    monkeypatch.setattr(service, "events", count)
    monkeypatch.setattr(
        bridge.studio.event_store,
        "list_runs",
        lambda **_: pytest.fail("must only read the admitted run"),
    )
    before = asyncio.all_tasks()
    stream = bridge.stream_response_resume(**resume("first"))
    try:
        async with asyncio.timeout(3):
            async for frame in stream:
                if frame.startswith(":"):
                    break
    finally:
        await stream.aclose()
    assert not (asyncio.all_tasks() - before)
    assert reads == 1
    assert bridge.studio.event_store.get("run_demo").status == RunStatus.RUNNING
    assert decisions == [("call_first", "approve")]


@pytest.mark.parametrize("agent_id,session_id", [("other", "session_demo"), ("demo", "elsewhere")])
def test_resume_rejects_mismatched_explicit_owner(tmp_path, agent_id, session_id):
    bridge, decisions = scenario(tmp_path)
    with pytest.raises(StudioError) as failure:
        bridge.validate_response_owner("run_demo", agent_id=agent_id, session_id=session_id)
    assert failure.value.status_code == 404
    assert not decisions


@pytest.mark.asyncio
async def test_resume_never_rebinds_another_runs_response(tmp_path):
    bridge, decisions = scenario(tmp_path)
    bridge._response_runs["resp_first"] = "run_unrelated"
    with pytest.raises(StudioError) as failure:
        await bridge.invoke_response_resume(**resume("first"))
    assert failure.value.status_code == 409
    assert not decisions
    assert bridge.resolve_run_reference("resp_first") == "run_unrelated"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "end", ["interaction.expired", "interaction.cancelled", "interaction.resolved"]
)
async def test_expired_interaction_cannot_consume_another_pending_wait(tmp_path, end):
    bridge, decisions = scenario(tmp_path)
    store = bridge.studio.event_store
    store.append("run_demo", end, {"interactionId": "first"})
    store.append(
        "run_demo",
        "a2ui.interaction",
        {
            "interactionId": "other",
            "kind": "approval",
            "revision": 1,
            "callId": "call_other",
        },
    )
    with pytest.raises(StudioError) as failure:
        await bridge.invoke_response_resume(**resume("first"))
    assert failure.value.status_code == 409
    assert not decisions


@pytest.mark.asyncio
async def test_resume_id_cannot_shadow_another_run(tmp_path):
    bridge, decisions = scenario(tmp_path)
    store = bridge.studio.event_store
    store.create(
        store.get("run_demo").model_copy(update={"id": "run_other", "session_id": "other"})
    )
    with pytest.raises(StudioError) as failure:
        await bridge.invoke_response_resume(**{**resume("first"), "response_id": "run_other"})
    assert failure.value.status_code == 409
    assert not decisions
    assert bridge.response_session_id("run_other") == "other"


def test_live_approval_uses_the_same_bounded_preview_as_replay(tmp_path):
    bridge, _ = scenario(tmp_path)
    _, frame = bridge._response_item_event(
        "approval.requested",
        {
            "approvalId": "live",
            "kind": "tool",
            "detail": {
                "name": "review",
                "risk": "critical",
                "checkpoint": "private-marker",
                "args": {"token": "private-marker", "sample": "x" * 5000},
            },
        },
        {},
    )
    assert "private-marker" not in json.dumps(frame)
    assert frame["item"]["risk"] == "critical"
    assert frame["item"]["previewTruncated"] is True
    assert frame["item"]["name"] == "review"
