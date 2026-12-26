"""Canonical RuntimeAdapter backend for the local interactive TUI.

The existing :class:`InteractionLoop` remains a UI and legacy RemoteRunner
consumer.  This module adapts the canonical conversation stream to that UI
without exposing ``adapter._runner`` or starting a loopback HTTP server.
"""

from __future__ import annotations

import asyncio
import inspect
import uuid
from collections.abc import AsyncIterator, Callable, Mapping
from typing import TYPE_CHECKING, Any

from ksadk.runtime.conversation_execution import iter_runtime_conversation_semantic_events

if TYPE_CHECKING:
    from ksadk.cli.runtime_bootstrap import LocalRuntimeComposition


async def _shielded_events(
    events: AsyncIterator[dict[str, Any]],
    pending: dict[str, asyncio.Task | None],
) -> AsyncIterator[dict[str, Any]]:
    """Keep an in-flight read alive until the outer consumer handles cancel."""

    while True:
        task = asyncio.ensure_future(anext(events))
        pending["task"] = task
        try:
            event = await asyncio.shield(task)
        except StopAsyncIteration:
            pending["task"] = None
            return
        pending["task"] = None
        yield event


class CanonicalRuntimeRunner:
    """Small Runner-shaped facade backed exclusively by RuntimeExecutor.

    Only the UI-facing shape is Runner-compatible.  Execution, history,
    persistence and cancellation stay inside the canonical conversation path.
    """

    def __init__(
        self,
        composition: "LocalRuntimeComposition",
        *,
        agent_id: str,
        user_id: str | None = None,
        session_id: str | None = None,
        model: str | None = None,
        session_service_provider: Callable[[], Any] | None = None,
    ) -> None:
        self.composition = composition
        self.agent_id = agent_id
        self._user_id = user_id
        self.session_id = session_id or uuid.uuid4().hex[:8]
        configured_model = composition.launch_context.config.get("model")
        self.model = model or (str(configured_model) if configured_model else None)
        self.available_models = self._configured_models(
            composition.launch_context.config.get("models")
            or composition.launch_context.config.get("allowed_models")
        )
        self.model_metadata: dict[str, Any] = {}
        self.api_format = ""
        self._observed_model: str | None = None
        self._closed = False
        self._owns_session_service = session_service_provider is None
        if session_service_provider is None:
            from ksadk.sessions import create_session_service

            service = create_session_service()
            self._session_service_provider = lambda: service
        else:
            self._session_service_provider = session_service_provider

    @property
    def user_id(self) -> str:
        # Preserve the local session owner even when no business user was supplied.
        return "local_user" if self._user_id is None else self._user_id

    @user_id.setter
    def user_id(self, value: str | None) -> None:
        self._user_id = value

    @staticmethod
    def _configured_models(raw: Any) -> list[dict[str, Any]]:
        if not isinstance(raw, (list, tuple, set, frozenset)):
            return []
        models = []
        for item in raw:
            if isinstance(item, str) and item.strip():
                models.append({"id": item.strip()})
            elif isinstance(item, Mapping):
                model_id = str(item.get("id") or item.get("name") or "").strip()
                if model_id:
                    models.append({**dict(item), "id": model_id})
        return models

    @property
    def launch_context(self):
        return self.composition.launch_context

    @property
    def executor(self):
        return self.composition.executor

    async def stream(self, input_data: dict[str, Any]) -> AsyncIterator[dict[str, Any]]:
        """Execute one new turn and project canonical semantic events.

        Interaction replies are deliberately fail-closed in this first
        vertical slice.  A live interaction must not leave the TUI blocked on
        a stream that can only advance after a reply, so the runner requests a
        real Runtime cancellation and reports that limitation honestly.
        """

        if input_data.get("resume"):
            yield {
                "type": "error",
                "message": "当前 Runtime TUI 尚未接入交互恢复；未执行旧式 resume=True 请求。",
            }
            return

        user_input = str(input_data.get("input") or "")
        active_run_id = ""
        interrupted_run_id = ""
        interaction_cancelled = False
        pending: dict[str, asyncio.Task | None] = {"task": None}
        events = iter_runtime_conversation_semantic_events(
            executor=self.executor,
            launch_context=self.launch_context,
            agent_id=self.agent_id,
            user_id=self.user_id,
            _user_id_is_storage_only=self._user_id is None,
            messages=[{"role": "user", "content": user_input}],
            session_id=self.session_id,
            model=self.model,
            session_service_provider=self._session_service_provider,
            _include_control_events=True,
        )
        shielded = _shielded_events(events, pending)
        try:
            async for event in shielded:
                resolved_session = str(event.get("session_id") or "").strip()
                if resolved_session:
                    self.session_id = resolved_session
                event_type = str(event.get("type") or "")
                if event_type == "started":
                    active_run_id = str(event.get("run_id") or active_run_id)
                if event_type == "interaction":
                    interaction_cancelled = True
                    result = await self._cancel_unsupported_interaction(event)
                    yield {
                        "type": "error",
                        "message": (
                            "当前 Runtime TUI 尚未接入交互回包，已请求取消本轮 "
                            f"(cancel={result})；请使用 `ksadk web` 处理此类交互。"
                        ),
                    }
                    continue
                if event_type == "interrupt":
                    interrupted_run_id = str(event.get("run_id") or interrupted_run_id)
                    if not interaction_cancelled:
                        yield {
                            "type": "error",
                            "message": (
                                "Runtime 正在等待外部恢复；当前 TUI 尚未接入该操作，"
                                "未自动批准或续跑。请使用 `ksadk web`。"
                            ),
                        }
                        yield {"type": "final", "usage": event.get("usage")}
                    continue
                for chunk in self._semantic_to_chunks(
                    event, suppress_cancelled=interaction_cancelled
                ):
                    yield chunk
        except asyncio.CancelledError:
            # A consumer can be cancelled while the semantic generator is
            # suspended at a yield.  Closing it then injects GeneratorExit,
            # not CancelledError, so the conversation layer cannot be relied
            # on as the sole cancellation signal.
            if active_run_id:
                handle = self.executor.find_handle(
                    self.launch_context.runtime_type, active_run_id, self.session_id,
                )
                if handle is not None:
                    await self.executor.cancel(handle)
            raise
        finally:
            await shielded.aclose()
            task = pending.get("task")
            if task is not None:
                if not task.done():
                    task.cancel()
                await asyncio.gather(task, return_exceptions=True)
            await events.aclose()
            if interrupted_run_id:
                await self._close_interrupted(interrupted_run_id)

    async def invoke(self, input_data: dict[str, Any]) -> dict[str, Any]:
        """Collect one canonical execution without starting a second request."""

        output = ""
        usage: dict[str, Any] | None = None
        async for chunk in self.stream(input_data):
            chunk_type = chunk.get("type")
            if chunk_type == "text":
                delta = str(chunk.get("delta") or "")
                if chunk.get("replace") or chunk.get("operation") == "replace":
                    output = delta
                else:
                    output += delta
            elif chunk_type == "final":
                output = str(chunk.get("output") or output)
                raw_usage = chunk.get("usage")
                if isinstance(raw_usage, Mapping):
                    usage = dict(raw_usage)
        result: dict[str, Any] = {"output": output}
        if usage is not None:
            result["usage"] = usage
        return result

    def _semantic_to_chunks(
        self, event: Mapping[str, Any], *, suppress_cancelled: bool
    ) -> list[dict[str, Any]]:
        event_type = str(event.get("type") or "")
        if event_type in {"started", "compaction"}:
            return []
        if event_type in {"text", "thinking"}:
            return [dict(event)]
        if event_type in {"tool_call", "tool_call_started"}:
            call_id = str(
                event.get("call_id") or event.get("run_id") or event.get("item_id") or ""
            )
            return [{
                "type": "tool_call",
                "tool_name": event.get("tool_name") or event.get("name") or "tool",
                "tool_args": event.get("tool_args", event.get("args")) or {},
                "call_id": call_id,
                "status": event.get("status") or "running",
            }]
        if event_type == "tool_result":
            return [{
                "type": "tool_result",
                "tool_name": event.get("tool_name") or event.get("name") or "tool",
                "tool_output": event.get("tool_output", event.get("output")),
                "call_id": str(event.get("call_id") or event.get("run_id") or ""),
            }]
        if event_type == "error":
            return [
                {"type": "error", "message": event.get("message") or "Agent 运行失败"},
                {"type": "final", "usage": event.get("usage")},
            ]
        if event_type == "cancelled":
            chunks = []
            if not suppress_cancelled:
                chunks.append({"type": "error", "message": "Runtime 已取消当前 Run"})
            chunks.append({"type": "final", "usage": event.get("usage")})
            return chunks
        if event_type == "completed":
            model = event.get("model")
            if model:
                self._observed_model = str(model)
            return [{
                "type": "final",
                "output": event.get("output_text") or "",
                "usage": event.get("usage"),
                "metadata": event.get("metadata"),
            }]
        return []

    async def _cancel_unsupported_interaction(self, event: Mapping[str, Any]) -> str:
        run_id = str(event.get("run_id") or "").strip()
        handle = self.executor.find_handle(
            self.launch_context.runtime_type, run_id, self.session_id,
        )
        if handle is None:
            raise RuntimeError("Runtime 交互需要回包，但已找不到对应的 active Run")
        result = await self.executor.cancel(handle)
        value = str(getattr(result, "value", result))
        if value == "failed":
            raise RuntimeError("Runtime 交互需要回包，且取消当前 Run 失败")
        return value

    async def _close_interrupted(self, run_id: str) -> None:
        handle = self.executor.find_handle(
            self.launch_context.runtime_type, run_id, self.session_id,
        )
        if handle is not None:
            await self.executor.close(handle)

    async def aclose(self) -> None:
        if self._closed:
            return
        self._closed = True
        try:
            await self.executor.close_all()
        finally:
            try:
                adapter = self.composition.managed_a2a_adapter
                close_adapter = getattr(adapter, "close_app_resources", None)
                if callable(close_adapter):
                    result = close_adapter()
                    if inspect.isawaitable(result):
                        await result
            finally:
                if self._owns_session_service:
                    service = self._session_service_provider()
                    close = getattr(service, "aclose", None)
                    if callable(close):
                        await close()


async def _run_and_close(
    runner: CanonicalRuntimeRunner,
    *,
    show_thinking: bool,
    no_stream: bool,
    project_dir: str,
    no_alt_screen: bool,
) -> None:
    from ksadk.tui.loop import InteractionLoop

    try:
        loop = InteractionLoop(
            runner,
            show_thinking=show_thinking,
            no_stream=no_stream,
            project_dir=project_dir,
            no_alt_screen=no_alt_screen,
        )
        await loop.run_async()
    finally:
        await runner.aclose()


def run_runtime_tui(
    runner: CanonicalRuntimeRunner,
    *,
    show_thinking: bool = False,
    no_stream: bool = False,
    project_dir: str = ".",
    no_alt_screen: bool = False,
) -> None:
    """Run the canonical TUI and release resources in the same event loop."""

    asyncio.run(
        _run_and_close(
            runner,
            show_thinking=show_thinking,
            no_stream=no_stream,
            project_dir=project_dir,
            no_alt_screen=no_alt_screen,
        )
    )


__all__ = ["CanonicalRuntimeRunner", "run_runtime_tui"]
