"""Adapt the current AG-UI user turn before admission or local execution."""

from __future__ import annotations

import base64
import re
from collections.abc import Mapping
from typing import Any

from ag_ui.core import RunAgentInput, UserMessage

from ksadk.conversations.attachments import _MAX_PROCESS_BYTES


class InvalidAttachment(ValueError):
    """A public error. Never include the supplied content or URI."""


def run_started_input(request: RunAgentInput) -> RunAgentInput | None:
    # The optional SSE echo can include every previous attachment too. Do not
    # mutate the original request, which also participates in hosted admission.
    if any(
        isinstance(message.content, list)
        for message in request.messages
        if isinstance(message, UserMessage)
    ):
        return None
    return request


def user_content(message: UserMessage, *, hosted: bool = False) -> str | list[dict[str, Any]]:
    """Map typed parts to the same ordered content blocks used by RunAgent."""
    if isinstance(message.content, str):
        return message.content
    blocks: list[dict[str, Any]] = []
    remaining = _MAX_PROCESS_BYTES
    if sum(part.type != "text" for part in message.content) > 16:
        raise InvalidAttachment("Too many AG-UI attachments")
    for part in message.content:
        if part.type == "text":
            blocks.append({"type": "input_text", "text": part.text})
            continue
        # Only Server can bind an upload to the authenticated owner and Agent.
        # Keep this opaque during preparation. Never dereference it locally.
        if (hosted and part.type in ("image", "document") and part.source.type == "file"
                and re.fullmatch(r"ae-upload://[a-f0-9]{32}(?:\.[\w-]{1,32})?", part.source.value)):
            key = "image_url" if part.type == "image" else "file_url"
            blocks.append({"type": "input_image" if key == "image_url" else "input_file",
                           key: part.source.value})
            continue
        # A FileSource is a provider-specific opaque ID. The SDK cannot verify
        # its owner here. Do not open paths or fetch arbitrary URLs as the Agent.
        if part.type not in ("image", "document") or part.source.type != "data":
            raise InvalidAttachment("Expected an inline AG-UI image or document")
        mime = part.source.mime_type.strip().lower()
        if not re.fullmatch(r"[a-z0-9.+-]+/[a-z0-9.+-]+", mime) or (
            mime.startswith("image/") != (part.type == "image")
        ):
            raise InvalidAttachment("Invalid AG-UI attachment MIME type")
        value = part.source.value
        if len(value) > 4 * ((remaining + 2) // 3):
            raise InvalidAttachment("AG-UI attachments exceed the inline size limit")
        try:
            size = len(base64.b64decode(value, validate=True))
        except ValueError:
            raise InvalidAttachment("Invalid AG-UI attachment data") from None
        if not size or size > remaining:
            raise InvalidAttachment("Empty or oversized AG-UI attachment")
        remaining -= size
        if part.type == "image":
            block = {"type": "input_image", "image_url": f"data:{mime};base64,{value}"}
        else:
            block = {"type": "input_file", "file_data": value, "mime_type": mime}
        name = part.metadata.get("filename") if isinstance(part.metadata, Mapping) else None
        if name is not None:
            if (
                not isinstance(name, str)
                or not name.strip()
                or name.strip() in {".", ".."}
                or re.search(r"[/\\\x00-\x1f\x7f]", name)
            ):
                raise InvalidAttachment("Invalid AG-UI attachment filename")
            block["displayName" if part.type == "image" else "filename"] = name.strip()
        blocks.append(block)
    if all(block["type"] == "input_text" for block in blocks):
        return "".join(block["text"] for block in blocks)
    return blocks
