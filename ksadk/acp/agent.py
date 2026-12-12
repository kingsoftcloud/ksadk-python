"""Bind ACP sessions to one connection. Execution and approvals stay in the SDK kernel."""

from __future__ import annotations

import asyncio
import logging
from pathlib import Path
from uuid import uuid4

from acp import InitializeResponse, NewSessionResponse, PromptResponse, RequestError
from acp.schema import (
    AgentCapabilities,
    Implementation,
    ResumeSessionResponse,
    SessionCapabilities,
    SessionResumeCapabilities,
    TextContentBlock,
)

from ksadk.acp.state import NativeSessions
from ksadk.acp.turn import Turn
from ksadk.version import VERSION


class LocalAgent:
    """Implement only the stable methods we support on this connection."""

    def __init__(self, workspace: Path, launch, store, storage: NativeSessions | None = None):
        self.workspace = workspace
        self.launch = launch
        self.store = store
        self.storage = storage
        self.initialized = False
        self.sessions: set[str] = set()
        self.active: dict[str, Turn] = {}

    def on_connect(self, conn) -> None:
        self.conn = conn

    async def initialize(self, protocol_version: int, **kwargs) -> InitializeResponse:
        if self.initialized or protocol_version < 1:
            raise RequestError.invalid_request()
        self.initialized = True
        capabilities = AgentCapabilities(load_session=False)
        if self.storage:
            capabilities.session_capabilities = SessionCapabilities(
                resume=SessionResumeCapabilities()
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
        self.sessions.add(session_id)
        return NewSessionResponse(session_id=session_id)

    async def resume_session(self, session_id: str, cwd: str, **kwargs) -> ResumeSessionResponse:
        if not self.storage:
            raise RequestError.method_not_found("session/resume")
        self._validate_session(cwd, **kwargs)
        await self.storage.resume(session_id)
        self.sessions.add(session_id)
        return ResumeSessionResponse()

    async def cancel(self, session_id: str, **kwargs) -> None:
        if turn := self.active.get(session_id):
            await turn.cancel()

    async def prompt(self, session_id: str, prompt: list, **kwargs) -> PromptResponse:
        if session_id not in self.sessions or not all(
            isinstance(p, TextContentBlock) for p in prompt
        ):
            raise RequestError.invalid_params()
        content = "".join(part.text for part in prompt)
        if not content.strip():
            raise RequestError.invalid_params()
        if session_id in self.active:
            raise RequestError.invalid_request()
        turn = Turn(session_id, self.launch, self.store, self.conn)
        self.active[session_id] = turn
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
            self.sessions.discard(session_id)
            await turn.cancel()
            raise
        except Exception:
            if not turn.done:
                # Without a terminal fact the state of a side effect is
                # uncertain. Never accept another prompt against that run.
                self.sessions.discard(session_id)
                try:
                    await turn.cancel()
                except Exception:
                    pass
            # Never echo a project exception, native request or private state.
            raise RequestError.internal_error() from None
        finally:
            self.active.pop(session_id, None)
