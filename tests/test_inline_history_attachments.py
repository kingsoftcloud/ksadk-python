import hashlib
from copy import deepcopy

import httpx
import pytest

from ksadk.conversations.history_attachments import read_inline
from ksadk.conversations.message_projection import project_session_messages
from ksadk.sessions.base import SessionEvent


def event():
    return {
        "SessionId": "session-1",
        "EventId": "e2",
        "InvocationId": "run-1",
        "EventType": "user_message",
        "SeqId": 2,
        "Content": {
            "parts": [
                {"text": "question"},
                {"type": "input_image", "image_url": "data:image/png;base64,YQ=="},
                {"type": "input_file", "filename": "same.txt", "file_data": "Yg=="},
                {"type": "input_file", "inlineData": {"displayName": "same.txt", "data": "Yw=="}},
                {"type": "input_file", "fileData": {"fileUri": "ae-upload://test"}},
            ]
        },
        "Metadata": {
            "attachments": [
                {"display_name": "image.png", "transport": "inline"},
                {"mime_type": "text/plain"},
                {"mime_type": "text/plain"},
                {"file_uri": "ae-upload://test", "display_name": "test"},
            ]
        },
    }


def test_inline_projection_is_compact_and_bound_to_event():
    row = event()
    original = deepcopy(row)
    (msg,) = project_session_messages([row], session_id="session-1")
    assert row == original
    assert msg["Content"] == {"text": "question"}
    assert "base64" not in str(msg)
    image, first, second, ref = msg["Attachments"]
    assert image["is_image"] and image["size"] == 1
    assert first["name"] == second["name"] == "same.txt"
    assert ref["file_uri"] == "ae-upload://test"
    for att, expected in zip([image, first, second], [b"a", b"b", b"c"], strict=True):
        assert read_inline(row, att["file_uri"])[0] == expected
        for field in ("EventType", "SeqId", "EventId", "SessionId"):
            assert read_inline({**row, field: "other"}, att["file_uri"]) is None
    assert "Attachments" not in project_session_messages([row], include_attachments=False)[0]


@pytest.mark.asyncio
async def test_verified_command_refs_only_affect_matching_message():
    from ksadk.kernel.history_projection import project_inbox_inputs
    from tests.kernel.test_history_projection import fixture

    runtime, command, events = fixture()
    command.payload["history_attachments"] = [
        {
            "part_index": 1,
            "file_uri": "ae-upload://photo",
            "display_name": "real.png",
            "mime_type": "image/png",
            "encoded_sha256": hashlib.sha256(b"YQ==").hexdigest(),
        }
    ]
    events.insert(1, event())
    before = deepcopy(events)
    projected = await project_inbox_inputs(events, runtime=runtime, session_id="session-1")
    assert before == events
    user, answer = project_session_messages(projected, session_id="session-1")
    assert user["Attachments"][0]["file_uri"] == "ae-upload://photo"
    assert user["Attachments"][0]["name"] == "real.png"
    assert "encoded_sha256" not in str(user)
    assert answer["Role"] == "assistant"
    events.pop(1)
    rows = await project_inbox_inputs(events, runtime=runtime, session_id="session-1")
    assert project_session_messages(rows)[0]["Attachments"][0]["file_uri"] == "ae-upload://photo"


@pytest.mark.asyncio
async def test_local_http_inline_history(monkeypatch, tmp_path):
    from ksadk.sessions.local_service import LocalSessionService
    from tests.test_server_session_app import _ExplicitRuntimeAppFixture

    app = _ExplicitRuntimeAppFixture()
    service = LocalSessionService(db_path=tmp_path / "history.sqlite")
    monkeypatch.setattr(app, "resolve_session_service", lambda: service)
    await service.create_session("agent", "user", "s")
    await service.create_session("agent", "user", "other")
    await service.append_event(
        "s",
        SessionEvent(
            id="e",
            event_type="user_message",
            author="user",
            content=event()["Content"],
            metadata=event()["Metadata"],
        ),
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app.app), base_url="http://ksadk.local"
    ) as client:
        result = await client.post(
            "/agentengine/api/v1/ListSessionMessages", json={"SessionId": "s"}
        )
        att = result.json()["Data"]["Messages"][0]["Attachments"][0]
        assert (await client.get(att["url"])).content == b"a"
        assert (
            await client.get(att["url"].replace("SessionId=s", "SessionId=other"))
        ).status_code == 404
