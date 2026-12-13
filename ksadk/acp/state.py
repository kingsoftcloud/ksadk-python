"""Opt-in, single-machine recovery of settled native LangGraph threads."""

from __future__ import annotations

import hashlib
import os
import re
import stat
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import BinaryIO

from acp import RequestError

from ksadk.acp.history import Transcript


def _private_file(path: Path, *, create: bool = False) -> BinaryIO:
    flags = os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK
    if create:
        flags |= os.O_CREAT | os.O_EXCL
    fd = os.open(path, flags, 0o600)
    try:
        info = os.fstat(fd)
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_uid != os.getuid()
            or info.st_mode & 0o077
            or info.st_nlink != 1
        ):
            raise ValueError("Expected a private regular file")
        return os.fdopen(fd, "r+b", buffering=0)
    except BaseException:
        os.close(fd)
        raise


def _replace(file: BinaryIO, value: bytes) -> None:
    file.seek(0)
    file.truncate(0)
    if file.write(value) != len(value):
        raise OSError("Incomplete session marker")
    os.fsync(file.fileno())


def _scope(path: Path) -> bytes:
    info = path.stat()
    return os.fsencode(path) + f":{info.st_dev}:{info.st_ino}".encode()


def prepare_directory(
    directory: Path, project: Path, workspace: Path, *, save_history: bool = False
) -> Path:
    """Claim an empty private directory, or verify its original project and cwd."""
    import fcntl

    if not directory.is_absolute():
        raise ValueError("Expected an absolute state directory")
    directory.mkdir(mode=0o700, exist_ok=True)
    fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        info = os.fstat(fd)
        if info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise ValueError("Expected an owner-only state directory")
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        root = directory.resolve(strict=True)
        database = root / "checkpoints.sqlite"
        scope = root / ".ksadk-acp-v1"
        # A plain resume directory cannot supply a complete ACP transcript.
        scope_key = _scope(project) + b"\0" + _scope(workspace)
        binding = hashlib.sha256(scope_key + (b"\0history-v1" if save_history else b"")).digest()
        with os.scandir(fd) as entries:
            empty = next(entries, None) is None
        if empty:
            with _private_file(database, create=True):
                pass
            with _private_file(scope, create=True) as marker:
                _replace(marker, binding)
        else:
            with _private_file(scope) as marker:
                if marker.read(len(binding) + 1) != binding:
                    raise ValueError("Unexpected session scope")
            with _private_file(database):
                pass
            for suffix in ("-wal", "-shm", "-journal"):
                try:
                    with _private_file(root / (database.name + suffix)):
                        pass
                except FileNotFoundError:
                    pass
        return database
    finally:
        os.close(fd)


class NativeSessions:
    """Bind an optional ACP transcript to a confirmed root checkpoint.

    The graph owns the conversation. Kernel commands, approvals and decisions
    stay in the ephemeral process store and are never replayed on attachment.
    """

    def __init__(self, database: Path, *, save_history: bool = False) -> None:
        self.database = database
        self.save_history = save_history
        self._leases: dict[str, BinaryIO] = {}
        self._history: dict[str, Transcript] = {}

    def transcript(self, sid: str) -> Transcript | None:
        return self._history.get(sid)

    async def bind(self, runner) -> None:
        from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver

        saver = getattr(runner, "_sdk_local_saver", None)
        if not isinstance(saver, AsyncSqliteSaver) or runner._agent.checkpointer is not saver:
            raise ValueError("Expected the SDK local checkpointer")
        databases = await saver.conn.execute_fetchall("PRAGMA database_list")
        if not any(name == "main" and path == str(self.database) for _, name, path in databases):
            raise ValueError("Unexpected local checkpoint database")
        self._runner = runner

    @contextmanager
    def _attach(self, sid: str, *, create: bool = False) -> Iterator[BinaryIO]:
        import fcntl

        if not re.fullmatch(r"[0-9a-f]{32}", sid):
            raise RequestError.resource_not_found()
        if sid in self._leases:
            raise RequestError.invalid_request()
        file = _private_file(self.database.parent / (sid + ".session"), create=create)
        try:
            try:
                fcntl.flock(file.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise RequestError.invalid_request() from None
            self._leases[sid] = file
            if self.save_history:
                self._history[sid] = Transcript(file, sid)
            yield file
        except BaseException:
            self._leases.pop(sid, None)
            self._history.pop(sid, None)
            file.close()
            raise

    def create(self, sid: str) -> None:
        with self._attach(sid, create=True) as file:
            if history := self.transcript(sid):
                history.complete(b"empty")
            else:
                _replace(file, b"empty")

    async def _head(self, sid: str) -> bytes:
        state, error = await self._runner._read_graph_state({"configurable": {"thread_id": sid}})
        if error is not None or state is None or state.next or state.tasks:
            raise ValueError("Unsettled graph state")
        ref = self._runner._checkpoint_ref_from_state(state).get("langgraph")
        if not ref and not state.values:
            return b"empty"
        if not ref or ref["thread_id"] != sid or ref.get("checkpoint_ns"):
            raise ValueError("Unexpected graph thread")
        return hashlib.sha256(f"{sid}:{ref['checkpoint_id']}".encode()).digest()

    async def resume(self, sid: str) -> None:
        try:
            with self._attach(sid) as file:
                if history := self.transcript(sid):
                    await history.verify(await self._head(sid))
                    return
                saved = file.read(33)
                if not saved or saved != await self._head(sid):
                    raise ValueError("No verified checkpoint")
        except RequestError:
            raise
        except Exception:
            raise RequestError.resource_not_found() from None

    def begin(self, sid: str) -> bytes:
        # Invalidate before submitting even the first command. EOF, a crash
        # or an unsettled approval must never fall back to an earlier seal.
        if history := self.transcript(sid):
            return history.begin()
        file = self._leases[sid]
        file.seek(0)
        previous = file.read(33)
        _replace(file, b"")
        return previous

    async def complete(self, sid: str, previous: bytes) -> None:
        head = await self._head(sid)
        if head == b"empty" or head == previous:
            raise ValueError("Missing fresh checkpoint")
        if history := self.transcript(sid):
            history.complete(head)
        else:
            _replace(self._leases[sid], head)

    def release(self, sid: str) -> None:
        self._history.pop(sid, None)
        if file := self._leases.pop(sid, None):
            file.close()

    def close(self) -> None:
        for sid in list(self._leases):
            self.release(sid)
