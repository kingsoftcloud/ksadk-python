"""The optional resume directory is scoped, owner-only and never adopts other files."""

import os
from types import SimpleNamespace
from uuid import uuid4

import pytest

acp = pytest.importorskip("acp")

from ksadk.acp.state import NativeSessions, prepare_directory  # noqa: E402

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
