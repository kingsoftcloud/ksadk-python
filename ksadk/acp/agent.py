"""Bind ACP sessions to one connection. Execution and approvals stay in the SDK kernel."""

from __future__ import annotations

import asyncio
import logging
from pathlib import Path
from uuid import uuid4

from acp import InitializeResponse, NewSessionResponse, PromptResponse, RequestError
from acp.schema import (
    AgentCapabilities,
    CloseSessionResponse,
    Implementation,
    LoadSessionResponse,
    ResumeSessionResponse,
    SessionCapabilities,
    SessionCloseCapabilities,
    SessionResumeCapabilities,
    TextContentBlock,
)

from ksadk.acp.state import NativeSessions
from ksadk.acp.turn import Turn
from ksadk.version import VERSION


class _Session:
    def __init__(self) -> None:
        self.turn: Turn | None = None
        self.closing = False
        self.idle = asyncio.Event()
        self.idle.set()


class LocalAgent:
    """Implement only the stable methods we support on this connection."""

    def __init__(self, workspace: Path, launch, store, storage: NativeSessions | None = None):
        self.workspace = workspace
        self.launch = launch
        self.store = store
        self.storage = storage
        self.initialized = False
        self.sessions: dict[str, _Session] = {}
        # The SDK binds handlers once at connection time, before validating
        # each request. Keep disabled methods out of that dispatch table.
        self.resume_session = self._resume_session if storage else None
        self.load_session = self._load_session if storage and storage.save_history else None

    def on_connect(self, conn) -> None:
        self.conn = conn

    async def initialize(self, protocol_version: int, **kwargs) -> InitializeResponse:
        if self.initialized or protocol_version < 1:
            raise RequestError.invalid_request()
        self.initialized = True
        capabilities = AgentCapabilities(
            load_session=self.load_session is not None,
            session_capabilities=SessionCapabilities(
                close=SessionCloseCapabilities(),
                resume=SessionResumeCapabilities() if self.resume_session else None,
            ),
        )
        return InitializeResponse(
            protocol_version=1,
            agent_info=Implementation(name="ksadk", version=VERSION),
            agent_capabilities=capabilities,
        )

    def _validate_session(
        self,
        cwd: str,
        mcp_servers=None,
        additional_directories=None,
        system_prompt=None,
        config_options=None,
        **kwargs,
    ) -> None:
        if not self.initialized:
            raise RequestError.invalid_request()
        if mcp_servers or additional_directories or system_prompt is not None or config_options:
            raise RequestError.invalid_params()
        try:
            directory = Path(cwd)
            valid = directory.is_absolute() and directory.resolve(strict=True) == self.workspace
        except (OSError, ValueError, RuntimeError):
            valid = False
        if not valid:
            raise RequestError.invalid_params()

    async def new_session(self, cwd: str, **kwargs) -> NewSessionResponse:
        self._validate_session(cwd, **kwargs)
        session_id = uuid4().hex
        if self.storage:
            try:
                self.storage.create(session_id)
            except Exception:
                raise RequestError.internal_error() from None
        self.sessions[session_id] = _Session()
        return NewSessionResponse(session_id=session_id)

    async def _resume_session(self, session_id: str, cwd: str, **kwargs) -> ResumeSessionResponse:
        self._validate_session(cwd, **kwargs)
        await self._attach(session_id, replay=False)
        return ResumeSessionResponse()

    async def _load_session(self, session_id: str, cwd: str, **kwargs) -> LoadSessionResponse:
        self._validate_session(cwd, **kwargs)
        await self._attach(session_id, replay=True)
        return LoadSessionResponse()

    async def _attach(self, session_id: str, *, replay: bool) -> None:
        assert self.storage is not None
        if session_id in self.sessions:
            raise RequestError.invalid_request()
        # Reserve the id before reading the checkpoint. A concurrent close
        # must not return while resume can still acquire a lease.
        session = self.sessions[session_id] = _Session()
        session.idle.clear()
        try:
            await self.storage.resume(session_id)
            if replay:
                history = self.storage.transcript(session_id)
                if history is None:
                    raise RequestError.resource_not_found()
                async for update in history.updates():
                    if session.closing:
                        raise RequestError.resource_not_found()
                    await self.conn.session_update(session_id=session_id, update=update)
            if session.closing:
                raise RequestError.resource_not_found()
        except (asyncio.CancelledError, RequestError):
            session.closing = True
            raise
        except Exception:
            session.closing = True
            raise RequestError.internal_error() from None
        finally:
            self._finish(session_id, session)

    def _finish(self, session_id: str, session: _Session) -> None:
        session.turn = None
        try:
            if session.closing:
                del self.sessions[session_id]
                if self.storage:
                    self.storage.release(session_id)
        finally:
            session.idle.set()

    async def close_session(self, session_id: str, **kwargs) -> CloseSessionResponse:
        if not self.initialized:
            raise RequestError.invalid_request()
        if session := self.sessions.get(session_id):
            session.closing = True
            if session.idle.is_set():
                self._finish(session_id, session)
            else:
                turn = session.turn
                if turn:
                    try:
                        await turn.cancel()
                    except Exception:
                        # The turn still owns its bounded drain and cleanup.
                        raise RequestError.internal_error() from None
                # The owner drops the lease only after cancellation or the
                # final checkpoint write. Duplicate closes wait on that owner.
                await session.idle.wait()
                if turn and not turn.done:
                    raise RequestError.internal_error()
        return CloseSessionResponse()

    async def cancel(self, session_id: str, **kwargs) -> None:
        session = self.sessions.get(session_id)
        if session and session.turn:
            await session.turn.cancel()

    async def prompt(self, session_id: str, prompt: list, **kwargs) -> PromptResponse:
        session = self.sessions.get(session_id)
        if (
            not session
            or session.closing
            or not all(isinstance(p, TextContentBlock) for p in prompt)
        ):
            raise RequestError.invalid_params()
        content = "".join(part.text for part in prompt)
        if not content.strip():
            raise RequestError.invalid_params()
        if not session.idle.is_set():
            raise RequestError.invalid_request()
        history = self.storage.transcript(session_id) if self.storage else None
        turn = Turn(session_id, self.launch, self.store, self.conn, history=history)
        session.idle.clear()
        session.turn = turn
        try:
            previous = self.storage.begin(session_id) if self.storage else b""
            result = await turn.run(content)
            if self.storage and result.stop_reason == "end_turn":
                try:
                    await self.storage.complete(session_id, previous)
                except Exception:
                    # The run itself completed. Never prompt a caller to
                    # repeat a confirmed external action over a storage error.
                    logging.getLogger(__name__).warning("ACP session cannot be resumed")
            return result
        except asyncio.CancelledError:
            # A peer can close its pipe or cancel the JSON-RPC request itself.
            session.closing = True
            await turn.cancel()
            raise
        except Exception:
            if not turn.done:
                # Without a terminal fact the state of a side effect is
                # uncertain. Never accept another prompt against that run.
                session.closing = True
                try:
                    await turn.cancel()
                except Exception:
                    pass
            # Never echo a project exception, native request or private state.
            raise RequestError.internal_error() from None
        finally:
            self._finish(session_id, session)
