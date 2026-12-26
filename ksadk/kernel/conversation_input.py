"""Reuse conversation preparation without admitting client-owned execution state."""

from collections.abc import Mapping

from ksadk.conversations.normalize import chat_messages, is_user_content_blocks
from ksadk.conversations.runtime_payloads import extract_responses_resume_input
from ksadk.kernel.errors import InvalidCommandError
from ksadk.runtime.adapter import ConversationPreprocessingRequest
from ksadk.runtime_context import TRUSTED_IDENTITY_METADATA_KEY


def is_langgraph_chat(command, runtime_type):
    """Only infer preparation for a chat enqueue, never for native/control payloads."""
    if runtime_type != "langgraph" or command.command_type != "enqueue":
        return False
    payload = command.payload
    if payload.get("teams_context_ref") is not None or payload.get("execution_grant_id"):
        return False
    kind = command.source.kind
    if kind in ("responses", "agui"):
        return True
    # Local RunAgent sets conversation options. Hosted chat_completions uses
    # the legacy studio source with a Server-owned invocation identity.
    if kind == "system":
        options = payload.get("runtime_options")
        return isinstance(options, Mapping) and isinstance(options.get("conversation"), Mapping)
    return kind == "studio" and isinstance(payload.get("invocation_identity"), Mapping)


def is_hosted_responses_chat(command, runtime_type, options):
    """Recognize the Server's signed chat envelope, never user-supplied metadata."""
    if not is_langgraph_chat(command, runtime_type) or "ag-ui" in options:
        return False
    identity = command.payload.get("invocation_identity")
    if not isinstance(identity, Mapping) or not identity:
        return False
    # The Server also uses the agui source for RunAgent attachment preparation.
    if command.source.kind == "responses":
        return True
    if command.source.kind != "agui" or not isinstance(options.get("conversation"), Mapping):
        return False
    content = command.payload.get("content")
    # Hosted RunAgent wraps the prepared blocks in a single user message.
    # Never search older turns or infer a target from a non-user message.
    if (isinstance(content, list) and len(content) == 1
            and isinstance(content[0], Mapping) and content[0].get("role") == "user"):
        content = content[0].get("content")
    return _has_attachment(content)


def is_responses_attachment_turn(command):
    return command.source.kind == "responses" and _has_attachment(command.payload.get("content"))


def _has_attachment(content):
    return is_user_content_blocks(content) and any(
        row.get("type") in ("input_image", "image_url", "input_file") for row in content
    )


def validate_chat_enqueue(command, runtime_type):
    """Reject misplaced replies before creating a Run or writing chat history."""
    if not is_langgraph_chat(command, runtime_type):
        return
    content = command.payload.get("content")
    if extract_responses_resume_input(content) is not None:
        raise InvalidCommandError("A resume must target an existing interaction or checkpoint")
    if not any(
        row.get("role", "user") == "user" and "content" in row
        for row in chat_messages(content)
    ):
        raise InvalidCommandError("Chat enqueue requires a user message")


def conversation_input(command, *, invocation_identity, invocation_id, runtime_type=None):
    if getattr(command, "command_type", "enqueue") != "enqueue":
        return None
    options = command.payload.get("runtime_options")
    raw = options.get("conversation") if isinstance(options, Mapping) else None
    content = command.payload.get("content")
    chat = is_langgraph_chat(command, runtime_type)
    multipart = command.source.kind in ("responses", "agui") and is_user_content_blocks(content)
    if not isinstance(raw, Mapping):
        if not chat and not (
            is_responses_attachment_turn(command)
            or (command.source.kind == "agui" and multipart)
        ):
            return None
        transport = {"agui": "ag-ui", "studio": "chat_completions"}.get(
            command.source.kind, "responses"
        )
        raw = {"request_metadata": {"transport": transport}}
    if chat or multipart:
        messages = chat_messages(content)
    elif isinstance(content, list) and all(isinstance(row, dict) for row in content):
        messages = list(content)
    else:
        messages = [{"role": "user", "content": content}]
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
