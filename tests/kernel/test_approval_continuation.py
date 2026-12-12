"""A local approval is a wait, with a preview and a durable run identity."""

import json
from types import SimpleNamespace

import pytest

from ksadk.events.canonical import ApprovalRequest
from ksadk.kernel.approval_presentation import approval_presentation
from ksadk.server.routes import kernel_ingress


def preview(*names):
    return approval_presentation(
        ApprovalRequest(
            kind="tool",
            detail={
                "action_requests": [
                    {
                        "name": name,
                        "args": {"rows": 12, "token": "private-marker"},
                        "description": "private-marker",
                    }
                    for name in names
                ],
                "review_configs": [
                    {"action_name": name, "allowed_decisions": ["approve", "reject"]}
                    for name in names
                ],
                "checkpoint_id": "private-marker",
            },
        )
    )


def test_langchain_review_is_distinguishable_and_redacted():
    first, second = preview("save_review"), preview("summarize")
    assert first.title == "save_review"
    assert second.title == "summarize"
    assert json.loads(first.description)["arguments"] == {"rows": 12, "token": "[REDACTED]"}
    batch = preview("save_review", "summarize")
    assert "save_review" in batch.description and "summarize" in batch.description
    assert "private-marker" not in str([first, second, batch])


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
async def test_foreground_returns_at_approval_boundary(monkeypatch, stream):
    receipt = SimpleNamespace(command_id="cmd", status="accepted", run_id="run-local")

    async def subscribe(session_id, *, trusted, projector):
        request = SimpleNamespace(
            event_type="interaction.requested",
            family="interaction",
            seq=7,
            session_id=session_id,
            run_id=receipt.run_id,
            payload={
                "interaction_id": "second",
                "kind": "approval",
                "request": {"presentation": {"title": "summarize"}},
            },
        )
        yield 7, projector(request)
        pytest.fail("must return the wait before the client can submit its decision")

    monkeypatch.setattr(kernel_ingress.ingress, "subscribe_projected", subscribe)
    monkeypatch.setattr(kernel_ingress.ingress, "receipt_response_headers", lambda _: {})
    params = dict(receipt=receipt, trusted=None, session_id="session")
    if stream:
        response = kernel_ingress.kernel_stream_response(**params, response_id="resp_local")
        frames = [json.loads(chunk.split("data: ")[1]) async for chunk in response.body_iterator]
        assert frames[-1]["type"] == "response.incomplete"
        item = frames[0]["item"]
        assert frames[0]["response_id"] == "resp_local"
    else:
        response = await kernel_ingress.kernel_conversation_turn(
            **params,
            build_payload=lambda text, usage: {"output_text": text},
        )
        data = json.loads(response.body)
        assert data["status"] == "incomplete"
        (item,) = data["output"]
    assert item["id"] == "second"
    assert item["run_id"] == "run-local"
    assert item["type"] == "mcp_approval_request"


@pytest.mark.parametrize("missing", [None, 42, "untyped"])
def test_malformed_review_arguments_do_not_become_a_public_preview(missing):
    preview = approval_presentation(
        ApprovalRequest(
            kind="tool",
            detail={
                "action_requests": [{"name": "example", "args": missing}],
                "review_configs": [{"action_name": "example", "allowed_decisions": ["approve"]}],
            },
        )
    )
    assert json.loads(preview.description)["arguments"] == {}


def test_foreground_output_belongs_to_the_referenced_scope_and_part():
    project = kernel_ingress._new_responses_projector()

    def send(event_type, scope_id="root", **payload):
        return project(
            SimpleNamespace(
                event_type=event_type,
                run_id="main",
                payload={"scope_id": scope_id, "run_id": "main", **payload},
            )
        )

    def put(scope, text):
        send(
            "item.completed",
            scope,
            item_id="same",
            item_kind="message",
            snapshot={
                "parts": [
                    {"part_id": "draft", "text": "hidden draft"},
                    {"part_id": "answer", "text": text},
                ]
            },
        )

    put("root", "one")
    put("child", "two")
    put("sibling", "unrelated")
    refs = [
        {"scope_id": scope, "item_id": "same", "part_id": "answer"} for scope in ["child", "root"]
    ]
    kind, content = send("run.completed", output_refs=refs)
    assert kind == "response.completed"
    assert content["output_text"] == "twoone"


def test_foreground_replacement_and_late_delivery_cannot_corrupt_output():
    project = kernel_ingress._new_responses_projector()

    def send(event_type, **payload):
        return project(
            SimpleNamespace(
                event_type=event_type,
                run_id="main",
                payload={"item_id": "msg", "scope_id": "root", **payload},
            )
        )

    send("item.updated", update={"part_id": "p", "text": "old"})
    send("item.snapshot_replaced", snapshot={"parts": [{"part_id": "p", "text": "v2"}]})
    for event_id in ["a", "a", "b"]:
        send("item.updated", event_id=event_id, update={"part_id": "p", "text": "!"})
    _, content = send("run.completed", output_refs=[{"scope_id": "root", "item_id": "msg"}])
    assert content["output_text"] == "v2!!"


@pytest.mark.parametrize("event_type", ["run.failed", "run.canceled", "run.completed"])
def test_child_terminal_does_not_close_foreground_response(event_type):
    project = kernel_ingress._new_responses_projector()
    assert (
        project(SimpleNamespace(event_type=event_type, payload={"parent_scope_id": "parent"}))
        is None
    )


def test_companion_interrupt_is_not_a_cancellation():
    project = kernel_ingress._new_responses_projector()
    assert (
        project(SimpleNamespace(event_type="run.interrupted", payload={"interaction_id": "next"}))
        is None
    )
    kind, result = project(SimpleNamespace(event_type="run.interrupted", payload={}))
    assert kind == "response.incomplete"
    assert result["incomplete_details"]["reason"] == "interrupted"


def test_approval_response_preserves_bounded_disclosure():
    sample = preview(*(f"action_{index}" for index in range(34)))
    description = json.loads(sample.description)
    description["risk"] = "high"
    description["extra"] = "private-marker"
    _, frame = kernel_ingress._responses_projector(
        SimpleNamespace(
            family="interaction",
            event_type="interaction.requested",
            run_id="run",
            payload={
                "interaction_id": "review",
                "kind": "approval",
                "request": {"presentation": {"description": json.dumps(description)}},
            },
        )
    )
    assert frame["item"]["previewTruncated"] is True
    assert frame["item"]["risk"] == "high"
    assert len(json.loads(frame["item"]["arguments"])["actions"]) == 32
    assert "private-marker" not in json.dumps(frame)


def _response_with_items(*events):
    project = kernel_ingress._new_responses_projector()
    for kind, payload in events:
        project(
            SimpleNamespace(event_type=kind, run_id="run", payload={"item_id": "answer", **payload})
        )
    _, result = project(
        SimpleNamespace(
            event_type="run.completed",
            run_id="run",
            payload={"output_refs": [{"item_id": "answer"}]},
        )
    )
    return result["output_text"]


@pytest.mark.parametrize(
    "late",
    [
        ("item.started", {"event_id": "begin"}),
        ("item.updated", {"event_id": "late", "update": {"text": "stale"}}),
        ("item.snapshot_replaced", {"event_id": "late", "snapshot": {"parts": []}}),
        ("item.completed", {"event_id": "late", "snapshot": {"parts": [{"text": "stale"}]}}),
    ],
)
def test_finished_answer_survives_replayed_starts_and_late_content(late):
    assert (
        _response_with_items(
            ("item.started", {"event_id": "begin"}),
            ("item.completed", {"event_id": "done", "snapshot": {"parts": [{"text": "answer"}]}}),
            late,
        )
        == "answer"
    )


def test_old_snapshot_without_part_ids_keeps_all_text_parts():
    assert (
        _response_with_items(
            ("item.completed", {"snapshot": {"parts": [{"text": "one"}, {"text": "two"}]}})
        )
        == "onetwo"
    )


@pytest.mark.parametrize(
    "extra",
    [
        {"source": {"metadata": {"conversation_visibility": "internal"}}},
        {"source": {"metadata": {"visibility": "hidden"}}},
        {"item_kind": "reasoning"},
        {"item_kind": "data"},
    ],
)
def test_nonpublic_or_nonanswer_content_cannot_become_response_text(extra):
    assert (
        _response_with_items(
            ("item.completed", {**extra, "snapshot": {"parts": [{"text": "private-marker"}]}})
        )
        == ""
    )
