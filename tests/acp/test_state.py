"""The optional resume directory is scoped, owner-only and never adopts other files."""

import asyncio
import os
from types import SimpleNamespace
from uuid import uuid4

import pytest

acp = pytest.importorskip("acp")

from ksadk.acp.agent import LocalAgent  # noqa: E402
from ksadk.acp.history import Transcript  # noqa: E402
from ksadk.acp.state import NativeSessions, prepare_directory  # noqa: E402
from ksadk.acp.turn import Turn  # noqa: E402

pytestmark = pytest.mark.skipif(os.name != "posix", reason="Requires POSIX file locks")


def test_scope_binds_both_directories_and_rejects_replacements(tmp_path):
    project, workspace = tmp_path / "agent", tmp_path / "work"
    project.mkdir()
    workspace.mkdir()
    root = tmp_path / "store"
    db = prepare_directory(root, project, workspace)
    assert db == prepare_directory(root, project, workspace)
    for path in [root, *root.iterdir()]:
        assert path.stat().st_mode & 0o077 == 0
    for args in [(project, project), (workspace, workspace)]:
        with pytest.raises(ValueError):
            prepare_directory(root, *args)
    project.rename(tmp_path / "previous")
    project.mkdir()
    with pytest.raises(ValueError):
        prepare_directory(root, project, workspace)


@pytest.mark.parametrize("save_history", [True, False])
def test_private_scope_cannot_change_history_mode(tmp_path, save_history):
    args = (tmp_path / "state", tmp_path, tmp_path)
    prepare_directory(*args, save_history=save_history)
    with pytest.raises(ValueError):
        prepare_directory(*args, save_history=not save_history)


def _message(text):
    return acp.schema.AgentMessageChunk(content=acp.schema.TextContentBlock(text=text))


async def test_history_write_failure_preserves_the_live_outcome_but_prevents_replay(tmp_path):
    path = tmp_path / "stream"
    delivered = []

    async def receive(session_id, update):
        delivered.append((session_id, update.content.text))

    with path.open("x+b", buffering=0) as file:
        history = Transcript(file, "sid")
        history.complete(b"first")
        history.begin()
        file.close()
        turn = Turn("sid", None, None, SimpleNamespace(session_update=receive), history=history)
        await turn._publish(_message("done"))
        assert delivered == [("sid", "done")]
        with pytest.raises(ValueError):
            history.complete(b"second")
    with path.open("rb") as reader, pytest.raises(ValueError):
        await Transcript(reader, "sid").verify(b"first")


async def test_close_during_history_replay_leaves_a_retryable_checkpoint(tmp_path, monkeypatch):
    db = prepare_directory(tmp_path / "state", tmp_path, tmp_path, save_history=True)
    storage = NativeSessions(db, save_history=True)
    sid = uuid4().hex
    ready, proceed = asyncio.Event(), asyncio.Event()
    delivered = []

    async def checkpoint(_sid):
        return b"settled"

    async def receive(session_id, update):
        assert session_id == sid
        delivered.append(update.content.text)
        ready.set()
        await proceed.wait()

    monkeypatch.setattr(storage, "_head", checkpoint)
    storage.create(sid)
    previous = storage.begin(sid)
    content = [str(i) + "🌙" * 100 for i in range(140)]
    for text in content:
        storage.transcript(sid).append(_message(text))
    await storage.complete(sid, previous)
    storage.release(sid)
    agent = LocalAgent(tmp_path.resolve(), None, None, storage)
    agent.on_connect(SimpleNamespace(session_update=receive))
    await agent.initialize(1)
    try:
        async with asyncio.timeout(3):
            load = asyncio.create_task(agent.load_session(sid, str(tmp_path)))
            await ready.wait()
            close = asyncio.create_task(agent.close_session(sid))
            await asyncio.sleep(0)
            assert not close.done()
            proceed.set()
            await close
            with pytest.raises(acp.RequestError):
                await load
            assert delivered == content[:1]
            delivered.clear()
            await agent.load_session(sid, str(tmp_path))
            assert delivered == content
    finally:
        storage.close()


def test_refuses_relative_shared_or_unrelated_storage(tmp_path):
    with pytest.raises(ValueError):
        prepare_directory(tmp_path.relative_to(tmp_path.parent), tmp_path, tmp_path)
    root = tmp_path / "state"
    root.mkdir()
    root.chmod(0o755)
    with pytest.raises(ValueError):
        prepare_directory(root, tmp_path, tmp_path)
    assert not list(root.iterdir())
    root.chmod(0o700)
    db = root / "checkpoints.sqlite"
    db.write_bytes(b"unrelated")
    with pytest.raises((OSError, ValueError)):
        prepare_directory(root, tmp_path, tmp_path)
    assert list(root.iterdir()) == [db]
    assert db.read_bytes() == b"unrelated"


@pytest.mark.parametrize("suffix", ["", "-wal", "-shm", "-journal"])
def test_rejects_linked_databases_and_sidecars(tmp_path, suffix):
    root = tmp_path / "store"
    db = prepare_directory(root, tmp_path, tmp_path)
    alias = tmp_path / "alias"
    alias.symlink_to(root, target_is_directory=True)
    with pytest.raises(OSError):
        prepare_directory(alias, tmp_path, tmp_path)
    unrelated = tmp_path / "unrelated"
    unrelated.write_bytes(b"unchanged")
    path = root / (db.name + suffix)
    path.unlink(missing_ok=True)
    path.symlink_to(unrelated)
    with pytest.raises((OSError, ValueError)):
        prepare_directory(root, tmp_path, tmp_path)
    assert unrelated.read_bytes() == b"unchanged"


async def test_refuses_an_unmanaged_saver_and_never_follows_marker_links(tmp_path):
    sessions = NativeSessions(prepare_directory(tmp_path / "state", tmp_path, tmp_path))
    with pytest.raises(ValueError):
        await sessions.bind(SimpleNamespace(_sdk_local_saver=None))
    sid = uuid4().hex
    path = sessions.database.parent / (sid + ".session")
    unrelated = tmp_path / "unrelated"
    unrelated.write_bytes(b"unchanged")
    unrelated.chmod(0o600)
    for link in (path.symlink_to, path.hardlink_to):
        link(unrelated)
        with pytest.raises(acp.RequestError) as failure:
            await sessions.resume(sid)
        assert failure.value.code == -32002
        assert failure.value.data is None
        assert unrelated.read_bytes() == b"unchanged"
        path.unlink()
