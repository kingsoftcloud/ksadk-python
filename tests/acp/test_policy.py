"""Fail closed on unknown interaction contracts and unconfirmed cancellation."""

import asyncio
import json
from types import SimpleNamespace

import pytest

acp = pytest.importorskip("acp")

from ksadk.acp.agent import LocalAgent  # noqa: E402
from ksadk.acp.turn import Turn, _review  # noqa: E402
from ksadk.interaction.contracts import InteractionPresentation  # noqa: E402
from ksadk.kernel import ingress  # noqa: E402


def record(*, names=("save",), args=None, **extra):
    return SimpleNamespace(
        kind="approval",
        status="pending",
        presentation=InteractionPresentation(
            title=names[0] if len(names) == 1 else f"确认 {len(names)} 项工具操作",
            description=json.dumps({"arguments": {} if args is None else args, **extra}),
        ),
        native_target={
            "approval_contract": {
                "kind": "langchain_hitl",
                "actions": list(names),
                "allowed_decisions": [["approve", "reject"] for _ in names],
            }
        },
    )


def test_review_checks_every_action_and_never_offers_an_unsupported_choice():
    actions = [{"name": name, "args": {}} for name in ["save", "notify"]]
    batch = record(names=("save", "notify"), args={"actions": actions})
    assert _review(batch)[1] == {"actions": actions}
    batch.native_target["approval_contract"]["allowed_decisions"][-1] = ["reject"]
    with pytest.raises(ValueError):
        _review(batch)
    for bad in (
        record(names=("notify", "save"), args={"actions": actions}),
        record(names=("save", "notify"), args={"actions": actions[:1]}),
        record(args=[], risk="high"),
        record(previewTruncated=True),
        record(risk="unknown"),
        record(unrecognized="review this warning"),
    ):
        with pytest.raises(ValueError):
            _review(bad)


def test_visible_legacy_preview_does_not_permit_acp_approval():
    from ksadk.events.canonical import ApprovalRequest
    from ksadk.kernel.approval_presentation import approval_presentation

    detail = {"kind": "legacy_review", "action_requests": [{"name": "inspect", "args": {}}]}
    shown = approval_presentation(ApprovalRequest(kind="tool", detail=detail))
    assert shown.title == "inspect"
    record = SimpleNamespace(native_target={}, presentation=shown, kind="approval", status="pending")
    with pytest.raises(ValueError, match="Unsupported interaction"):
        _review(record)


async def test_approval_truth_survives_a_later_cancel():
    updates = []

    async def update(session_id, update):
        updates.append(update)

    turn = Turn("local", None, None, SimpleNamespace(session_update=update))
    turn.decisions["one"] = "approve"
    turn.stopping = True
    await turn._finish_permission("one", "approved")
    await turn._finish_permission("one", "cancelled")
    assert [(u.tool_call_id, u.status) for u in updates] == [("one", "completed")]


@pytest.fixture
def stalled_subscription(monkeypatch):
    started = asyncio.Event()

    async def accept(command, *, permit):
        return SimpleNamespace(status="accepted", accepted_seq=1, command_id=command.command_id)

    async def stalled(*args, **kwargs):
        started.set()
        await asyncio.Event().wait()
        yield

    monkeypatch.setattr(ingress, "submit_command", accept)
    monkeypatch.setattr(ingress, "subscribe_projected", stalled)
    monkeypatch.setattr(Turn, "cancel_timeout", 0.05)
    return started


async def test_active_cancellation_has_a_bounded_drain_even_without_a_terminal(
    stalled_subscription,
):
    turn = Turn("local", None, None, None)
    task = asyncio.create_task(turn.run("hello"))
    await stalled_subscription.wait()
    await turn.cancel()
    async with asyncio.timeout(2):
        with pytest.raises(TimeoutError):
            await task


async def test_close_does_not_confirm_an_unobserved_stop(stalled_subscription, tmp_path):
    agent = LocalAgent(tmp_path.resolve(), None, None)
    agent.on_connect(None)
    await agent.initialize(1)
    sid = (await agent.new_session(str(tmp_path))).session_id
    async with asyncio.timeout(2):
        prompt = asyncio.create_task(agent.prompt(sid, [acp.schema.TextContentBlock(text="hi")]))
        await stalled_subscription.wait()
        results = await asyncio.gather(prompt, agent.close_session(sid), return_exceptions=True)
        assert all(isinstance(e, acp.RequestError) and e.code == -32603 for e in results)
        assert sid not in agent.sessions


async def test_close_waits_for_in_flight_resume_before_releasing_ownership(tmp_path):
    reading, finish = asyncio.Event(), asyncio.Event()
    released = []

    async def resume(sid):
        reading.set()
        await finish.wait()

    storage = SimpleNamespace(resume=resume, release=released.append, save_history=False)
    agent = LocalAgent(tmp_path.resolve(), None, None, storage)
    await agent.initialize(1)
    async with asyncio.timeout(2):
        pending = asyncio.create_task(agent.resume_session("sid", str(tmp_path)))
        await reading.wait()
        close = asyncio.create_task(agent.close_session("sid"))
        await asyncio.sleep(0)
        assert not close.done() and not released
        with pytest.raises(acp.RequestError):
            await agent.prompt("sid", [acp.schema.TextContentBlock(text="hi")])
        finish.set()
        await close
        with pytest.raises(acp.RequestError) as error:
            await pending
        assert error.value.code == -32002
        assert released == ["sid"] and "sid" not in agent.sessions
