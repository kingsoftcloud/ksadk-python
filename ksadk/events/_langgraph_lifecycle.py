"""LangGraph lifecycle identities shared by the adapter and dependency-free replay."""

from __future__ import annotations

import json
from typing import TYPE_CHECKING

from ksadk.events.canonical import ItemStarted
from ksadk.events.content import DataContent
from ksadk.events.identity import stable_item_id, stable_part_id

if TYPE_CHECKING:
    from ksadk.events.reducer import ItemProjection


def namespace_identity(namespace: tuple[str, ...]) -> str:
    return json.dumps(
        {
            "length": len(namespace),
            "components": [{"type": "string", "value": component} for component in namespace],
        },
        ensure_ascii=False,
        separators=(",", ":"),
        sort_keys=True,
    )


def lifecycle_item_id(
    scope_id: str, namespace: tuple[str, ...], epoch: str | None = None, occurrence: int = 0
) -> str:
    # A resumed subgraph keeps its native namespace. The runner already assigns
    # a deterministic publication epoch per checkpoint/interaction attempt.
    # Preserve the original ID for the first unscoped occurrence.
    suffix: tuple[str, ...] = ("epoch", epoch) if epoch else ()
    if occurrence:
        suffix += ("occurrence", str(occurrence))
    return stable_item_id(
        "langgraph", scope_id, "lifecycle", namespace_identity(namespace), *suffix
    )


def is_legacy_lifecycle_resume(previous: ItemProjection, event: ItemStarted) -> bool:
    """Old streams reused one status ID after an interrupted subgraph resumed."""
    source = event.source
    target = source.metadata.get("target_namespace")
    if not (
        previous.status == "completed"
        and previous.item_kind == event.item_kind == "status"
        and previous.phase == event.phase == "commentary"
        and source.framework == "langgraph"
        and source.metadata.get("channel") == "lifecycle"
        and source.metadata.get("stream_version") == "v3"
        and isinstance(target, list)
        and target
        and all(isinstance(part, str) and part for part in target)
        and source.native_item_id == target[-1]
        and event.item_id == lifecycle_item_id(event.scope_id, tuple(target))
        and event.initial is not None
        and len(previous.parts) == len(event.initial.parts) == 1
    ):
        return False
    part_id = stable_part_id("langgraph", event.item_id, "lifecycle-status")
    for part, expected in ((previous.parts[0], "interrupted"), (event.initial.parts[0], "started")):
        if not (
            isinstance(part, DataContent)
            and part.part_id == part_id
            and isinstance(part.data, dict)
            and part.data.get("namespace") == target
            and part.data.get("event") == expected
        ):
            return False
    return True
