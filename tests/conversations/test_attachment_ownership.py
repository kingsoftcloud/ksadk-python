"""Attachment reads must use the same trusted identity as message preparation."""

from types import SimpleNamespace

import httpx
import pytest

from ksadk.conversations import attachment_storage as storage
from ksadk.conversations.attachments import read_attachment_uri_bytes
from ksadk.runners.adk_runner import ADKRunner
from ksadk.runtime_context import (
    PlatformIdentityContext,
    reset_current_invocation_context,
    session_invocation_context,
    set_current_invocation_context,
)
from ksadk.sessions.invocation_identity import identity_scope_ref


@pytest.fixture
def uploads(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENTENGINE_UI_DIR", str(tmp_path))
    monkeypatch.setattr(storage, "default_bucket_name", lambda: "")
    return storage.uploads_dir()


def actor(tenant):
    return PlatformIdentityContext("fixture", tenant, "user", "same-subject")


def test_adk_reference_is_bound_to_the_invocation(uploads):
    runner = ADKRunner(
        SimpleNamespace(entry_point="agent.py", agent_variable="root_agent"), str(uploads)
    )
    (uploads / "one.txt").write_bytes(b"legacy")
    for tenant in ("first", "second"):
        scope = identity_scope_ref(actor(tenant))
        directory = uploads / "identities" / scope
        directory.mkdir(parents=True)
        (directory / "one.txt").write_bytes(tenant.encode())

    for tenant in ("first", "second", "first"):
        token = set_current_invocation_context(
            session_invocation_context({}, identity=actor(tenant))
        )
        try:
            content = runner._build_adk_content(
                "read",
                [
                    {
                        "file_uri": "ksadk-upload://one.txt",
                        "mime_type": "text/plain",
                        "transport": "reference",
                        "display_name": "one.txt",
                    }
                ],
            )
            assert content.parts[1].inline_data.data == tenant.encode()
        finally:
            reset_current_invocation_context(token)


def test_hosted_denial_cannot_be_replaced_by_cached_content(uploads, monkeypatch):
    key = "a" * 32 + ".txt"
    (uploads / key).write_bytes(b"old")
    monkeypatch.setattr(storage, "_download_hosted_attachment", lambda _: None)
    assert read_attachment_uri_bytes("ae-upload://" + key) is None


def test_legacy_lookup_respects_complete_id_and_excludes_metadata(uploads):
    (uploads / "one-more.txt").write_bytes(b"other")
    (uploads / "one.meta.json").write_text("{}")
    assert read_attachment_uri_bytes("ksadk-upload://one") is None
    (uploads / "one.txt").write_bytes(b"matching")
    assert read_attachment_uri_bytes("ksadk-upload://one") is None
    (uploads / "one.meta.json").unlink()
    assert read_attachment_uri_bytes("ksadk-upload://one") == b"matching"


@pytest.mark.asyncio
async def test_two_tenants_upload_and_read_only_their_own_content(uploads, monkeypatch):
    from fastapi import FastAPI

    from ksadk.server.invocation_identity import resolve_trusted_invocation_identity
    from ksadk.server.routes import workspace
    from ksadk.sessions import InMemorySessionService

    app = FastAPI()
    app.include_router(workspace.workspace_router)
    service = InMemorySessionService()
    monkeypatch.setattr(workspace.deps, "resolve_session_service", lambda: service)
    transport = httpx.ASGITransport(app=app)
    stored = {}
    async with httpx.AsyncClient(transport=transport, base_url="http://test.local") as client:
        for tenant in ("first", "second"):
            monkeypatch.setitem(
                app.dependency_overrides, resolve_trusted_invocation_identity, lambda: actor(tenant)
            )
            response = await client.post(
                "/agentengine/api/v1/UploadFile",
                files={"file": ("one.txt", tenant.encode(), "text/plain")},
            )
            assert response.status_code == 200
            stored[tenant] = response.json()["Data"]["FileData"]["fileUri"]
        for tenant in stored:
            monkeypatch.setitem(
                app.dependency_overrides, resolve_trusted_invocation_identity, lambda: actor(tenant)
            )
            for owner, uri in stored.items():
                response = await client.get(
                    "/agentengine/api/v1/AttachmentContent", params={"FileUri": uri}
                )
                if tenant == owner:
                    assert response.status_code == 200 and response.content == tenant.encode()
                else:
                    assert response.status_code == 404 and owner.encode() not in response.content


def test_hosted_cache_is_not_a_runtime_upload(uploads, monkeypatch):
    key = "b" * 32 + ".txt"
    monkeypatch.setattr(
        storage,
        "_download_hosted_attachment",
        lambda _: storage.AttachmentBytes(b"allowed", "one.txt", "text/plain"),
    )
    assert read_attachment_uri_bytes("ae-upload://" + key) == b"allowed"
    assert read_attachment_uri_bytes("ksadk-upload://" + key) is None
    monkeypatch.setattr(storage, "_download_hosted_attachment", lambda _: None)
    assert read_attachment_uri_bytes("ae-upload://" + key) is None


def test_storage_diagnostics_exclude_upstream_details(uploads, monkeypatch, caplog):
    async def fail(*args, **kwargs):
        raise OSError("private-error-fixture")

    store = storage.AttachmentStorageService()
    monkeypatch.setattr(store, "_put_ks3_object", fail)
    uri, _ = store.store_sync(
        data=b"sample", file_id="note", display_name="note.txt", mime_type="text/plain"
    )
    assert store.read(uri).data == b"sample"
    assert "private-error-fixture" not in caplog.text
    assert "private-error-fixture" not in (uploads / "note.meta.json").read_text()


@pytest.mark.asyncio
async def test_two_verified_owners_cannot_open_each_others_sessions():
    from fastapi import HTTPException

    from ksadk.conversations.runtime_persistence import require_conversation_session
    from ksadk.sessions import InMemorySessionService
    from ksadk.sessions.invocation_identity import identity_native_user_id

    service = InMemorySessionService()
    for tenant in ("first", "second"):
        await service.create_session(
            agent_id="agent", user_id=identity_native_user_id(actor(tenant)), session_id=tenant
        )
    for tenant, other in (("first", "second"), ("second", "first")):

        async def read(sid):
            return await require_conversation_session(
                agent_id="agent",
                user_id=identity_native_user_id(actor(tenant)),
                invocation_identity=actor(tenant),
                session_id=sid,
                session_service_provider=lambda: service,
            )

        assert (await read(tenant)).id == tenant
        with pytest.raises(HTTPException) as error:
            await read(other)
        assert error.value.status_code == 404


@pytest.mark.parametrize(("key", "alternate"), [("asset.txt", "asset"), ("asset", "asset.txt")])
def test_legacy_filenames_do_not_reopen_managed_attachments(uploads, monkeypatch, key, alternate):
    monkeypatch.setattr(
        storage,
        "_download_hosted_attachment",
        lambda _: storage.AttachmentBytes(b"fixture", "example.txt", "text/plain"),
    )
    assert read_attachment_uri_bytes("ae-upload://" + key) == b"fixture"
    assert read_attachment_uri_bytes("ksadk-upload://" + alternate) is None


def test_unreadable_metadata_is_not_a_legacy_upload(uploads):
    (uploads / "one.txt").write_bytes(b"fixture")
    (uploads / "one.meta.json").write_text("{")
    assert read_attachment_uri_bytes("ksadk-upload://one") is None
    assert read_attachment_uri_bytes("ksadk-upload://one.txt") is None
    assert read_attachment_uri_bytes("ksadk-upload://one.META.JSON") is None
