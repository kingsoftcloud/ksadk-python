"""Connection-local ACP sessions. Execution and approvals stay in the SDK kernel."""

from __future__ import annotations

import asyncio
from pathlib import Path
from uuid import uuid4

from acp import InitializeResponse, NewSessionResponse, PromptResponse, RequestError
from acp.schema import AgentCapabilities, Implementation, TextContentBlock

from ksadk.acp.turn import Turn
from ksadk.version import VERSION


class LocalAgent:
    """Implement only the stable methods we support on this connection."""

    def __init__(self, workspace: Path, launch, store):
        self.workspace = workspace
        self.launch = launch
        self.store = store
        self.initialized = False
        self.sessions: set[str] = set()
        self.active: dict[str, Turn] = {}

    def on_connect(self, conn) -> None:
        self.conn = conn

    async def initialize(self, protocol_version: int, **kwargs) -> InitializeResponse:
        if self.initialized or protocol_version < 1:
            raise RequestError.invalid_request()
        self.initialized = True
        return InitializeResponse(
            protocol_version=1,
            agent_info=Implementation(name="ksadk", version=VERSION),
            agent_capabilities=AgentCapabilities(load_session=False),
        )

    async def new_session(
        self,
        cwd: str,
        mcp_servers=None,
        additional_directories=None,
        system_prompt=None,
        config_options=None,
        **kwargs,
    ) -> NewSessionResponse:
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
        session_id = uuid4().hex
        self.sessions.add(session_id)
        return NewSessionResponse(session_id=session_id)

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
            return await turn.run(content)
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
