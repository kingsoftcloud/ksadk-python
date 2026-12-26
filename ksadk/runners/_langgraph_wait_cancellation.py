"""Retire an acknowledged native wait without resuming a business node."""

from __future__ import annotations

from langgraph.graph import END
from langgraph.graph.state import CompiledStateGraph

from ksadk.interaction.langgraph_observer import collect_native_waits

_CANCELLED_CHECKPOINT = "ksadk_cancelled_checkpoint"


async def _finished_resume(graph, snapshot, expected, targets) -> bool:
    """Prove an interrupted task advanced once and left no further work.

    The worker can stop between LangGraph consuming the answer and the
    interaction ledger recording it. Only acknowledge the explicit cancel:
    never resume the parent or write END over its successor.
    """
    parent = (snapshot.parent_config or {}).get("configurable", {})
    if (
        not targets
        or snapshot.next
        or snapshot.interrupts
        or collect_native_waits(snapshot)
        or (snapshot.metadata or {}).get("source") != "loop"
        or any(str(parent.get(k) or "") != v for k, v in expected.items())
    ):
        return False
    return await _recorded_resume(graph, expected, targets)


async def _recorded_resume(graph, expected, targets) -> bool:
    read = getattr(graph.checkpointer, "aget_tuple", None)
    if not callable(read):
        return False
    saved = await read({"configurable": expected})
    if saved is None or saved.checkpoint.get("id") != expected["checkpoint_id"]:
        return False

    recorded = {(target.get("task_id"), target.get("call_id")) for target in targets.values()}
    if len(recorded) != len(targets) or not all(task and call for task, call in recorded):
        return False
    interrupted = set()
    resumed = set()
    for task, channel, value in saved.pending_writes or ():
        if channel == "__interrupt__" and isinstance(value, (list, tuple)):
            interrupted.update((task, getattr(item, "id", None)) for item in value)
        elif channel == "__resume__" and isinstance(value, list) and value:
            resumed.add(task)
    return interrupted == recorded and resumed == {task for task, _ in recorded}


async def _cancelled_continuation(graph, snapshot, expected, targets) -> bool:
    """An explicit stop can retire one interrupted continuation, never a later turn.

    A worker can exit after the submitted node and tool have both committed.
    Only the recovered (not streaming) owner may abandon one pending task.
    Require a continuous chain of loop steps back to this exact answer.
    Never replay the tool.
    """
    read = getattr(graph.checkpointer, "aget_tuple", None)
    if (not callable(read) or len(targets) != 1 or len(snapshot.tasks) != 1
            or len(snapshot.next) != 1 or snapshot.interrupts or collect_native_waits(snapshot)):
        return False
    task = snapshot.tasks[0]
    address = snapshot.config["configurable"]
    seen = set()
    # Bound work even for a corrupted history or an unusually deep graph.
    for _ in range(32):
        cid = address.get("checkpoint_id")
        if (not cid or cid in seen or any(str(address.get(k) or "") != expected[k]
                                         for k in ("thread_id", "checkpoint_ns"))):
            return False
        if cid == expected["checkpoint_id"]:
            return await _recorded_resume(graph, expected, targets)
        saved = await read({"configurable": {**expected, "checkpoint_id": cid}})
        if (saved is None or saved.checkpoint.get("id") != cid
                or saved.metadata.get("source") != "loop"):
            return False
        writes = saved.pending_writes or ()
        if not seen:
            # Process exit can precede persistence of the task cancellation.
            if writes and (len(writes) != 1 or writes[0][:2] != (task.id, "__error__")
                    or str(writes[0][2]) != "CancelledError()"):
                return False
        elif not writes or any(channel.startswith("__") for _, channel, _ in writes):
            return False
        seen.add(cid)
        address = (saved.parent_config or {}).get("configurable", {})
    return False


async def retire_cancelled_wait(runner, handle, *, recovery_hold: bool = False) -> None:
    """Called only after the owner has persisted its canonical cancellation fact.

    LangGraph's public END update clears scheduled tasks, preserving completed
    parallel writes and all historical checkpoints. It does not answer an
    interrupt or execute a tool. Fresh-input recovery can subsequently close
    unmatched tool history without mistaking this for a still-live interrupt.
    """
    graph = runner._agent
    if not isinstance(graph, CompiledStateGraph):
        raise ValueError("Native wait cancellation requires CompiledStateGraph")
    ref = handle.native_ref
    expected = {key: str(ref.get(key) or "") for key in (
        "thread_id", "checkpoint_ns", "checkpoint_id",
    )}
    if not expected["thread_id"] or not expected["checkpoint_id"]:
        raise ValueError("Native wait cancellation requires its original checkpoint")
    config = {"configurable": {key: expected[key] for key in ("thread_id", "checkpoint_ns")}}
    snapshot, error = await runner._read_graph_state(config, include_subgraphs=True)
    if error is not None or snapshot is None:
        raise RuntimeError("Cannot read the native wait being cancelled") from error
    address = (snapshot.config or {}).get("configurable", {})
    if any(str(address.get(key) or "") != expected[key] for key in ("thread_id", "checkpoint_ns")):
        raise ValueError("Native wait cancellation identity mismatch")
    if (snapshot.metadata or {}).get(_CANCELLED_CHECKPOINT) == expected["checkpoint_id"]:
        if not snapshot.next and not collect_native_waits(snapshot):
            return  # Replay of the same acknowledged cancellation, not a new wait.
    targets = ref.get("native_waits") or {}
    if str(address.get("checkpoint_id") or "") != expected["checkpoint_id"]:
        if address.get("checkpoint_id") and await _finished_resume(
            graph, snapshot, expected, targets
        ):
            return
        if not recovery_hold or not await _cancelled_continuation(graph, snapshot, expected, targets):
            raise ValueError("Native wait checkpoint changed before cancellation")
        # Recheck the head after reading ancestors. The Kernel holds the session fence.
        latest = await graph.aget_state(config)
        if latest.config["configurable"].get("checkpoint_id") != address["checkpoint_id"]:
            raise ValueError("Native wait checkpoint changed before cancellation")
    else:
        actual = {(wait.task_id, wait.interrupt.native_id) for wait in collect_native_waits(snapshot)}
        recorded = {(str(target.get("task_id") or ""), str(target.get("call_id") or ""))
                    for target in targets.values()}
        if not actual or actual != recorded:
            raise ValueError("Native wait cancellation does not match all suspended tasks")
    config["metadata"] = {_CANCELLED_CHECKPOINT: expected["checkpoint_id"]}
    await graph.aupdate_state(config, None, as_node=END)
