from __future__ import annotations

from typing import Any, Literal


def normalize_proxy_mode(value: Any) -> Literal["forced", "auto", "direct"]:
    normalized = str(value or "").strip().lower()
    if normalized in {"1", "forced"}:
        return "forced"
    if normalized in {"0", "direct"}:
        return "direct"
    return "auto"


def proxy_mode_env_value(value: Any) -> str | None:
    mode = normalize_proxy_mode(value)
    if mode == "forced":
        return "1"
    if mode == "direct":
        return "0"
    return None
