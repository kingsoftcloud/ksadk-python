"""PostgreSQL reads for active runs, including bounded status and recovery probes."""

from __future__ import annotations

from typing import Any

from ksadk.kernel.state import RunState
from ksadk.kernel.store import ActiveRunStatus, RunRecord


class PostgresActiveRunMixin:
    """Use the owning store's budgeted connection and canonical row decoder."""

    async def _active_row(
        self, agent_instance_id: str, session_id: str | None, columns: str,
    ) -> Any:
        # Only static projections supplied by the methods below. Keep scope,
        # active states, and legacy namespace handling identical for every read.
        async with self._connection() as connection:
            return await connection.fetchrow(
                f"SELECT {columns} FROM kernel_runs WHERE agent_instance_id=$1 AND tenant_id=$2"
                " AND (session_namespace=$3 OR session_namespace IS NULL)"
                + (" AND session_id=$4" if session_id else "")
                + " AND state IN ('running','paused','waiting') ORDER BY created_at LIMIT 1",
                agent_instance_id, self.tenant_id, self._events._namespace,
                *([session_id] if session_id else []),
            )

    async def find_active_run(
        self, agent_instance_id: str, session_id: str | None = None
    ) -> RunRecord | None:
        row = await self._active_row(agent_instance_id, session_id, "*")
        return self._run_record(row) if row is not None else None

    async def find_active_run_status(
        self, agent_instance_id: str, session_id: str | None = None
    ) -> ActiveRunStatus | None:
        row = await self._active_row(agent_instance_id, session_id, "run_id, session_id, state")
        if row is None:
            return None
        return ActiveRunStatus(row["run_id"], row["session_id"], RunState(row["state"]))

    async def active_retry_state(
        self, agent_instance_id: str, session_id: str,
    ) -> tuple[str | None, bool]:
        """Take one snapshot for the retry decision, never for a transition."""
        from ksadk.kernel.recovery import is_checkpointed_native_wait

        row = await self._active_row(
            agent_instance_id, session_id,
            "run_id, agent_instance_id, session_id, state, activation_fence,"
            " created_at, updated_at, CASE WHEN state='waiting'"
            " THEN jsonb_build_object('handle', metadata->'handle')"
            " ELSE '{}'::jsonb END AS metadata",
        )
        if row is None:
            return None, False
        return row["run_id"], is_checkpointed_native_wait(self._run_record(row))

    async def find_active_authorization_run(
        self, agent_instance_id: str, session_id: str,
    ) -> RunRecord | None:
        # An idle MCP poll need not transfer an unrelated run's attachments.
        row = await self._active_row(
            agent_instance_id, session_id,
            "run_id, agent_instance_id, session_id, state, activation_fence,"
            " created_at, updated_at,"
            " CASE WHEN metadata ? 'mcp_authorization' THEN metadata END AS metadata",
        )
        return self._run_record(row) if row and row["metadata"] is not None else None

    async def refresh_stream_run(self, run: RunRecord, *, expected_fence: int) -> RunRecord | None:
        # start_request is immutable once the stream starts. Reuse it only
        # for this exact owner; all mutable fields come from the current row.
        if run.activation_fence != expected_fence or "start_request" not in run.metadata:
            return await self.find_active_run(run.agent_instance_id, run.session_id)
        row = await self._active_row(
            run.agent_instance_id, run.session_id,
            "run_id, agent_instance_id, session_id, state, activation_fence,"
            " created_at, updated_at,"
            " metadata ? 'start_request' AS has_start, metadata - 'start_request' AS metadata",
        )
        if not row or row["run_id"] != run.run_id:
            return None
        if row["activation_fence"] != expected_fence:
            return await self.find_active_run(run.agent_instance_id, run.session_id)
        latest = self._run_record(row)
        if row["has_start"]:
            latest.metadata["start_request"] = run.metadata["start_request"]
        return latest
