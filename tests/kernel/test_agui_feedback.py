from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from ksadk.conversations.message_projection import project_session_messages
from ksadk.events.canonical import ItemCompleted, ItemStarted, RunCompleted
from ksadk.events.canonical_store import RuntimeEventStore, runtime_event_to_session_event
from ksadk.kernel.contracts import ControlSource
from ksadk.kernel.feedback import FeedbackTarget, feedback_target
from ksadk.server.routes.history_feedback import annotate_feedback
from ksadk.server.routes.projection import _event_to_action_payload
from tests.kernel.control_harness import AGENT, FakeAdapter, command, kernel_stack

BASE = dict(schema_version=2, timestamp=1., run_id="run", scope_id="root",
            source={"framework": "langgraph", "metadata": {"ksadk_feedback": {"version": 1, "assistant_seq": 7}}})


def answer(seq, text="reply", **kw):
    return ItemCompleted(**(BASE | dict(event_id=str(seq), seq=seq, item_id=str(seq), item_kind="message",
                                       snapshot={"parts": [{"content_type": "text", "text": text, "part_id": "p"}]}) | kw))


def done(**kw):
    return RunCompleted(**(BASE | dict(event_id="done", seq=12, status="completed", output_refs=()) | kw))


def test_only_referenced_visible_final_text_wins():
    tracker = FeedbackTarget("run", True)
    tracker.observe(ItemStarted(**BASE, seq=1, event_id="start", item_id="4", item_kind="message", phase="commentary"))
    for item in [answer(2), answer(3), answer(4), answer(5, " "), answer(6, item_kind="tool_result"),
                 answer(7, source={"framework": "adk", "metadata": {"visibility": "internal"}}),
                 answer(8, scope_id="child", parent_scope_id="root"), answer(9, item_kind="reasoning")]:
        tracker.observe(item)
    ref = lambda i, scope="root", part="p": dict(scope_id=scope, item_id=str(i), part_id=part)
    for refs, expected in [((), 3), ([ref(3), ref(2), ref(4)], 2), ([ref(8, "child")], 8),
                           ([ref(2, part="other"), ref(5), ref(6), ref(7), ref(9)], None)]:
        terminal = tracker.prepare(done(output_refs=refs))
        assert feedback_target(terminal.model_dump(), 12) == expected
    for event in [tracker.prepare(done(parent_scope_id="root")), FeedbackTarget("run", False).prepare(done()),
                  FeedbackTarget("other", True).prepare(done()), tracker.prepare(answer(4))]:
        assert "ksadk_feedback" not in event.source.metadata


@pytest.mark.parametrize("explicit", [True, False])
async def test_real_worker_uses_persisted_seq_and_history_recovers_across_pages(explicit):
    class Adapter(FakeAdapter):
        async def stream(self, handle):
            yield answer(0)
            if explicit:
                yield done(seq=0)

    stack = await kernel_stack(adapter=Adapter())
    lease = await stack.lease()
    cmd = command(idempotency_key="agui-fb", content="hello")
    cmd = cmd.model_copy(update={"source": ControlSource(kind="agui", ref="req"),
                                 "payload": {**cmd.payload, "runtime_options": {"ag-ui": {"request_digest": "a" * 64}}}})
    await stack.kernel.submit(cmd, permit=stack.permit("enqueue"))
    from ksadk.kernel.worker import AgentKernelWorker
    worker = AgentKernelWorker(stack.store, adapter_factory=lambda: stack.adapter, session_events=stack.events)
    result = await worker.run_once(AGENT, lease)
    assert result.outcome == "completed"
    history = await RuntimeEventStore(stack.events, session_id="s1").list("s1", run_id=result.run_id)
    item, last = history[-2:]
    assert feedback_target(last.model_dump(), last.seq) == item.seq > 0
    row = _event_to_action_payload(runtime_event_to_session_event("s1", item))
    service = SimpleNamespace(query_events=AsyncMock(return_value=[runtime_event_to_session_event("s1", last)]))
    end = _event_to_action_payload(runtime_event_to_session_event("s1", last))
    assert project_session_messages([row, end], session_id="s1")[0]["ResponseId"] == last.run_id
    assert "response_id" not in row["Metadata"]
    await annotate_feedback([row], service, "s1", last.seq)
    assert row["Metadata"]["response_id"] == last.run_id
    assert project_session_messages([row], session_id="s1")[0]["ResponseId"] == last.run_id


@pytest.mark.parametrize(
    ("source", "owner", "attachment", "expected"),
    [
        ("responses", True, False, True),
        ("responses", False, False, False),
        ("agui", True, True, True),  # RunAgent attachment preparation uses this internal source.
        ("agui", True, False, False),  # Native AG-UI must still carry its admission digest.
        ("agui", False, True, False),
        ("agui", True, "user", True),
        ("agui", False, "user", False),
        ("agui", True, "assistant", False),
        ("agui", True, "history", False),
        ("system", True, True, False),
    ],
)
async def test_runagent_feedback_requires_hosted_chat(source, owner, attachment, expected):
    from ksadk.kernel.worker import AgentKernelWorker

    class Adapter(FakeAdapter):
        async def stream(self, handle):
            yield answer(0)
            yield done(seq=0)

    adapter = Adapter()
    adapter.runtime.runtime_type = "langgraph"
    stack = await kernel_stack(adapter=adapter)
    lease = await stack.lease()
    payload = {"content": "hello"}
    if owner:
        payload["invocation_identity"] = {
            "identity_namespace": "kscloud-iam", "tenant_id": "test-tenant",
            "subject_type": "user", "subject_id": "test-user",
        }
    if attachment:
        payload.update(content=[{"type": "input_file", "file_id": "example"}],
                       runtime_options={"conversation": {}})
    if isinstance(attachment, str):
        blocks = [{"type": "input_text", "text": "review"}, *payload["content"]]
        if attachment == "history":
            payload["content"] = [{"role": "user", "content": blocks}, {"role": "user", "content": "next"}]
        else:
            payload["content"] = [{"role": attachment, "content": blocks}]
    cmd = command(payload=payload).model_copy(update={"source": ControlSource(kind=source, ref="test")})
    from ksadk.kernel.conversation_input import is_hosted_responses_chat

    assert is_hosted_responses_chat(cmd, "langgraph", payload.get("runtime_options", {})) is expected
    if attachment == "assistant":  # Invalid chat input must not start a worker.
        return
    await stack.kernel.submit(cmd, permit=stack.permit("enqueue"))
    worker = AgentKernelWorker(stack.store, adapter_factory=lambda: adapter, session_events=stack.events)
    result = await worker.run_once(AGENT, lease)
    assert result.outcome == "completed"
    rows = await RuntimeEventStore(stack.events, session_id="s1").list("s1", run_id=result.run_id)
    item, last = rows[-2:]
    assert feedback_target(last.model_dump(), last.seq) == (item.seq if expected else None)
