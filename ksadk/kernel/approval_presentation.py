"""Bounded, redacted approval previews; native continuation data stays private."""

from __future__ import annotations

import json
import re
from collections.abc import Mapping

from ksadk.events.canonical import ApprovalRequest
from ksadk.interaction.contracts import InteractionPresentation
from ksadk.interaction.langgraph_approval import approval_actions

_SECRET_FIELD = re.compile(
    r"secret|password|passphrase|token|credential|api[_-]?key|access[_-]?key|private[_-]?key|authorization|cookie",
    re.IGNORECASE,
)
_TRUNCATED = "…（预览已截断）"


class _Preview:
    def __init__(self):
        self.remaining = 12_000
        self.nodes = 128
        self.truncated = False

    def value(self, value, depth=0):
        self.nodes -= 1
        if depth > 6 or self.nodes < 0 or self.remaining <= 0:
            self.truncated = True
            return _TRUNCATED
        if isinstance(value, str):
            size = min(4096, self.remaining)
            text = value[:size]
            self.remaining -= len(text)
            if len(text) < len(value):
                self.truncated = True
                return text + _TRUNCATED
            return text
        if isinstance(value, Mapping):
            result = {}
            for key, item in value.items():
                if len(result) >= 32 or self.nodes <= 0:
                    self.truncated = True
                    break
                key = str(key)
                display_key = key[:128]
                if len(key) > 128:
                    self.truncated = True
                result[display_key] = (
                    "[REDACTED]" if _SECRET_FIELD.search(key) else self.value(item, depth + 1)
                )
            return result
        if isinstance(value, (list, tuple)):
            if len(value) > 32:
                self.truncated = True
            return [self.value(item, depth + 1) for item in value[:32]]
        return value


def _legacy_review_actions(detail: Mapping, preview: _Preview):
    """Read only an explicitly declared legacy preview, never a decision schema."""
    if "review_configs" in detail or "legacy_review" not in (detail.get("kind"), detail.get("type")):
        return None
    if "action_requests" in detail:
        actions = detail["action_requests"]
    else:
        actions = [{
            "name": detail.get("tool_name", detail.get("name")),
            "args": detail.get("arguments", detail.get("args", {})),
        }]
    if not isinstance(actions, list) or not actions or any(
        not isinstance(action, Mapping)
        or not isinstance(action.get("name"), str)
        or not action["name"].strip()
        for action in actions[:32]
    ):
        preview.truncated = True
        return None
    return actions


def approval_presentation(request: ApprovalRequest) -> InteractionPresentation:
    detail = request.detail if isinstance(request.detail, Mapping) else {}
    # Unwrap only the typed child request. Handles, policy references and other
    # surrounding execution metadata are never copied into the public preview.
    for _ in range(32):
        child = detail.get("child_approval")
        if not isinstance(child, Mapping):
            break
        detail = child
    title = {
        "command_execution": "run_command",
        "file_change": "apply_patch",
        "permissions": "request_permission",
        "dynamic_tool_call": "tool_call",
    }.get(request.kind, request.kind)
    arguments = {
        key: detail[key]
        for key in ("command", "cwd", "reason", "grantRoot", "proposedExecpolicyAmendment")
        if key in detail and detail[key] is not None
    }
    preview = _Preview()
    actions = approval_actions(detail) if request.kind == "tool" else None
    if actions is None and request.kind == "tool":
        actions = _legacy_review_actions(detail, preview)
    if actions:
        # A LangChain decision covers every declared action. Exclude the
        # provider descriptions, review schemas and checkpoint metadata.
        def public_action(action):
            args = action.get("args", {})
            if not isinstance(args, Mapping):
                preview.truncated = True
                args = {}
            return {"name": action["name"], "args": args}

        if len(actions) == 1:
            action = public_action(actions[0])
            title, arguments = action["name"], action["args"]
        else:
            title = f"确认 {len(actions)} 项工具操作"
            preview.truncated = len(actions) > 32
            arguments = {"actions": [public_action(action) for action in actions[:32]]}
    elif (
        not preview.truncated
        and isinstance(detail.get("name"), str)
        and isinstance(detail.get("args"), Mapping)
    ):
        title, arguments = detail["name"], detail["args"]
    payload = {"arguments": preview.value(arguments)}
    risk = detail.get("risk")
    if isinstance(risk, str) and risk in {"low", "medium", "high", "critical"}:
        payload["risk"] = risk
    if preview.truncated or len(title) > 128:
        payload["previewTruncated"] = True
    return InteractionPresentation(
        title=title[:128],
        description=json.dumps(payload, ensure_ascii=False, separators=(",", ":")),
    )


def responses_approval_fields(description: str | None) -> dict[str, str | bool]:
    """Keep the legacy arguments string and disclose preview limits to Responses clients."""
    try:
        preview = json.loads(description) if description else {}
    except (TypeError, ValueError):
        preview = {}
    if not isinstance(preview, dict):
        preview = {}
    fields: dict[str, str | bool] = {
        "arguments": json.dumps(preview.get("arguments") or {}, ensure_ascii=False)
    }
    if preview.get("risk") in ("low", "medium", "high", "critical"):
        fields["risk"] = preview["risk"]
    if preview.get("previewTruncated") is True:
        fields["previewTruncated"] = True
    return fields
