"""New-turn message assembly for native LangGraph message graphs.

The graph schema and model nodes remain unchanged. Only a new root input may
replace messages; Command/resume paths never call this module.
"""

from __future__ import annotations

import operator
from typing import Any, get_origin

TURN_KEY = "ksadk_invocation_id"


def standard_messages(graph: Any) -> bool:
    from langgraph.channels.last_value import LastValue
    from langgraph.graph.message import add_messages

    channel = getattr(graph, "channels", {}).get("messages")
    return getattr(channel, "operator", None) in (add_messages, operator.add) or (
        type(channel) is LastValue and (channel.typ is list or get_origin(channel.typ) is list)
    )


def framework_summary(graph: Any) -> bool:
    # DeepAgents keeps a cutoff into its raw messages. Replacing that list would
    # invalidate the cutoff. LangChain's explicit middleware also owns its summary.
    return "_summarization_event" in getattr(graph, "channels", {}) or any(
        str(name).startswith("SummarizationMiddleware.") for name in getattr(graph, "nodes", {})
    )


async def checkpoint_messages(graph: Any, config: dict) -> list:
    from langchain_core.messages import convert_to_messages

    from ksadk.runtime.langgraph_checkpoint_view import _FRESH_READ, fresh_checkpoint_view

    saver = getattr(graph, "checkpointer", None)
    if not saver or getattr(saver, "_ksadk_resume_only", False):
        return []
    # A preparatory read must not consume the graph execution's fresh-turn read.
    # Use the existing orphan-tool repair on a copy, never update an old checkpoint.
    token = _FRESH_READ.set({"used": False})
    try:
        if not standard_messages(graph):
            # DeepAgents can use a DeltaChannel; its persisted value is a
            # sentinel, so let LangGraph reconstruct it through the public API.
            snapshot = await graph.aget_state(config)
            return convert_to_messages(snapshot.values.get("messages", []))
        saved = await saver.aget_tuple(config)
        saved = fresh_checkpoint_view(config, saved)
        return (
            convert_to_messages(saved.checkpoint.get("channel_values", {}).get("messages", []))
            if saved
            else []
        )
    finally:
        _FRESH_READ.reset(token)


def text_history(history: list) -> list:
    from langchain_core.messages import AIMessage, HumanMessage

    messages = []
    for row in history:
        content = row.get("content", "")
        if isinstance(content, str) and content.startswith(
            ("[tool_call]", "[tool_result]", "[approval_request]", "[approval_response]")
        ):
            continue
        if row.get("role") == "user":
            messages.append(HumanMessage(content=content))
        elif row.get("role") in ("model", "assistant"):
            messages.append(AIMessage(content=content))
    return messages


def current_hook_messages(messages: list, histories: list[list], user_input: Any) -> list:
    """Remove only a known history prefix from an existing prepare-state hook.

    The hook still receives its original history for business field mapping.
    Content equality is used for this prefix only, never to deduplicate real turns.
    """
    from langchain_core.messages import SystemMessage, convert_to_messages

    messages = convert_to_messages(messages)
    start = 0
    while start < len(messages) and isinstance(messages[start], SystemMessage):
        start += 1
    for history in histories:
        prefix = text_history(history)
        if not prefix:
            continue
        signatures = [(m.type, m.content) for m in prefix]
        candidate = messages[start : start + len(prefix)]
        if [(m.type, m.content) for m in candidate] != signatures:
            continue
        end = start + len(prefix)
        # Legacy SDK history includes the current user event. Some hooks use
        # that list directly instead of appending the current input once more.
        if (
            end == len(messages)
            and candidate[-1].type == "human"
            and candidate[-1].content == user_input
        ):
            end -= 1
        return [*messages[:start], *messages[end:]]
    return messages


def _before_missing_turn(native: list, rows: list) -> list:
    """Bound a native group that may have inherited the next turn's unmarked reply."""
    projected = text_history(rows)
    replies = [m for m in projected if m.type == "ai"]
    answers = [i for i, m in enumerate(native) if m.type == "ai" and not m.tool_calls]
    if len(answers) <= len(replies):
        return native
    # A graph can emit progress before a tool call. Find the end of this
    # turn locally, keeping the original tool pairs and structured messages.
    if replies:
        for index in answers[len(replies) - 1 :]:
            if native[index].text == replies[-1].content:
                return native[: index + 1]
    return projected


def effective_history(context: dict, saved: list) -> list:
    """Keep native tool/content blocks for retained turns when a saver has them."""
    from langchain_core.messages import SystemMessage

    previous = []
    groups: dict[str, list] = {}
    turn = ""
    for message in saved:
        if isinstance(message, SystemMessage) and message.response_metadata.get(TURN_KEY):
            continue  # Request policy/ambient context is rebuilt for the new turn.
        marker = message.response_metadata.get(TURN_KEY)
        if marker:
            turn = marker
        if turn == context.get("invocation_id"):
            break  # A retry must not append its current input again.
        previous.append(message)
        if turn and not isinstance(message, SystemMessage):
            groups.setdefault(turn, []).append(message)
    rows = context.get("history") or []
    turns = context.get("turns") or []
    input_turns = {
        key for key, messages in groups.items() if any(m.type == "human" for m in messages)
    }
    native_text = [
        (m.type, m.content)
        for m in previous
        if m.type in {"human", "ai"} and m.content and not getattr(m, "tool_calls", None)
    ]
    session_text = [(m.type, m.content) for m in text_history(rows)]
    if (
        context.get("uncompacted")
        and previous
        and (
            not rows
            or native_text == session_text
            or (
                turns
                and next(reversed(groups), None) == turns[-1]["invocation_id"]
                and all(t["invocation_id"] in input_turns for t in turns)
                and sum(role == "human" for role, _ in native_text)
                >= sum(role == "human" for role, _ in session_text)
            )
        )
    ):
        # Preserve checkpoint-only history as well, e.g. after a local session
        # store restart. No raw prefix has been replaced by an SDK summary yet.
        return previous

    # Application-owned system messages may live in checkpoint state; they are
    # not part of the SDK transcript summary and must remain available.
    result = [m for m in previous if isinstance(m, SystemMessage)]
    # Align from the latest turn so an identical, compacted prefix cannot
    # claim a retained turn. Consume its rows even when no checkpoint survived.
    cursor = len(rows)
    chunks = []
    missing_next = False
    for retained in reversed(turns):
        expected = retained["history"]
        if not cursor:
            break
        if not expected:
            continue
        key = retained["invocation_id"]
        for index in range(cursor - len(expected), -1, -1):
            end = index + len(expected)
            if rows[index:end] != expected:
                continue
            chunks.append(text_history(rows[end:cursor]))
            native = groups.get(key, [])
            if key not in input_turns:
                native = text_history(expected)
            elif missing_next:
                native = _before_missing_turn(native, expected)
            chunks.append(native)
            cursor = index
            break
        missing_next = key not in groups
    result.extend(text_history(rows[:cursor]))
    for chunk in reversed(chunks):
        result.extend(chunk)
    return result


def merge_hook_current(
    sdk_messages: list, hook_messages: Any, user_input: Any, histories: list[list]
) -> list:
    """Keep hook policy and its final user input; SDK supplies prior history."""
    from copy import deepcopy

    from langchain_core.messages import HumanMessage, SystemMessage, convert_to_messages
    from langgraph.types import Overwrite

    result = deepcopy(sdk_messages)
    if isinstance(hook_messages, Overwrite):
        hook_messages = hook_messages.value
    if not isinstance(hook_messages, (list, tuple)):
        return result
    try:
        supplied = convert_to_messages(hook_messages)
    except (TypeError, ValueError, NotImplementedError):
        return result

    def text(content):
        if isinstance(content, str):
            return content
        if isinstance(content, list):
            return "\n".join(
                part["text"]
                for part in content
                if isinstance(part, dict)
                and part.get("type") in {"text", "input_text"}
                and isinstance(part.get("text"), str)
            )
        return None

    def has_input_block(content, expected):
        return isinstance(content, list) and any(
            isinstance(part, dict)
            and part.get("type") in {"text", "input_text"}
            and part.get("text") in expected
            for part in content
        )

    policies = [m for m in result if isinstance(m, SystemMessage)]
    for message in supplied:
        if isinstance(message, SystemMessage) and not any(
            m.content == message.content for m in policies
        ):
            policies.append(deepcopy(message))
    current = [m for m in result if not isinstance(m, SystemMessage)]
    # Legacy hooks may translate the current question or return image-only
    # content. Their final user message is the current-input contract; requiring
    # equality with the original request would silently discard that behavior.
    # A completed historical turn (ending in AI/tool output) is never current.
    if current and isinstance(current[-1], HumanMessage):
        original = current[-1]
        expected = {
            value
            for value in (text(original.content), user_input)
            if isinstance(value, str) and value
        }
        tail = [m for m in supplied if not isinstance(m, SystemMessage)][-1:]
        match = tail[0] if tail and isinstance(tail[0], HumanMessage) else None
        if match is not None:
            anchored = (
                (original.id is not None and match.id == original.id)
                or text(match.content) in expected
                or has_input_block(match.content, expected)
            )
            # Only an exact known history-only replay can be discarded here.
            # A transformed current input may legitimately equal an older turn.
            body = [(m.type, m.content) for m in supplied if not isinstance(m, SystemMessage)]
            if not anchored and any(
                body == [(m.type, m.content) for m in text_history(history)]
                for history in histories
                if history
            ):
                match = None
        if match is not None:
            replacement = deepcopy(match)
            # Retain SDK-provided attachments even when an old text-only hook
            # knows nothing about the current multimodal request.
            if isinstance(original.content, list):
                blocks = (
                    replacement.content
                    if isinstance(replacement.content, list)
                    else [{"type": "text", "text": replacement.content}]
                )
                for block in original.content:
                    if (
                        isinstance(block, dict)
                        and block.get("type") not in {"text", "input_text"}
                        and block not in blocks
                    ):
                        blocks.append(deepcopy(block))
                replacement = replacement.model_copy(update={"content": blocks})
            current[-1] = replacement
    return [*policies, *current]
