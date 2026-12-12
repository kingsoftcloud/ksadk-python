"""Reuse conversation preparation without admitting client-owned execution state."""

from collections.abc import Mapping

from ksadk.runtime.adapter import ConversationPreprocessingRequest
from ksadk.runtime_context import TRUSTED_IDENTITY_METADATA_KEY


def is_responses_attachment_turn(command):
    content = command.payload.get("content")
    # RunAgent can enqueue one multipart user turn without a conversation
    # envelope. Its attachment parts are not individual history messages.
    return (
        command.source.kind == "responses"
        and isinstance(content, list)
        and all(
            isinstance(row, dict) and "role" not in row
            and row.get("type") in ("input_text", "input_image", "input_file")
            for row in content
        )
        and any(row["type"] in ("input_image", "input_file") for row in content)
    )


def conversation_input(command, *, invocation_identity, invocation_id):
    options = command.payload.get("runtime_options")
    raw = options.get("conversation") if isinstance(options, Mapping) else None
    content = command.payload.get("content")
    multipart = is_responses_attachment_turn(command)
    if not isinstance(raw, Mapping):
        if not multipart:
            return None
        raw = {"request_metadata": {"transport": "responses"}}
    messages = (
        list(content)
        if not multipart
        and isinstance(content, list)
        and all(isinstance(row, dict) for row in content)
        else [{"role": "user", "content": content}]
    )
    # Never copy prepared_turn, thread/checkpoint references, input messages or
    # an arbitrary StartRequest from a wire request. Preparation and identity
    # still run inside the same Worker and the existing model-policy pipeline.
    fields = {
        key: raw[key] for key in (
            "model_metadata", "model_options", "instructions", "custom_metadata", "account_id",
        ) if key in raw and raw[key] is not None
    }
    metadata = raw.get("request_metadata")
    metadata = {
        key: metadata[key] for key in (
            "agentengine", "tool_approval_mode", "previous_response_id", "responses_conversation",
            "transport", "prompt_cache_key", "safety_identifier",
        ) if isinstance(metadata, Mapping) and key in metadata
    }
    metadata["invocation_id"] = invocation_id
    if isinstance(invocation_identity, Mapping):
        metadata[TRUSTED_IDENTITY_METADATA_KEY] = dict(invocation_identity)
    return ConversationPreprocessingRequest(
        messages=messages, request_metadata=metadata, **fields,
    ).model_dump(mode="json", exclude_none=True)
