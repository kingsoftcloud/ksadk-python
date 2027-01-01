from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from ksadk.conversations.message_projection import project_session_messages
from ksadk.kernel.history_projection import project_inbox_inputs


def fixture():
    command = SimpleNamespace(command_id="command-1", command_type="enqueue",
        session_id="session-1", agent_instance_id="instance-1", tenant_id="tenant-1",
        payload={"content": "original question", "runtime_options": {"private": "secret-marker"}})
    runtime = SimpleNamespace(config=SimpleNamespace(agent_instance_id="instance-1", tenant_id="tenant-1"),
        kernel_store=SimpleNamespace(
            load_message=AsyncMock(return_value=SimpleNamespace(command=command)),
            load_run=AsyncMock(return_value=SimpleNamespace(session_id="session-1",
                agent_instance_id="instance-1", metadata={"command_id": "command-1"}))))
    accepted = {"EventId": "accepted-1", "SessionId": "session-1", "SeqId": 1,
        "EventType": "control.command_accepted", "Content": {"session_event": {
            "family": "control", "event_type": "control.command_accepted",
            "payload": {"command_type": "enqueue", "command_id": "command-1", "message_id": "message-1"}}}}
    answer = {"EventId": "answer-1", "SessionId": "session-1", "SeqId": 4,
        "InvocationId": "run-1", "EventType": "assistant_message", "Content": {"text": "42"}}
    return runtime, command, [accepted, answer]


@pytest.mark.asyncio
async def test_admitted_input_survives_history_reload_with_original_cursor_and_no_writes():
    runtime, _, events = fixture()
    before = deepcopy(events)
    projected = await project_inbox_inputs(events, runtime=runtime, session_id="session-1")
    messages = project_session_messages(projected)
    assert [message["Role"] for message in messages] == ["user", "assistant"]
    assert messages[0]["Content"]["text"] == "original question"
    assert messages[0]["SeqId"] == 1
    assert messages[0]["InvocationId"] == "run-1"
    assert projected[0]["EventId"] == "accepted-1"
    assert "secret-marker" not in str(messages)
    assert events == before
    # A cursor after acceptance does not replay the input again.
    after = await project_inbox_inputs(events[1:], runtime=runtime, session_id="session-1")
    assert [message["Role"] for message in project_session_messages(after)] == ["assistant"]


@pytest.mark.asyncio
@pytest.mark.parametrize("field", ["session_id", "agent_instance_id", "tenant_id", "command_id", "command_type"])
async def test_inbox_input_does_not_cross_trusted_binding(field):
    runtime, command, events = fixture()
    setattr(command, field, "other")
    result = await project_inbox_inputs(events, runtime=runtime, session_id="session-1")
    assert result == events


@pytest.mark.asyncio
async def test_native_user_history_is_not_duplicated():
    runtime, _, events = fixture()
    events.insert(1, {"EventId": "native-user", "SessionId": "session-1", "SeqId": 2,
        "InvocationId": "run-1", "EventType": "user_message", "Content": {"text": "native input"}})
    result = await project_inbox_inputs(events, runtime=runtime, session_id="session-1")
    users = [message for message in project_session_messages(result) if message["Role"] == "user"]
    assert len(users) == 1
    assert users[0]["Content"]["text"] == "native input"
    # Acceptance and native input are one pagination group. Otherwise the
    # older page projects acceptance as a second copy of the same question.
    assert users[0]["StartSeqId"] == events[0]["SeqId"]


@pytest.mark.asyncio
async def test_native_input_pagination_does_not_reemit_its_acceptance(monkeypatch):
    import httpx

    from ksadk.server.composition import configure_runtime_app
    from ksadk.server.factory import RuntimeAppConfig, create_runtime_app
    from ksadk.sessions.base import SessionEvent
    from ksadk.sessions.in_memory import InMemorySessionService

    runtime, _, events = fixture()
    monkeypatch.setattr("ksadk.kernel.bootstrap.get_agent_kernel_runtime", lambda: runtime)
    service = InMemorySessionService()
    await service.create_session(agent_id="agent-1", user_id="user", session_id="session-1")
    rows = [
        {"EventId": "older", "InvocationId": "older-run", "EventType": "user_message",
         "Content": {"text": "original question"}},
        events[0],
        {"EventId": "native", "InvocationId": "run-1", "EventType": "user_message",
         "Content": {"text": "original question"}},
        events[1],
    ]
    for row in rows:
        await service.append_event("session-1", SessionEvent(
            id=row["EventId"], session_id="session-1", event_type=row["EventType"],
            invocation_id=row.get("InvocationId"), content=row["Content"],
        ))
    # The old run is unrelated even though its input text is identical.
    current = runtime.kernel_store.load_run.return_value
    runtime.kernel_store.load_run.side_effect = (
        lambda run_id: current if run_id == "run-1" else None
    )
    app = create_runtime_app(RuntimeAppConfig(
        route_groups={"sessions"}, session_service_provider=lambda: service,
    ), configure_runtime_app)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        request = {"AgentId": "agent-1", "SessionId": "session-1", "Limit": 1}
        response = await client.post("/agentengine/api/v1/ListSessionMessages", json=request)
        first = response.json()["Data"]
        response = await client.post("/agentengine/api/v1/ListSessionMessages", json={
            **request, "BeforeSeqId": first["NextCursor"],
            "HistoryEpoch": first["HistoryEpoch"], "CursorSource": first["CursorSource"],
            "SnapshotSeqId": first["SnapshotSeqId"],
        })
        assert response.status_code == 200, response.text
        older = response.json()["Data"]
    users = [m for m in [*older["Messages"], *first["Messages"]] if m["Role"] == "user"]
    assert [m["MessageId"] for m in users] == ["older", "native"]
    assert first["NextCursor"] == 2


@pytest.mark.asyncio
async def test_legacy_non_kernel_history_remains_unchanged():
    _, _, events = fixture()
    assert await project_inbox_inputs(events, runtime=None, session_id="session-1") is events


@pytest.mark.asyncio
async def test_session_messages_route_reads_input_and_keeps_event_log_unchanged(monkeypatch):
    import httpx
    from ksadk.server.composition import configure_runtime_app
    from ksadk.server.factory import RuntimeAppConfig, create_runtime_app
    from ksadk.sessions.base import SessionEvent
    from ksadk.sessions.in_memory import InMemorySessionService

    runtime, _, events = fixture()
    monkeypatch.setattr("ksadk.kernel.bootstrap.get_agent_kernel_runtime", lambda: runtime)
    service = InMemorySessionService()
    await service.create_session(agent_id="agent-1", user_id="user", session_id="session-1")
    for event in events:
        await service.append_event("session-1", SessionEvent(
            id=event["EventId"], session_id="session-1", event_type=event["EventType"],
            invocation_id=event.get("InvocationId"), content=event["Content"],
        ))
    before = await service.get_events("session-1")
    app = create_runtime_app(RuntimeAppConfig(
        route_groups={"sessions"}, session_service_provider=lambda: service,
    ), configure_runtime_app)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        response = await client.post("/agentengine/api/v1/ListSessionMessages",
            json={"AgentId": "agent-1", "SessionId": "session-1"})
        assert response.status_code == 200, response.text
        messages = response.json()["Data"]["Messages"]
        assert [message["Role"] for message in messages] == ["user", "assistant"]
        assert messages[0]["Content"]["text"] == "original question"
        assert messages[0]["SeqId"] == before[0].seq_id
        denied = await client.post("/agentengine/api/v1/ListSessionMessages",
            json={"AgentId": "other-agent", "SessionId": "session-1"})
        assert denied.status_code == 404
    after = await service.get_events("session-1")
    assert [event.model_dump() if hasattr(event, "model_dump") else vars(event) for event in after] == [
        event.model_dump() if hasattr(event, "model_dump") else vars(event) for event in before]

@pytest.mark.asyncio
async def test_verified_request_tenant_is_distinct_from_database_namespace():
    runtime, _, events = fixture()
    runtime.config.tenant_id = "default"
    projected = await project_inbox_inputs(
        events, runtime=runtime, session_id="session-1", tenant_id="tenant-1",
    )
    assert project_session_messages(projected)[0]["Content"]["text"] == "original question"
    denied = await project_inbox_inputs(
        events, runtime=runtime, session_id="session-1", tenant_id="another-tenant",
    )
    assert denied == events


def test_kernel_runtime_envelope_projects_final_message_without_legacy_metadata_flag():
    event = {
        "EventId": "stored-1", "SessionId": "session-1", "InvocationId": "run-1",
        "SeqId": 4, "EventType": "item.completed", "Author": "adk",
        "Metadata": {"ksadk_session_event_envelope": True, "family": "runtime"},
        "Content": {"runtime_event": {
            "schema_version": 2, "event_type": "item.completed", "item_kind": "message",
            "event_id": "completed-1", "item_id": "item-1", "run_id": "run-1",
            "scope_id": "scope-1", "source": {"framework": "adk"},
            "snapshot": {"parts": [{"part_id": "text", "content_type": "text", "text": "42"}]},
        }},
    }
    messages = project_session_messages([event])
    assert len(messages) == 1
    assert messages[0]["Content"]["text"] == "42"
    assert messages[0]["Role"] == "assistant"


@pytest.mark.asyncio
async def test_split_item_pages_bind_inbox_fallback_to_native_command_without_text_matching():
    from ksadk.kernel.history_projection import item_input_annotations

    runtime, _, (accepted, answer) = fixture()
    native = {**answer, "EventId": "native", "SeqId": 2, "EventType": "user_message"}
    options = {"runtime": runtime, "session_id": "session-1", "tenant_id": "tenant-1"}
    older = await item_input_annotations([accepted], **options)
    newer = await item_input_annotations([native], **options)
    assert older == {1: {"InboxInput": {"CommandId": "command-1", "Text": "original question"}}}
    assert newer == {2: {"InputCommandId": "command-1"}}
    assert await item_input_annotations([accepted], **{**options, "tenant_id": "other"}) == {}


@pytest.mark.asyncio
@pytest.mark.parametrize("prior", ["inbox", "native", "pending", "wrong-tenant"])
async def test_langgraph_follow_up_recovers_completed_kernel_input_once(monkeypatch, prior):
    from ksadk.conversations.runtime_preparation import build_run_input
    from ksadk.runtime_context import TRUSTED_IDENTITY_METADATA_KEY
    from ksadk.sessions.base import SessionEvent
    from ksadk.sessions.in_memory import InMemorySessionService

    runtime, command, rows = fixture()
    runtime.config.authority_mode = "hosted"
    monkeypatch.setattr("ksadk.kernel.bootstrap.get_agent_kernel_runtime", lambda: runtime)
    service = InMemorySessionService()
    await service.create_session("agent", "owner", session_id="session-1")
    if prior == "wrong-tenant":
        command.tenant_id = "another-tenant"
    if prior == "native":
        rows.insert(1, {"EventId": "native", "InvocationId": "run-1",
                        "EventType": "user_message", "Content": {"text": "native question"}})
    if prior == "pending":
        rows.pop()
        runtime.kernel_store.load_run.return_value = None
    rows.append({
        "EventId": "done", "EventType": "run.completed", "Content": {},
        "InvocationId": "unrelated-run" if prior == "pending" else "run-1",
    })
    for row in rows:
        await service.append_event("session-1", SessionEvent(
            id=row["EventId"], session_id="session-1", event_type=row["EventType"],
            invocation_id=row.get("InvocationId"), content=row["Content"],
        ))
    prepared = await build_run_input(
        agent_id="agent", session_id="session-1", user_id="owner", runtime_type="langgraph",
        messages=[{"role": "user", "content": "follow up"}], invocation_id="run-2",
        session_service_provider=lambda: service,
        request_metadata={TRUSTED_IDENTITY_METADATA_KEY: {
            "identity_namespace": "kscloud-iam", "tenant_id": "tenant-1",
            "subject_type": "user", "subject_id": "owner",
        }},
    )
    expected = {"inbox": ["original question"], "native": ["native question"]}.get(prior, [])
    history = prepared.langgraph_model_context["history"]
    assert [m["content"] for m in history if m["role"] == "user"] == expected
    assert [m["content"] for m in history if m["role"] == "model"] == (
        [] if prior == "pending" else ["42"]
    )
    stored = await service.get_events("session-1")
    assert len(stored) == len(rows) + 1
    assert stored[0].event_type == "control.command_accepted"


@pytest.mark.asyncio
async def test_native_history_keeps_fallback_for_non_postgres_and_unmatched_commands():
    from ksadk.sessions.history_budget import CURRENT_MESSAGE_PROJECTION

    runtime, _, events = fixture()
    events.insert(1, {"EventId": "native", "SessionId": "session-1", "SeqId": 2,
                      "InvocationId": "run-1", "EventType": "user_message",
                      "Content": {"text": "original question"}})
    token = CURRENT_MESSAGE_PROJECTION.set(True)
    try:
        projected = await project_inbox_inputs(events, runtime=runtime, session_id="session-1")
        assert projected[0]["InvocationId"] == "run-1"
        runtime.kernel_store.load_message.assert_awaited_once_with("message-1")
        runtime.kernel_store.load_message.return_value.command.command_id = "another-command"
        assert await project_inbox_inputs(events, runtime=runtime, session_id="session-1") == events
    finally:
        CURRENT_MESSAGE_PROJECTION.reset(token)
