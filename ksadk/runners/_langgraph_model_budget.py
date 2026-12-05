"""Request-local model projection; never modify graph messages or checkpoints.

The public BaseChatModel boundaries cover custom StateGraph nodes as well as
create_agent, including sync nodes executed by LangGraph's executor. Outside a
SDK graph invocation these wrappers are exact pass-throughs.
"""

from __future__ import annotations

import asyncio
import inspect
import json
import logging
from concurrent.futures import ThreadPoolExecutor
from contextvars import ContextVar
from functools import wraps

from langchain_core.callbacks import BaseCallbackHandler
from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import AIMessage, ToolMessage

from ksadk.conversations.context import summarize_event_groups
from ksadk.conversations.model_context import (
    estimate_text_tokens,
    get_effective_context_window_tokens,
    normalize_model_metadata,
)
from ksadk.conversations.semantic_summary import summarize_compaction
from ksadk.sessions.base import SessionEvent

_SCOPE = ContextVar("ksadk_langgraph_model_budget", default=None)
_INSTALLED = False
logger = logging.getLogger(__name__)


def _tokens(messages):
    return sum(
        8 + estimate_text_tokens(json.dumps(m.model_dump(), ensure_ascii=False, default=str))
        for m in messages
    )


def _complete_tool_groups(messages):
    """Only collapse whole, completed exchanges; pending calls remain verbatim."""
    groups = []
    i = 0
    while i < len(messages):
        message = messages[i]
        calls = getattr(message, "tool_calls", None)
        if isinstance(message, AIMessage) and calls:
            pending = {c["id"] for c in calls}
            expected = set(pending)
            received = []
            j = i + 1
            while j < len(messages) and isinstance(messages[j], ToolMessage):
                received.append(messages[j].tool_call_id)
                pending.discard(messages[j].tool_call_id)
                j += 1
            if (
                not pending
                and set(received) == expected
                and len(received) == len(expected) == len(calls)
            ):
                groups.append((i, j))
            i = j
        else:
            i += 1
    return groups


async def _project(messages, kwargs, *, force=False):
    scope = _SCOPE.get()
    if scope is None:
        return messages
    metadata, model = scope
    # Leave room for tool schemas and provider framing, in addition to the
    # output reserve already accounted for by the shared context policy.
    schema_tokens = estimate_text_tokens(
        json.dumps(kwargs.get("tools", []), ensure_ascii=False, default=str)
    )
    budget = max(1, int(get_effective_context_window_tokens(metadata) * 0.8) - schema_tokens)
    if force:
        budget = min(budget, max(1, _tokens(messages) // 2))
    if _tokens(messages) <= budget:
        return messages
    groups = _complete_tool_groups(messages)
    if not groups:
        return messages  # Never silently cut a user's input or system policy.
    removed = set()
    spans = []
    for start, end in groups:
        removed.update(range(start, end))
        # Keep summaries on their side of every retained message. Only directly
        # adjacent exchanges can share a summary at the first exchange's position.
        if spans and spans[-1][1] == start:
            spans[-1][1] = end
        else:
            spans.append([start, end])
        remaining = [m for index, m in enumerate(messages) if index not in removed]
        # Prefer keeping the latest result verbatim; reserve bounded summary space.
        if _tokens(remaining) <= budget - min(1024, budget // 4):
            break

    receipt_texts = [
        "Completed tool receipts (already executed): "
        + json.dumps(
            [{"id": m.tool_call_id, "name": m.name, "status": m.status}
             for m in messages[start:end] if isinstance(m, ToolMessage)],
            ensure_ascii=False,
        )
        + "\n"
        for start, end in spans
    ]
    available = (budget - _tokens(remaining) - _tokens([
        AIMessage(content=text) for text in receipt_texts
    ]) - 32 * len(spans)) // len(spans)
    if available <= 0:
        return messages

    summaries = {}
    strategies = set()
    for span_index, ((start, end), receipt_text) in enumerate(zip(spans, receipt_texts)):
        events = [
            [
                SessionEvent(
                    event_type="assistant_message",
                    content={
                        "text": f"Completed tool exchange: {getattr(m, 'tool_call_id', '')} "
                        + json.dumps(m.model_dump(), ensure_ascii=False, default=str)
                    },
                )
                for m in messages[group_start:group_end]
            ]
            for group_start, group_end in groups
            if start <= group_start < end
        ]
        if span_index == 0:
            result = await summarize_compaction(
                groups_to_compact=events,
                previous_summary="",
                pinned_state={},
                model_metadata=metadata,
                model=model,
            )
            strategies.add(result.summary_strategy)
            text = result.summary_text
        else:
            # Bound model latency to one summary RPC per projection even when
            # many retained user messages split the compacted exchanges.
            strategies.add("extractive")
            text = summarize_event_groups(events)
        if estimate_text_tokens(text) > available:
            marker = (
                "\n[Summary shortened to fit model context; "
                "original tool results remain in execution history.]"
            )
            if estimate_text_tokens(marker) > available:
                text = ""
            else:
                lo, hi = 0, len(text)
                while lo < hi:
                    mid = (lo + hi + 1) // 2
                    if estimate_text_tokens(text[:mid] + marker) <= available:
                        lo = mid
                    else:
                        hi = mid - 1
                text = text[:lo] + marker
        summaries[start] = AIMessage(content=receipt_text + text)
    projected = [
        summaries.get(index, message)
        for index, message in enumerate(messages)
        if index in summaries or index not in removed
    ]
    # A bad/oversized summary must not replace a smaller original request.
    if _tokens(projected) <= budget and _tokens(projected) < _tokens(messages):
        logger.info(
            "LangGraph model context compacted: %s -> %s estimated tokens (%s); "
            "graph state unchanged",
            _tokens(messages),
            _tokens(projected),
            ", ".join(sorted(strategies)),
        )
        return projected
    return messages


def _sync_project(messages, kwargs, *, force=False):
    if _SCOPE.get() is None:
        return messages
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(_project(messages, kwargs, force=force))
    # A synchronous user node may itself run on an event loop. Do not nest
    # asyncio.run or share loop-bound clients; the summarizer creates its client.
    from contextvars import copy_context

    with ThreadPoolExecutor(max_workers=1) as pool:
        return pool.submit(
            copy_context().run, lambda: asyncio.run(_project(messages, kwargs, force=force))
        ).result()


def _track_output(args, kwargs):
    """Observe implicit streaming without changing the caller's callback manager."""
    emitted = [False]
    if _SCOPE.get() is None:
        return args, kwargs, emitted

    class OutputObserver(BaseCallbackHandler):
        run_inline = True

        def on_llm_new_token(self, token, **kwargs):
            emitted[0] = True

    observer = OutputObserver()
    callbacks = args[1] if len(args) > 1 else kwargs.get("callbacks")
    if callbacks is None or isinstance(callbacks, list):
        callbacks = [*(callbacks or []), observer]
    else:
        callbacks = callbacks.copy()
        callbacks.add_handler(observer, inherit=True)
    if len(args) > 1:
        args = (args[0], callbacks, *args[2:])
    else:
        kwargs = {**kwargs, "callbacks": callbacks}
    return args, kwargs, emitted


def install_model_budget():
    global _INSTALLED
    if _INSTALLED:
        return
    original_generate = BaseChatModel.generate
    original_agenerate = BaseChatModel.agenerate
    original_stream = BaseChatModel.stream
    original_astream = BaseChatModel.astream

    def retry(exc, attempt, emitted=False, had_tools=False):
        from ksadk.conversations.runtime_input import _is_prompt_too_long_error

        if _SCOPE.get() is None or not _is_prompt_too_long_error(exc):
            return False
        if getattr(exc, "ksadk_model_boundary_failure", False):
            return False
        if attempt or emitted:
            # The outer conversation retry must never replay completed tools.
            if emitted or had_tools:
                exc.ksadk_model_boundary_failure = True
            return False
        return True

    @wraps(original_generate)
    def generate(self, messages, *args, **kwargs):
        args, kwargs, emitted = _track_output(args, kwargs)
        for attempt in range(2):
            rows = [_sync_project(row, kwargs, force=bool(attempt)) for row in messages]
            try:
                return original_generate(self, rows, *args, **kwargs)
            except Exception as exc:
                if not retry(
                    exc,
                    attempt,
                    emitted=emitted[0],
                    had_tools=any(isinstance(m, ToolMessage) for row in messages for m in row),
                ):
                    raise

    @wraps(original_agenerate)
    async def agenerate(self, messages, *args, **kwargs):
        args, kwargs, emitted = _track_output(args, kwargs)
        for attempt in range(2):
            rows = [await _project(row, kwargs, force=bool(attempt)) for row in messages]
            try:
                return await original_agenerate(self, rows, *args, **kwargs)
            except Exception as exc:
                if not retry(
                    exc,
                    attempt,
                    emitted=emitted[0],
                    had_tools=any(isinstance(m, ToolMessage) for row in messages for m in row),
                ):
                    raise

    @wraps(original_stream)
    def stream(self, input, *args, **kwargs):
        emitted = False
        for attempt in range(2):
            projected = input
            if _SCOPE.get() is not None:
                projected = _sync_project(
                    self._convert_input(input).to_messages(), kwargs, force=bool(attempt)
                )
            try:
                for item in original_stream(self, projected, *args, **kwargs):
                    emitted = True
                    yield item
                return
            except Exception as exc:
                if not retry(
                    exc,
                    attempt,
                    emitted,
                    had_tools=bool(
                        _SCOPE.get() is not None
                        and any(
                            isinstance(m, ToolMessage)
                            for m in self._convert_input(input).to_messages()
                        )
                    ),
                ):
                    raise

    @wraps(original_astream)
    async def astream(self, input, *args, **kwargs):
        emitted = False
        for attempt in range(2):
            projected = input
            if _SCOPE.get() is not None:
                projected = await _project(
                    self._convert_input(input).to_messages(), kwargs, force=bool(attempt)
                )
            try:
                async for item in original_astream(self, projected, *args, **kwargs):
                    emitted = True
                    yield item
                return
            except Exception as exc:
                if not retry(
                    exc,
                    attempt,
                    emitted,
                    had_tools=bool(
                        _SCOPE.get() is not None
                        and any(
                            isinstance(m, ToolMessage)
                            for m in self._convert_input(input).to_messages()
                        )
                    ),
                ):
                    raise

    BaseChatModel.generate = generate
    BaseChatModel.agenerate = agenerate
    BaseChatModel.stream = stream
    BaseChatModel.astream = astream
    _INSTALLED = True


def model_budget_scope(method):
    """Bind only during graph execution; nesting keeps the outer request policy."""

    def enter(payload):
        install_model_budget()
        if _SCOPE.get() is not None:
            return None
        return _SCOPE.set(
            (normalize_model_metadata(payload.get("model_metadata")), payload.get("model"))
        )

    if inspect.isasyncgenfunction(method):

        @wraps(method)
        async def stream(self, input_data, *args, **kwargs):
            iterator = method(self, input_data, *args, **kwargs)
            try:
                while True:
                    token = enter(input_data)
                    try:
                        item = await anext(iterator)
                    except StopAsyncIteration:
                        return
                    finally:
                        if token is not None:
                            _SCOPE.reset(token)
                    # The consumer runs outside our model projection scope.
                    yield item
            finally:
                token = enter(input_data)
                try:
                    await iterator.aclose()
                finally:
                    if token is not None:
                        _SCOPE.reset(token)

        return stream

    @wraps(method)
    async def invoke(self, input_data, *args, **kwargs):
        token = enter(input_data)
        try:
            return await method(self, input_data, *args, **kwargs)
        finally:
            if token is not None:
                _SCOPE.reset(token)

    return invoke
