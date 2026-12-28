"""Bridge Chat Completions reasoning deltas for SDK-owned LangGraph v3 runs."""

from __future__ import annotations

from typing import Any

from langchain_core.messages.block_translators import get_translator, register_translator

_MARKER = "ksadk_openai_reasoning_delta"


def _native_run() -> bool:
    from langgraph.config import get_config

    from ksadk.events.adapters._langgraph_model_tasks import NativeModelTasks

    try:
        callbacks = get_config().get("callbacks")
    except RuntimeError:  # outside a graph
        return False
    handlers = getattr(callbacks, "handlers", callbacks)
    return isinstance(handlers, (list, tuple)) and any(
        isinstance(handler, NativeModelTasks) for handler in handlers
    )


def install_openai_reasoning() -> None:
    """Keep the provider's translator authoritative for native blocks and tools."""
    translator = get_translator("openai")
    if not translator:
        return
    original = translator["translate_content_chunk"]
    if getattr(original, "__module__", None) != "langchain_core.messages.block_translators.openai":
        # Already wrapped, or the application registered its own translator.
        return

    def translate(chunk):
        blocks = original(chunk)
        text = chunk.additional_kwargs.get("reasoning_content")
        if (
            isinstance(chunk.content, str)
            and isinstance(text, str)
            and text
            and not any(block.get("type") == "reasoning" for block in blocks)
            and _native_run()
        ):
            return [{"type": "reasoning", "reasoning": text, "extras": {_MARKER: True}}, *blocks]
        return blocks

    register_translator("openai", translator["translate_content"], translate)


def restore_openai_message(response: Any) -> None:
    """v3 reassembles stream blocks into the node result. Keep the original payload."""
    for row in getattr(response, "generations", ()):
        for output in row:
            message = getattr(output, "message", None)
            if not getattr(message, "additional_kwargs", {}).get("reasoning_content"):
                continue
            content = getattr(message, "content", None)
            if not isinstance(content, list):
                continue
            restored = []
            removed = 0
            for block in content:
                if isinstance(block, dict):
                    if block.get("type") == "reasoning" and block.get("extras") == {_MARKER: True}:
                        removed += 1
                        continue
                    if removed and isinstance(block.get("index"), int):
                        block = {**block, "index": block["index"] - removed}
                restored.append(block)
            if removed:
                message.content = restored
