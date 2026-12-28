"""An optional, session-scoped journal of ACP conversation updates."""

from __future__ import annotations

import asyncio
import hashlib
import os
from collections.abc import AsyncIterator
from typing import BinaryIO

from acp.schema import (
    AgentMessageChunk,
    SessionNotification,
    ToolCallProgress,
    ToolCallStart,
    UserMessageChunk,
)

# A session file starts with a fixed-size seal. All remaining bytes are
# conversation updates in delivery order, never JSON-RPC requests or replies.
_DIRTY = bytes(32)
_UPDATES = (UserMessageChunk, AgentMessageChunk, ToolCallStart, ToolCallProgress)


class Transcript:
    def __init__(self, file: BinaryIO, sid: str):
        self._file = file
        self._sid = sid
        self._hash = hashlib.sha256(sid.encode())
        self._head = b"empty"
        self._failed = False

    def _seal(self, head: bytes) -> bytes:
        return hashlib.sha256(head + self._hash.digest()).digest()

    def _mark(self, value: bytes) -> None:
        self._file.seek(0)
        if self._file.write(value) != len(value):
            raise OSError("Incomplete history marker")
        os.fsync(self._file.fileno())
        self._file.seek(0, os.SEEK_END)

    def begin(self) -> bytes:
        self._mark(_DIRTY)
        return self._head

    def append(self, update) -> None:
        if self._failed:
            return
        try:
            if not isinstance(update, _UPDATES):
                raise ValueError("Unsupported history update")
            row = SessionNotification(session_id=self._sid, update=update)
            line = row.model_dump_json(by_alias=True, exclude_none=True).encode() + b"\n"
            if self._file.write(line) != len(line):
                raise OSError("Incomplete history update")
            self._hash.update(line)
        except Exception:
            # Keep delivering the live outcome, especially for a completed
            # write. An incomplete transcript must never become loadable.
            self._failed = True

    def complete(self, head: bytes) -> None:
        if self._failed:
            raise ValueError("Incomplete history")
        self._mark(self._seal(head))
        self._head = head

    async def verify(self, head: bytes) -> None:
        # Verify the entire journal against this native checkpoint before
        # emitting even the first message. Only the lease owner reads it.
        saved = self._file.read(len(_DIRTY))
        if len(saved) != len(_DIRTY) or saved == _DIRTY:
            raise ValueError("Unsettled history")
        while block := self._file.read(65536):
            self._hash.update(block)
            await asyncio.sleep(0)
        if saved != self._seal(head):
            raise ValueError("Mismatched history")
        self._head = head

    async def updates(self) -> AsyncIterator:
        # Use a buffered reader without transferring ownership of the lock.
        with os.fdopen(os.dup(self._file.fileno()), "rb") as reader:
            reader.seek(len(_DIRTY))
            for index, line in enumerate(reader):
                row = SessionNotification.model_validate_json(line)
                if row.session_id != self._sid or not isinstance(row.update, _UPDATES):
                    raise ValueError("Unexpected history update")
                yield row.update
                if index % 64 == 63:
                    await asyncio.sleep(0)
