# -*- coding: utf-8 -*-
"""深模块 AgentKernel control facade（Kernel Task 6 Step 3）。

小接口 ``submit`` / ``status`` / ``subscribe``：

- ``submit``：先 permit 验证（fail closed）、capability 判定、queue limit，
  再进入单个 Store transaction（accept_command 内部完成 Inbox 行 +
  ``control.command_accepted`` 事件的 persist-before-ack）。
- ``status``：只读 Store（active Run / Inbox depth / lease）+ capability
  matrix，不创建 Run。
- ``subscribe``：直接委托 SessionEventStore cursor（replay 后 live）。
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Awaitable, Callable
from datetime import datetime
from typing import Any

from ksadk.events.session_event import SessionEventStore
from ksadk.kernel.authorization import (
    AgentControlPermitVerifier,
    PermitExpiredError,
)
from ksadk.kernel.contracts import (
    AgentControlCommand,
    AgentControlPermit,
    AgentControlReceipt,
    AgentStatusQuery,
    AgentStatusSnapshot,
    RuntimeCapability,
    RuntimeCapabilityMatrix,
    SessionEventEnvelope,
    SessionEventSubscription,
    SubmitInteractionPayload,
)
from ksadk.kernel.errors import InvalidPermitError
from ksadk.kernel.execution_grants import (
    ExecutionGrantBarrier,
    ExecutionGrantRecord,
    ExecutionGrantSpec,
    GrantState,
)
from ksadk.kernel.mapping import (
    CapabilityProvider,
    capability_of,
)
from ksadk.kernel.store import AgentKernelStore, command_digest, now_utc


def _unavailable(reason: str = "not_implemented") -> RuntimeCapability:
    return RuntimeCapability(supported=False, mode="unavailable", reason=reason)


def default_capability_matrix() -> RuntimeCapabilityMatrix:
    """未提供 adapter capability 时的诚实默认值（全部 unavailable）。"""

    return RuntimeCapabilityMatrix(
        cancel=_unavailable(),
        pause=_unavailable(),
        resume=_unavailable(),
        submit_interaction=_unavailable(),
        attach=_unavailable(),
        steer=_unavailable("runtime_no_native_steer"),
        inject=_unavailable("runtime_no_native_inject"),
        checkpoint=_unavailable(),
        durable_restore=_unavailable(),
        interaction_mode="unavailable",
    )


class AgentKernel:
    def __init__(
        self,
        store: AgentKernelStore,
        session_events: SessionEventStore,
        permit_verifier: AgentControlPermitVerifier,
        *,
        queue_limit: int = 100,
        capabilities: CapabilityProvider | None = None,
        clock: Callable[[], datetime] = now_utc,
        session_admission_error: Callable[[str], str | None] | None = None,
    ) -> None:
        self._store = store
        self._events = session_events
        self._permit_verifier = permit_verifier
        self._queue_limit = int(queue_limit)
        self._capabilities = capabilities or default_capability_matrix
        self._clock = clock
        self._session_admission_error = session_admission_error

    def capabilities(self) -> RuntimeCapabilityMatrix:
        """Return the runtime's current typed capability snapshot.

        Readiness propagation uses this same source as admission, so an
        Operator/Server never treats a deploy-time digest as a substitute for
        the actual operation support matrix.
        """

        return self._capabilities()

    async def ensure_execution_grant(
        self,
        spec: ExecutionGrantSpec,
        *,
        expires_at: str | None = None,
        remaining_ttl_seconds: float | None = None,
    ) -> ExecutionGrantRecord:
        """Trusted host port; the host MUST authorize the owner and exact scope.

        A grant does not replace AgentControlPermit. Existing sessions may have
        several independent grants, e.g. distinct scheduled occurrences.
        """
        if expires_at is None and remaining_ttl_seconds is None:
            return await self._store.ensure_execution_grant(spec)
        return await self._store.ensure_execution_grant(
            spec,
            expires_at=expires_at,
            remaining_ttl_seconds=remaining_ttl_seconds,
        )

    async def get_execution_grant(self, spec: ExecutionGrantSpec) -> ExecutionGrantBarrier | None:
        """Read current durable state for an already-authorized host scope."""
        return await self._store.get_execution_grant(spec)

    async def require_execution_grant(self, spec: ExecutionGrantSpec) -> ExecutionGrantRecord:
        """Trusted tool port: check exact scope/epoch and current active deadline.

        The caller still authorizes the host, tool policy and effect. This check
        cannot undo a previously started external effect or replace its ledger.
        """
        return await self._store.require_execution_grant(spec)

    async def renew_execution_grant(
        self,
        spec: ExecutionGrantSpec,
        *,
        expected_revision: int,
        expires_at: str,
        renewal_id: str,
        remaining_ttl_seconds: float | None = None,
    ) -> ExecutionGrantBarrier:
        """Trusted host renewal with an absolute deadline and durable CAS receipt."""
        return await self._store.renew_execution_grant(
            spec,
            expected_revision=expected_revision,
            expires_at=expires_at,
            renewal_id=renewal_id,
            remaining_ttl_seconds=remaining_ttl_seconds,
        )

    async def lookup_execution_grant_operation(
        self,
        spec: ExecutionGrantSpec,
        *,
        idempotency_key: str,
    ) -> ExecutionGrantBarrier | None:
        """Return the original receipt, not a guess based on current grant state."""
        return await self._store.lookup_execution_grant_operation(
            spec,
            idempotency_key=idempotency_key,
        )

    async def set_execution_grant_state(
        self,
        spec: ExecutionGrantSpec,
        state: GrantState,
        *,
        expected_revision: int,
        idempotency_key: str,
    ) -> ExecutionGrantBarrier:
        """Serialize suspension/revocation with start qualification.

        The returned receipt is durable and idempotent. A revoked grant is
        irreversible; qualified commands still require normal Run control.
        """
        return await self._store.set_execution_grant_state(
            spec,
            state,
            expected_revision=expected_revision,
            idempotency_key=idempotency_key,
        )

    async def set_execution_admission(
        self,
        spec: ExecutionGrantSpec,
        allowed: bool,
        *,
        expected_revision: int,
        idempotency_key: str,
    ) -> ExecutionGrantBarrier:
        """Pause new claims without changing active grants or tool eligibility.

        expected_revision is the independent admission_revision. The durable
        receipt uses the same lookup port as other grant operations.
        """
        return await self._store.set_execution_admission(
            spec,
            allowed,
            expected_revision=expected_revision,
            idempotency_key=idempotency_key,
        )

    # ---------------------------------------------------------------- submit

    async def submit(
        self, command: AgentControlCommand, *, permit: AgentControlPermit
    ) -> AgentControlReceipt:
        try:
            await self._permit_verifier.verify(permit, command, command.command_type, self._clock())
        except PermitExpiredError:
            return await self._expired_permit_receipt(command)
        except InvalidPermitError as error:
            return await self._store.reject_command(
                command,
                status="rejected",
                code="invalid_permit",
                message=error.message,
            )

        if self._session_admission_error is not None:
            error = self._session_admission_error(command.session_id)
            if error:
                # Preserve a lost-ack retry's original admission identity.
                existing = await self._store.load_by_idempotency(command.session_id, command.idempotency_key)
                if existing is None:
                    return await self._store.reject_command(
                        command, status="rejected", code=error,
                        message="Session is quarantined; recovery is required before new commands",
                    )
        matrix = self._capabilities()
        field, capability = capability_of(command.command_type, matrix)
        if command.command_type == "interrupt" and command.payload.get("scope_id") is not None:
            field = "scoped_cancel"
            capability = matrix.scoped_cancel or _unavailable("runtime_scoped_cancel_unsupported")
        managed_only = (
            field == "submit_interaction"
            and capability.reason == "managed_a2a_live_interaction_only"
        )
        checkpoint_interaction = (
            field == "submit_interaction"
            and matrix.interaction_mode == "durable_resume"
            and matrix.resume.supported
            and await self._is_checkpoint_interaction(command)
        )
        if field is not None and not checkpoint_interaction and (
            not capability.supported
            or (managed_only and not await self._is_managed_interaction(command))
        ):
            # steer/inject 等绝不降级为 enqueue：直接 unsupported。
            return await self._store.reject_command(
                command,
                status="unsupported",
                code=capability.reason or "not_implemented",
                message=f"runtime capability {field} is unavailable",
            )

        return await self._store.accept_command(command, queue_limit=self._queue_limit)

    async def _is_checkpoint_interaction(self, command: AgentControlCommand) -> bool:
        """Admit native resume only for the same scoped LangGraph ledger record.

        Managed A2A's live submit restriction must not mask a runner's native
        interrupt delivery through its checkpoint interaction provider.
        """
        payload = SubmitInteractionPayload.model_validate(dict(command.payload))
        record = await self._store.get(
            payload.interaction_id,
            tenant_id=command.tenant_id,
            agent_instance_id=command.agent_instance_id,
            session_id=command.session_id,
            run_id=payload.run_id,
        )
        return bool(
            record is not None
            and record.provider_id == "langgraph"
            and record.kind in {"approval", "structured_input"}
            and isinstance(record.native_target, dict)
            and record.native_target.get("checkpoint_id")
            and record.native_target.get("thread_id")
        )

    async def _is_managed_interaction(self, command: AgentControlCommand) -> bool:
        """Scope the managed live capability to a trusted Kernel ledger record."""
        payload = SubmitInteractionPayload.model_validate(dict(command.payload))
        record = await self._store.get(
            payload.interaction_id,
            tenant_id=command.tenant_id,
            agent_instance_id=command.agent_instance_id,
            session_id=command.session_id,
            run_id=payload.run_id,
        )
        return bool(
            record is not None
            and record.provider_id == "managed-a2a"
            and (record.kind, record.native_target.get("schema")) in {
                ("approval", "a2a.approval/v1"), ("structured_input", "a2a.input/v1"),
                ("approval", "a2a.remote-approval/v1"),
            }
        )

    async def _expired_permit_receipt(self, command: AgentControlCommand) -> AgentControlReceipt:
        """permit 过期：只有 Store 已有完全相同请求（同 digest/幂等域）才 duplicate。"""

        existing = await self._store.load_by_idempotency(
            command.session_id, command.idempotency_key
        )
        if existing is not None and existing.request_digest == command_digest(command):
            return AgentControlReceipt(
                command_id=command.command_id,
                status="duplicate",
                message_id=existing.message_id,
                accepted_seq=existing.accepted_seq,
            )
        return await self._store.reject_command(
            command,
            status="rejected",
            code="invalid_permit",
            message="permit_expired",
        )

    # ---------------------------------------------------------------- status

    async def public_run_id(self, query, public_ref: str, *, permit) -> str | None:
        """Resolve an authorized logical Run or its admitted wire attempt ID."""
        await self._permit_verifier.verify(permit, query, "get_status", self._clock())
        if not query.session_id:
            return None
        run = await self._store.load_run(public_ref)
        if (run is not None and run.session_id == query.session_id
                and run.agent_instance_id == query.agent_instance_id
                and run.metadata.get("tenant_id") == query.tenant_id):
            return run.run_id
        message = await self._store.load_by_idempotency(query.session_id, public_ref)
        command = message.command if message is not None else None
        if (command is None or command.command_type != "enqueue"
                or command.tenant_id != query.tenant_id
                or command.agent_instance_id != query.agent_instance_id):
            return None
        prior = await self._store.find_command_run(
            query.agent_instance_id, query.session_id, str(command.command_id),
        )
        if prior is not None:
            return prior.run_id
        from ksadk.kernel.execution_grants import execution_grant_run_id

        return execution_grant_run_id(command)

    async def pending_interactions(
        self, query: AgentStatusQuery, *, permit: AgentControlPermit
    ) -> list[dict[str, Any]]:
        """Authorized public waits; native/checkpoint bindings never leave Store."""
        await self._permit_verifier.verify(permit, query, "get_status", self._clock())
        if not query.session_id:
            raise ValueError("A Session is required to read interactions")
        return [
            {**record.public_request(), "status": record.status}
            for record in await self._store.list_pending_interactions(
                query.tenant_id, query.session_id
            )
            if record.agent_instance_id == query.agent_instance_id
        ]

    async def public_interaction(self, query, interaction_id, *, permit):
        """Point-read an authorized public occurrence, including its terminal fact."""
        await self._permit_verifier.verify(permit, query, "get_status", self._clock())
        if not query.session_id:
            return None
        return await self._store.read_public_interaction(
            interaction_id, tenant_id=query.tenant_id,
            agent_instance_id=query.agent_instance_id, session_id=query.session_id,
        )

    async def status(
        self, query: AgentStatusQuery, *, permit: AgentControlPermit
    ) -> AgentStatusSnapshot:
        try:
            await self._permit_verifier.verify(permit, query, "get_status", self._clock())
        except (InvalidPermitError, PermitExpiredError):
            return AgentStatusSnapshot(
                agent_instance_id=query.agent_instance_id,
                instance_state="unavailable",
                session_id=query.session_id,
                inbox_depth=0,
                capability=self._capabilities(),
            )
        active = await self._store.find_active_run(query.agent_instance_id, query.session_id)
        lease = await self._store.current_lease(query.agent_instance_id, query.session_id)
        inbox_depth = await self._store.inbox_depth(query.agent_instance_id, query.session_id)
        claimed = getattr(self._store, "has_claimed_work", None)
        has_claimed_work = (
            active is None and bool(query.session_id) and callable(claimed)
            and await claimed(query.agent_instance_id, query.session_id)
        )
        # Observe the watermark last. If a claim became an active or terminal
        # Run during these reads, its newer fact still keeps consumers following.
        watermark = None
        read_watermark = getattr(self._events, "get_max_seq_id", None)
        if query.session_id and callable(read_watermark):
            watermark = await read_watermark(query.session_id)
        return AgentStatusSnapshot(
            agent_instance_id=query.agent_instance_id,
            instance_state="ready" if lease is not None else "degraded",
            session_id=query.session_id or (active.session_id if active else None),
            session_event_seq=watermark,
            active_run_id=active.run_id if active else None,
            active_run_state=active.state.value if active else ("pending" if has_claimed_work else None),
            inbox_depth=inbox_depth,
            activation_id=lease.activation_id if lease else None,
            lease_expires_at=lease.lease_expires_at if lease else None,
            capability=self._capabilities(),
        )

    # ------------------------------------------------------------- subscribe

    async def subscribe(
        self,
        subscription: SessionEventSubscription,
        *,
        permit: AgentControlPermit,
        should_stop: Callable[[], Awaitable[bool]] | None = None,
        timeout: float | None = None,
    ) -> AsyncIterator[SessionEventEnvelope]:
        await self._permit_verifier.verify(permit, subscription, "subscribe_events", self._clock())
        subscribe = self._events.subscribe
        kwargs: dict[str, Any] = {}
        try:
            signature = signature_of(subscribe)
        except (TypeError, ValueError):
            signature = None
        parameters = getattr(signature, "parameters", {}) or {}
        if should_stop is not None and "should_stop" in parameters:
            kwargs["should_stop"] = should_stop
        if timeout is not None and "timeout" in parameters:
            kwargs["timeout"] = timeout
        async for envelope in subscribe(subscription.session_id, subscription.after_seq, **kwargs):
            yield envelope


def signature_of(func: Any) -> Any:
    import inspect

    return inspect.signature(func)


__all__ = ["AgentKernel", "default_capability_matrix"]
