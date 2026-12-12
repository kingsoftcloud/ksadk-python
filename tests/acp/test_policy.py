"""Fail closed on unknown interaction contracts and unconfirmed cancellation."""

import asyncio
import json
from types import SimpleNamespace

import pytest

pytest.importorskip("acp")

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


async def test_active_cancellation_has_a_bounded_drain_even_without_a_terminal(monkeypatch):
    started = asyncio.Event()
    turn = Turn("local", None, None, None)

    async def accept(command, *, permit):
        return SimpleNamespace(status="accepted", accepted_seq=1, command_id=command.command_id)

    async def stalled(*args, **kwargs):
        started.set()
        await asyncio.Event().wait()
        yield

    monkeypatch.setattr(ingress, "submit_command", accept)
    monkeypatch.setattr(ingress, "subscribe_projected", stalled)
    monkeypatch.setattr(turn, "cancel_timeout", 0.05, raising=False)
    task = asyncio.create_task(turn.run("hello"))
    await started.wait()
    await turn.cancel()
    async with asyncio.timeout(2):
        with pytest.raises(TimeoutError):
            await task
