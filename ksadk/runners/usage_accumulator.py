"""usage 累加工具:逐字段求和(主计数/canonical 明细 + details 子键)。

用于 runner 本轮内多次 LLM 调用的 usage 累积。input_tokens 各 provider 均含 cache
(Gemini prompt_token_count 含 cached_content_token_count;OpenAI prompt_tokens 含
cached_tokens;Anthropic 经 langchain_anthropic 转换后 input_tokens 含 cache_read+
cache_creation),直接相加不重复;input_token_details 键名不统一(cached/cache_read/
cache_creation),逐键求和作诊断明细。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

_SCALAR_FIELDS = (
    "input_tokens",
    "output_tokens",
    "total_tokens",
    "cached_tokens",
    "reasoning_tokens",
)
_DETAIL_FIELDS = ("input_token_details", "output_token_details")


def accumulate_usage(acc: dict[str, Any], delta: dict[str, Any]) -> dict[str, Any]:
    """把 delta 累加进 acc,返回新 dict(不改 acc)。"""
    if not delta:
        return dict(acc)
    result = dict(acc)
    for key in _SCALAR_FIELDS:
        if key not in result and key not in delta:
            continue
        result[key] = int(result.get(key) or 0) + int(delta.get(key) or 0)
    for detail_key in _DETAIL_FIELDS:
        delta_details = delta.get(detail_key)
        if not isinstance(delta_details, dict):
            continue
        merged = dict(result.get(detail_key) or {})
        for k, v in delta_details.items():
            if v is None:
                continue
            try:
                merged[k] = int(merged.get(k) or 0) + int(v)
            except (TypeError, ValueError):
                continue
        if merged:
            result[detail_key] = merged
    return result


@dataclass(frozen=True)
class ADKUsageSnapshot:
    invocation_id: str
    response_id: str
    timestamp: float | None
    partial: bool
    usage: dict[str, Any]


class ADKUsageAccumulator:
    """Fold ADK partial and final observations of the same native response."""

    def __init__(self) -> None:
        self.snapshots: dict[tuple[str, str], ADKUsageSnapshot] = {}
        self.last_usage: dict[str, Any] = {}

    def observe(self, event: Any, usage: dict[str, Any]) -> None:
        if not usage:
            return
        invocation_id = str(getattr(event, "invocation_id", None) or "")
        response_id = str(getattr(event, "id", None) or f"unidentified:{len(self.snapshots)}")
        key = invocation_id, response_id
        partial = bool(getattr(event, "partial", False))
        previous = self.snapshots.get(key)
        if previous is not None and not previous.partial and partial:
            return
        timestamp = getattr(event, "timestamp", None)
        self.snapshots[key] = ADKUsageSnapshot(
            invocation_id, response_id, timestamp, partial, usage,
        )
        self.last_usage = usage

    def total(self) -> dict[str, Any]:
        total: dict[str, Any] = {}
        for snapshot in self.snapshots.values():
            total = accumulate_usage(total, snapshot.usage)
        return total
