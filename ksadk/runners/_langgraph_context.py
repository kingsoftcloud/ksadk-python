"""New-turn message assembly for native LangGraph message graphs.

The graph schema and model nodes remain unchanged. Only a new root input may
replace messages; Command/resume paths never call this module.
"""

from __future__ import annotations

import operator
from collections import Counter
from itertools import pairwise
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


def _receipt_count(rows: list) -> int:
    return sum(str(row.get("content", "")).startswith("[tool_result]") for row in rows)


def _without_joined_projection(native: list, missing: list[tuple[list, list]]) -> list:
    """Drop only exact legacy text replays of two missing, distinct inputs.

    Old projections joined a stranded question to its successor and appended
    this unmarked block to the preceding native turn on every new request.
    Never discard native tool calls, rich content or application metadata.
    """
    if len(missing) < 2:
        return native
    stranded, following = missing[-1][1], missing[-2][1]
    if [m.type for m in stranded] != ["human"] or len(following) < 2:
        return native
    if following[0].type != "human" or any(m.type != "ai" for m in following[1:]):
        return native
    expected = [("human", stranded[0].text + "\n" + following[0].text)]
    expected.extend(("ai", m.content) for m in following[1:])
    end = len(native)
    while end >= len(expected):
        block = native[end - len(expected) : end]
        if any(
            m.response_metadata
            or m.additional_kwargs
            or m.name
            or getattr(m, "tool_calls", None)
            or getattr(m, "invalid_tool_calls", None)
            or getattr(m, "usage_metadata", None)
            or (m.type, m.content) != signature
            for m, signature in zip(block, expected)
        ):
            break
        end -= len(expected)
    return native[:end]


def _split_unmarked_replies(native: list, rows: list, missing: list[tuple[list, list]]) -> list:
    """Recover native replies that lost their input marker, newest first.

    A progress message can repeat the final answer before a tool call. Match
    the missing suffix from the right and split only between completed replies.
    Never use the first matching text as the end of the preceding turn.
    """

    def reply_texts(messages):
        return [m.text.strip() for m in messages if m.type == "ai"]

    native = _without_joined_projection(native, missing)
    answers = [i for i, m in enumerate(native) if m.type == "ai" and not m.tool_calls]
    own = reply_texts(text_history(rows))
    pending = [reply_texts(messages) for _, messages in missing]
    # A neighbouring turn may be completely absent. Only earlier, retained
    # turns can establish a boundary. Equal replies have distinct occurrences.
    earlier = Counter(texts[-1] for texts in [own, *pending] if texts)
    # The preceding turn must retain its own receipts even when the missing
    # turn was entirely absent and both answers read e.g. "done".
    receipts = _receipt_count(rows)
    has_receipt_rows = receipts or any(_receipt_count(history) for history, _ in missing)
    floor = 0
    for i, message in enumerate(native):
        if message.response_metadata.get(TURN_KEY) or message.type == "human":
            floor = i + 1
        if message.type == "tool" and receipts:
            floor = i + 1
            receipts -= 1
    end = len(native)
    for (expected, projected), replies in zip(missing, pending):
        if not replies:
            continue
        earlier[replies[-1]] -= 1
        if len(answers) < len(own) + len(replies):
            continue
        tail = answers[-len(replies) :]
        if tail[-1] != end - 1 or any(
            native[i].text.strip() != text for i, text in zip(tail, replies)
        ):
            continue
        # An unmarked turn can itself start with progress before a tool call.
        boundary = len(answers) - len(replies) - 1
        while boundary >= 0 and not earlier[native[answers[boundary]].text.strip()]:
            boundary -= 1
        if boundary < 0 and not rows:
            # Never import an unrelated, unmarked checkpoint prefix.
            boundary = len(answers) - len(replies) - 1
        start = answers[boundary] + 1 if boundary >= 0 else 0
        if start < floor or boundary + 1 < len(own):
            continue
        # A repeated answer alone cannot transfer a neighbouring tool result
        # to an absent turn. Require supporting history for that ambiguous case.
        if not _receipt_count(expected) and any(m.type == "tool" for m in native[start:end]):
            if has_receipt_rows:
                continue
            if own and own[-1] == replies[-1] and not any(m.type == "tool" for m in native[:start]):
                continue
        # The native suffix includes complete tool calls, receipts and rich
        # content which the text projection cannot reconstruct.
        projected[:] = [m for m in projected if m.type == "human"] + native[start:end]
        end = start
        del answers[boundary + 1 :]
    return native[:end]


def _attach_leading_tools(groups: dict, turns: list, *, allow_prefix: bool) -> None:
    """A missing input can leave the turn marker only on the final reply."""
    retained = {t["invocation_id"]: t["history"] for t in turns}
    # A missing turn need not have a group at all. Only adjacent checkpoint
    # groups can share a pair, and never reach across a compacted prefix.
    for left, right in pairwise(groups):
        if right not in retained or not (left in retained or (not left and allow_prefix)):
            continue
        previous, native = groups[left], groups[right]
        if native[0].type != "ai" or previous[-1].type != "tool":
            continue
        count = _receipt_count(retained[right])
        # A later turn without an input can append its tools *after* this
        # marked answer. Only count results for calls starting in this group.
        if native[0].tool_calls:
            count -= sum(m.type == "tool" for m in native)
        if count <= 0:
            continue
        reserved = _receipt_count(retained[left]) if left else 0
        if sum(m.type == "tool" for m in previous) < count + reserved:
            continue
        # Only move complete, unmarked call/result sets. A parallel call
        # must not be split even when the history has fewer receipts.
        results = []
        for index in range(len(previous) - 1, -1, -1):
            message = previous[index]
            if message.response_metadata.get(TURN_KEY):
                break
            if message.type == "tool":
                results.append(message.tool_call_id)
                continue
            calls = getattr(message, "tool_calls", None)
            if not calls or Counter(c["id"] for c in calls) != Counter(results):
                break
            count -= len(results)
            results.clear()
            if count == 0:
                native[:0] = previous[index:]
                del previous[index:]
            if count <= 0:
                break


def _restore_progress(previous: list, rows: list, following: list) -> None:
    """Keep progress before a recovered tool call but after its question."""
    if len(following) < 2 or not getattr(following[1], "tool_calls", None):
        return
    # An answer immediately after the previous turn's last receipt gives us
    # a boundary even when the next progress update repeats that answer.
    index = len(previous)
    while index and previous[index - 1].type == "ai" and not previous[index - 1].tool_calls:
        index -= 1
    if not index or previous[index - 1].type != "tool" or index + 1 >= len(previous):
        return
    replies = [m.text.strip() for m in text_history(rows) if m.type == "ai"]
    updates = previous[index + 1 :]
    if replies == [previous[index].text.strip()] and not any(
        m.response_metadata.get(TURN_KEY) for m in updates
    ):
        following[1:1] = updates
        del previous[index + 1 :]


def _align_complete_replies(groups: dict, turns: list, *, allow_prefix: bool) -> dict | None:
    """Restore missing question boundaries when every retained reply is present.

    A delayed marker can be on the second call, after progress, or on the answer.
    Counting all receipts in that marker's group also counts unmarked *later*
    turns. Walk the retained sequence once instead, stopping at each confirmed
    answer. Never split a tool batch or cross a conflicting turn marker.
    """
    if not turns:
        return None
    first = turns[0]["invocation_id"]
    keys = list(groups)
    if first in groups and groups[first][0].type == "human":
        start = keys.index(first)
    elif allow_prefix and keys and keys[0] in ("", first):
        start = 0
    else:
        return None  # Never recover an unmarked prefix behind a summary.

    native = [m for key in keys[start:] for m in groups[key]]
    aligned = {}
    cursor = 0
    for turn in turns:
        key, rows = turn["invocation_id"], turn["history"]
        projected = text_history(rows)
        if [m.type for m in projected] != ["human", "ai"] or cursor == len(native):
            return None
        receipts = _receipt_count(rows)
        if native[cursor].type == "human":
            if native[cursor].response_metadata.get(TURN_KEY) != key:
                return None
            messages = [native[cursor]]
            cursor += 1
        else:
            question = projected[0]
            question.response_metadata[TURN_KEY] = key
            messages = [question]
        pending = Counter()
        while cursor < len(native):
            m = native[cursor]
            if m.response_metadata.get(TURN_KEY) not in (None, "", key):
                return None
            cursor += 1
            if m.type == "tool":
                if not pending[m.tool_call_id]:
                    return None
                pending[m.tool_call_id] -= 1
                if not pending[m.tool_call_id]:
                    del pending[m.tool_call_id]
                receipts -= 1
            elif m.type != "ai" or pending:
                return None
            elif m.tool_calls:
                if len(m.tool_calls) > receipts:
                    return None
                pending.update(call["id"] for call in m.tool_calls)
            elif not receipts:
                if m.text.strip() != projected[-1].text.strip():
                    return None
                messages.append(m)
                break
            elif not aligned and not native[0].response_metadata.get(TURN_KEY):
                # No preceding anchor distinguishes progress from unrelated text.
                return None
            messages.append(m)
        else:
            return None
        aligned[key] = messages
    return aligned if cursor == len(native) else None


def _canceled_tool_call(message):
    """Keep native tool records and opaque/signed blocks, not unfinished plans."""
    content = message.content
    if isinstance(content, str):
        content = ""
    elif isinstance(content, list):
        content = [
            block for block in content
            if not isinstance(block, str) and not (
                isinstance(block, dict)
                and block.get("type") in ("text", "output_text")
                # Responses uses id, annotations and phase on ordinary text.
                # Leave unknown fields (including signatures and extras) opaque.
                and block.keys() <= {"type", "text", "index", "id", "annotations", "phase"}
            )
        ]
    if content == message.content:
        return message
    return message.model_copy(update={"content": content})


def effective_history(context: dict, saved: list) -> list:
    """Keep native tool/content blocks for retained turns when a saver has them."""
    from langchain_core.messages import HumanMessage, SystemMessage

    from ksadk.conversations._canceled_turns import CANCELED_TOOL_HISTORY

    previous = []
    groups: dict[str, list] = {}
    canceled = set(context.get("canceled_invocations") or ())
    turn = ""
    for message in saved:
        if isinstance(message, SystemMessage) and message.response_metadata.get(TURN_KEY):
            continue  # Request policy/ambient context is rebuilt for the new turn.
        marker = message.response_metadata.get(TURN_KEY)
        if marker:
            turn = marker
        if turn == context.get("invocation_id"):
            break  # A retry must not append its current input again.
        if turn in canceled and not isinstance(message, SystemMessage):
            # Do not restore an abandoned human input via the native fast path.
            # Preserve paired tool messages, including unknown-outcome markers.
            if not getattr(message, "tool_calls", None) and message.type != "tool":
                continue
            if message.type == "ai":
                message = _canceled_tool_call(message)
            if turn not in groups:
                notice = HumanMessage(
                    content=CANCELED_TOOL_HISTORY, response_metadata={TURN_KEY: turn}
                )
                groups[turn] = [notice]
                previous.append(notice)
        previous.append(message)
        if not isinstance(message, SystemMessage):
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
    if turns and any(t["invocation_id"] not in input_turns for t in turns):
        aligned = _align_complete_replies(
            groups, turns, allow_prefix=bool(context.get("uncompacted"))
        )
        if aligned is not None:
            groups = aligned
            input_turns = set(aligned)
    _attach_leading_tools(groups, turns, allow_prefix=bool(context.get("uncompacted")))
    # Align from the latest turn so an identical, compacted prefix cannot
    # claim a retained turn. Consume its rows even when no checkpoint survived.
    cursor = len(rows)
    chunks = []
    missing = []
    recovered = []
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
            if native and missing:
                native = _split_unmarked_replies(native, expected, missing)
                missing.clear()
            if recovered and end == cursor:
                _restore_progress(native, expected, recovered)
            recovered = []
            if key not in input_turns:
                projected = text_history(expected)
                inputs = [m for m in projected if m.type == "human"]
                for message in inputs:
                    message.response_metadata[TURN_KEY] = key
                if native:
                    # The marker survived on a reply or a tool call.
                    native = inputs + native
                else:
                    native = projected
                    missing.append((expected, native))
                recovered = native
            chunks.append(native)
            cursor = index
            break
    if missing and groups.get("") and context.get("uncompacted") and not cursor:
        # No prior marker exists if the very first question was lost.
        _split_unmarked_replies(groups[""], [], missing)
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
                # Each block supplied by the hook accounts for one occurrence.
                # Two different uploads can produce identical image data URLs.
                unmatched = list(blocks)
                for block in original.content:
                    if not isinstance(block, dict) or block.get("type") in {"text", "input_text"}:
                        continue
                    if block in unmatched:
                        unmatched.remove(block)
                    else:
                        blocks.append(deepcopy(block))
                replacement = replacement.model_copy(update={"content": blocks})
            current[-1] = replacement
    return [*policies, *current]
