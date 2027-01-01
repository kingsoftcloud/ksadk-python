from copy import deepcopy

import httpx
import pytest

from ksadk.conversations.message_attachments import read_inline
from ksadk.conversations.message_projection import project_session_messages
from ksadk.runtime_context import PlatformIdentityContext
from ksadk.server.invocation_identity import trusted_invocation_identity_headers
from ksadk.sessions.base import SessionEvent
from ksadk.sessions.invocation_identity import identity_native_user_id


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


def test_existing_reference_keeps_the_default_message_contract():
    source = event()
    source["Content"] = {"parts": [{"text": "question"}]}
    source["Metadata"]["attachments"] = [
        {"file_uri": "ae-upload://test", "display_name": "notes.txt",
         "mime_type": "text/plain", "size_bytes": 3}
    ]
    (message,) = project_session_messages([source], session_id="session-1")
    assert message["Content"] == {"text": "question"}
    assert message["Attachments"] == [{
        "name": "notes.txt", "mime": "text/plain", "size": 3, "is_image": False,
        "file_uri": "ae-upload://test",
        "url": (
            "/agentengine/api/v1/AttachmentContent"
            "?FileUri=ae-upload%3A%2F%2Ftest&SessionId=session-1"
        ),
    }]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "identity",
    [
        PlatformIdentityContext(),
        PlatformIdentityContext(
            identity_namespace="kscloud-iam",
            tenant_id="tenant",
            subject_type="user",
            subject_id="alice",
        ),
    ],
    ids=["local", "hosted"],
)
async def test_http_inline_history(monkeypatch, tmp_path, identity):
    from ksadk.sessions.local_service import LocalSessionService
    from tests.test_server_session_app import _ExplicitRuntimeAppFixture

    app = _ExplicitRuntimeAppFixture()
    service = LocalSessionService(db_path=tmp_path / "history.sqlite")
    monkeypatch.setattr(app, "resolve_session_service", lambda: service)
    user_id = identity_native_user_id(identity) or "user"
    await service.create_session("agent", user_id, "s")
    await service.create_session("agent", user_id, "other")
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
        transport=httpx.ASGITransport(app=app.app),
        base_url="http://ksadk.local",
        headers=trusted_invocation_identity_headers(identity),
    ) as client:
        query = {"SessionId": "s"}
        if not identity.is_empty:
            query["AgentId"] = "agent"
        result = await client.post("/agentengine/api/v1/ListSessionMessages", json=query)
        assert result.status_code == 200
        att = result.json()["Data"]["Messages"][0]["Attachments"][0]
        image = await client.get(att["url"])
        assert image.status_code == 200
        assert image.content == b"a"
        if not identity.is_empty:
            other = await client.get(att["url"], headers={"X-AgentEngine-Subject-Id": "bob"})
            assert other.status_code == 404
        assert (
            await client.get(att["url"].replace("SessionId=s", "SessionId=other"))
        ).status_code == 404


@pytest.mark.parametrize(
    "part,metadata,uri",
    [
        (
            {"fileData": {"fileUri": "ks3://bucket/report", "displayName": "q.pdf",
                          "mimeType": "application/pdf"}},
            [],
            "ks3://bucket/report",
        ),
        (
            {"file_url": "https://example.org/report", "filename": "q.pdf",
             "mime_type": "application/pdf"},
            [],
            "https://example.org/report",
        ),
        (
            {"file_data": {"file_uri": "ae-upload://id", "display_name": "q.pdf",
                           "mime_type": "application/pdf"}},
            [{"file_uri": "ae-upload://id", "display_name": "", "mime_type": "", "size_bytes": 42}],
            "ae-upload://id",
        ),
    ],
)
def test_default_history_preserves_legacy_file_parts(part, metadata, uri):
    source = event()
    source["Content"]["parts"][1:] = [part, part, {"image_url": "data:image/png;base64,YQ=="}]
    source["Metadata"]["attachments"] = metadata
    before = deepcopy(source)
    (message,) = project_session_messages([source], session_id="session-1")
    assert source == before
    assert message["Content"]["text"] == "question"
    file, image = message["Attachments"]
    assert (file["file_uri"], file["name"], file["mime"]) == (uri, "q.pdf", "application/pdf")
    assert file["size"] == (42 if metadata else 0)
    assert file["url"].startswith("/agentengine/api/v1/AttachmentContent?")
    assert read_inline(source, file["file_uri"]) is None
    assert read_inline(source, image["file_uri"])[0] == b"a"
    assert "Attachments" not in project_session_messages([source], include_attachments=False)[0]


def test_history_rejects_reserved_or_invalid_file_references():
    source = event()
    invalid = ["data:image/png;base64,YQ==", "  DaTa:text/plain;base64,YQ==",
               "ae-history://v1/1/0/forged", "  AE-HISTORY://fake", "  ", {"bad": True}]
    source["Content"]["parts"][1:] = [{"file_url": uri} for uri in invalid]
    source["Metadata"]["attachments"] = [{"file_uri": uri} for uri in invalid]
    assert "Attachments" not in project_session_messages([source])[0]
