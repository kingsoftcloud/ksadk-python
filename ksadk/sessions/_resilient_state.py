"""State reads and writes across durable and fallback sessions."""

from __future__ import annotations

import asyncio
from typing import Any, Optional, cast

from ksadk.sessions.base import SessionState
from ksadk.sessions.db_budget import DatabaseOperationDeadline, session_db_budget


class _ResilientStateMixin:
    async def get_state(
        self,
        agent_id: str,
        user_id: Optional[str],
        session_id: Optional[str],
        scope: str = "session",
    ) -> Optional[SessionState]:
        if session_id:
            lock = self._hydrate_locks.setdefault(session_id, asyncio.Lock())
            async with lock:
                return await self._get_state_locked(agent_id, user_id, session_id, scope)
        return await self._get_state_locked(agent_id, user_id, session_id, scope)

    async def _get_state_locked(
        self, agent_id: str, user_id: Optional[str], session_id: Optional[str],
        scope: str,
    ) -> Optional[SessionState]:
        state_key = (scope, agent_id, user_id or "", session_id or "")
        unsafe_live = session_id in self._unsafe_live_session_ids
        if not unsafe_live and (
            state_key in self._dirty_state_keys or session_id in self._dirty_session_ids
        ):
            return await self.fallback.get_state(agent_id, user_id, session_id, scope)
        safe_live = not unsafe_live and (
            state_key in self._hydrated_state_keys or (
                scope == "session" and bool(session_id)
                and self._has_complete_live_session(session_id)
            )
        )
        if not self._primary_enabled:
            if safe_live:
                return await self.fallback.get_state(agent_id, user_id, session_id, scope)
            self._clean_read_unavailable()
        ok, durable = await self._call_primary(
            "get_state",
            agent_id,
            user_id,
            session_id,
            scope,
        )
        if ok and durable is not None:
            await self.fallback.mirror_state_snapshot(cast(SessionState, durable))
            self._hydrated_state_keys.add(state_key)
            return cast(SessionState, durable)
        if not ok:
            if safe_live:
                return await self.fallback.get_state(agent_id, user_id, session_id, scope)
            self._clean_read_unavailable()
        return None

    async def update_state(
        self,
        *,
        agent_id: str,
        user_id: Optional[str],
        session_id: Optional[str],
        scope: str,
        state_delta: dict[str, Any],
    ) -> SessionState:
        budget = getattr(self.primary, "db_budget", session_db_budget())
        deadline = DatabaseOperationDeadline(budget)
        if session_id:
            lock = self._hydrate_locks.setdefault(session_id, asyncio.Lock())
            await asyncio.wait_for(
                lock.acquire(), timeout=min(budget.lock_seconds, deadline.remaining_seconds()),
            )
            try:
                updated = await deadline.run(self._update_state_locked(
                    agent_id=agent_id, user_id=user_id, session_id=session_id,
                    scope=scope, state_delta=state_delta,
                ))
                self._live_generation[session_id] = self._live_generation.get(session_id, 0) + 1
                return updated
            finally:
                lock.release()
        return await deadline.run(self._update_state_locked(
            agent_id=agent_id, user_id=user_id, session_id=session_id,
            scope=scope, state_delta=state_delta,
        ))

    async def _update_state_locked(
        self, *, agent_id: str, user_id: Optional[str], session_id: Optional[str],
        scope: str, state_delta: dict[str, Any],
    ) -> SessionState:
        kwargs = dict(agent_id=agent_id, user_id=user_id, session_id=session_id,
                      scope=scope, state_delta=state_delta)
        state_key = (scope, agent_id, user_id or "", session_id or "")
        if session_id not in self._dirty_session_ids and state_key not in self._dirty_state_keys:
            ok, durable = await self._call_primary("update_state", **kwargs)
            if ok:
                await self.fallback.mirror_state_snapshot(cast(SessionState, durable))
                self._hydrated_state_keys.add(state_key)
                return cast(SessionState, durable)
            if state_key not in self._hydrated_state_keys and not (
                scope == "session" and bool(session_id)
                and self._has_complete_live_session(session_id)
            ):
                self._clean_read_unavailable()
            self._mark_dirty(session_id)
            self._dirty_state_keys.add(state_key)
        if session_id in self._unsafe_live_session_ids:
            self._clean_read_unavailable()
        return await self.fallback.update_state(**kwargs)
