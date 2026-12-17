"""
LangGraphRunner - LangGraph 框架运行时

直接透传 LangGraph 原生能力，最小化封装
"""

import asyncio
import base64
import os
import re
import sqlite3
import uuid
from typing import Any, Dict, Mapping

from langgraph.types import Command

from ksadk.conversations.attachments import classify_attachment_kind, read_attachment_uri_bytes
from ksadk.runners._langgraph_checkpoint_binding import (
    LocalCheckpointBindingMixin,
    bind_native_checkpointer,
)
from ksadk.runners._langgraph_factory import LangGraphFactoryMixin
from ksadk.runners._langgraph_model_budget import model_budget_scope
from ksadk.runners._langgraph_fresh_turn import fresh_memory_input, fresh_user_checkpoint
from ksadk.runners._langgraph_output import extract_output
from ksadk.runners._langgraph_runner_streams import _LangGraphStreamMixin
from ksadk.runners._langgraph_state_reader import (
    RootInterrupt,
    interrupt_info_from_state,
    known_subgraph_namespaces,
    read_graph_state,
)
from ksadk.runners._session_identity import LangGraphSessionIdentityMixin
from ksadk.runners.base_runner import BaseRunner
from ksadk.runners.utils import load_agent_module
from ksadk.runtime.skill_eval_result import skill_eval_response_fields
from ksadk.runtime.timing import extract_timing
from ksadk.sessions import resolve_persistence_topology
from ksadk.sessions.continuity import LangGraphSessionAdapter
from ksadk.sessions.db_budget import session_db_budget


class LangGraphRunner(
    LangGraphFactoryMixin, LangGraphSessionIdentityMixin, LocalCheckpointBindingMixin, _LangGraphStreamMixin, BaseRunner
):
    """LangGraph 框架运行时

    透传原生 LangGraph 功能，支持任意 State 格式
    """

    # ToolGateway approvals can occur after a terminal-looking tool call, so
    # the semantic stream must remain resumable for a follow-up decision.
    supports_gateway_approval_semantic_resume = True

    @property
    def prefers_canonical_stream(self):
        from langgraph.graph.state import CompiledStateGraph

        return isinstance(self._agent, CompiledStateGraph)

    def __init__(self, detection_result: Any, project_dir: str):
        super().__init__(detection_result, project_dir)
        self._module: Any = None
        self._managed_checkpoint_lock = asyncio.Lock()
        self._managed_checkpoint_prepared = False
        self._managed_checkpoint_state = "uninitialized"
        self._managed_checkpoint_error: tuple[str, str] | None = None
        self._managed_checkpoint_pool: Any = None
        self._identity_thread_bindings: dict[str, str] = {}
        self._identity_thread_lock = asyncio.Lock()
        self._tunnel_tools = None

    def load_agent(self) -> None:
        self._load_agent(force_reload=False)

    def _load_agent(self, *, force_reload: bool) -> None:
        """加载 LangGraph 编译后的图"""
        managed_saver = None
        if force_reload and self._managed_checkpoint_pool is not None:
            managed_saver = getattr(self._agent, "checkpointer", None)
            if managed_saver is None:
                managed_saver = getattr(self._agent, "_checkpointer", None)
        agent, module = load_agent_module(
            self.project_dir,
            self.detection_result.entry_point,
            self.detection_result.agent_variable,
            force_reload=force_reload,
        )
        if deferred := getattr(self, "_deferred_tunnel", None):
            self._tunnel_binding = deferred.resolve(agent, module)
        local_saver = getattr(self, "_sdk_local_saver", None)
        has_tunnel = self._configured_tunnel_tools() is not None
        if has_tunnel:
            agent = self._build_loaded_tunnel_graph(module, agent, managed_saver, local_saver)
        elif local_saver is not None and getattr(agent, "checkpointer", None) is None:
            factory = self._graph_factory(module=module, agent=agent)
            agent = (
                factory(checkpointer=local_saver)
                if callable(factory)
                else bind_native_checkpointer(agent, local_saver)
            )
        if managed_saver is not None and not has_tunnel:
            # Preserve the existing durable saver and session identity on reload.
            factory = self._graph_factory(module=module, agent=agent)
            if not callable(factory):
                raise TypeError("Managed LangGraph model reload requires ksadk_graph_factory")
            agent = factory(checkpointer=managed_saver)
        if not callable(getattr(agent, "invoke", None)):
            raise TypeError("加载的对象不是有效的 LangGraph CompiledGraph")
        self._agent, self._module = agent, module
        self._loaded_model_name = self.normalize_requested_model(
            os.getenv("OPENAI_MODEL_NAME") or os.getenv("MODEL_NAME")
        )

    def prepare_for_request(self, model: str | None) -> None:
        normalized = self.sync_process_model_env(model)
        if normalized is None or self._agent is None:
            return
        if normalized == getattr(self, "_loaded_model_name", None):
            return
        self._load_agent(force_reload=True)

    def get_session_adapter(self):
        return LangGraphSessionAdapter()

    def describe_lazy_checkpoint_capability(self) -> dict[str, Any] | None:
        """Describe a checkpointer created lazily by a custom runner.

        Standard LangGraph runners expose the compiled graph through ``_agent``.
        Custom runners that construct a graph per invocation can override this
        hook so bootstrap capability discovery does not depend on a resident
        graph object.
        """
        return None

    @staticmethod
    def _checkpoint_backend_from_saver(checkpointer: Any) -> str:
        for saver_type in type(checkpointer).__mro__:
            qualified_name = f"{saver_type.__module__}.{saver_type.__name__}".lower()
            if "checkpoint.postgres" in qualified_name or "postgressaver" in qualified_name:
                return "postgres"
            if "checkpoint.sqlite" in qualified_name or "sqlitesaver" in qualified_name:
                return "sqlite"
            if "checkpoint.memory" in qualified_name or saver_type.__name__.lower() in {
                "memorysaver",
                "inmemorysaver",
            }:
                return "memory"
        return "unknown"

    @staticmethod
    def _sqlite_target_storage(database: Any) -> str:
        target = os.fspath(database).strip() if isinstance(database, (str, os.PathLike)) else ""
        if not target:
            return "memory"
        lowered = target.lower()
        if lowered == ":memory:":
            return "memory"
        if lowered.startswith("file:"):
            path, _, query = lowered.partition("?")
            if path in {"file:", "file::memory:"} or "mode=memory" in query.split("&"):
                return "memory"
        return "file"

    @classmethod
    def _sqlite_checkpoint_storage(cls, checkpointer: Any) -> str:
        connection = getattr(checkpointer, "conn", None)
        if isinstance(connection, sqlite3.Connection):
            try:
                rows = connection.execute("PRAGMA database_list").fetchall()
            except Exception:
                return "unknown"
            for row in rows:
                if len(row) >= 3 and row[1] == "main":
                    return "file" if str(row[2] or "").strip() else "memory"
            return "unknown"

        # AsyncSqliteSaver keeps the original aiosqlite connector closure. Its
        # public PRAGMA API is async, while capability discovery is synchronous,
        # so inspect the connection target and fail closed if it is unavailable.
        connector = getattr(connection, "_connector", None)
        code = getattr(connector, "__code__", None)
        closure = getattr(connector, "__closure__", None)
        if code is None or closure is None:
            return "unknown"
        try:
            closed_values = {
                name: cell.cell_contents for name, cell in zip(code.co_freevars, closure)
            }
        except (AttributeError, ValueError):
            return "unknown"
        if "database" not in closed_values:
            return "unknown"
        return cls._sqlite_target_storage(closed_values["database"])

    @classmethod
    def _checkpoint_capability_for_backend(
        cls,
        backend: str,
        *,
        checkpointer: Any = None,
    ) -> dict[str, Any]:
        if backend == "postgres":
            return {
                "Supported": True,
                "Backend": "postgres",
                "Scope": "shared",
                "Durable": True,
                "SharedAcrossPods": True,
                "ResumeMode": "time_travel",
                "Reason": "",
            }
        if backend == "sqlite":
            if checkpointer is not None:
                storage = cls._sqlite_checkpoint_storage(checkpointer)
                if storage != "file":
                    return {
                        "Supported": False,
                        "Backend": "sqlite",
                        "Scope": "process_local" if storage == "memory" else "unknown",
                        "Durable": False,
                        "SharedAcrossPods": False,
                        "ResumeMode": "none",
                        "ReasonCode": "CHECKPOINTER_NOT_DURABLE",
                        "Reason": (
                            "In-memory SQLite checkpoint cannot be recovered after process restart"
                            if storage == "memory"
                            else "SQLite checkpoint file target cannot be verified as durable"
                        ),
                    }
            return {
                "Supported": True,
                "Backend": "sqlite",
                "Scope": "pod_local",
                "Durable": True,
                "SharedAcrossPods": False,
                "ResumeMode": "time_travel",
                "Reason": (
                    "SQLite checkpoint is durable for local web debugging "
                    "but is not shared across pods"
                ),
            }
        if backend == "memory":
            return {
                "Supported": False,
                "Backend": "memory",
                "Scope": "process_local",
                "Durable": False,
                "SharedAcrossPods": False,
                "ResumeMode": "none",
                "ReasonCode": "CHECKPOINTER_NOT_DURABLE",
                "Reason": (
                    "In-memory checkpoint cannot be recovered after process restart or across pods"
                ),
            }
        return {
            "Supported": False,
            "Backend": "unknown",
            "Scope": "unknown",
            "Durable": False,
            "SharedAcrossPods": False,
            "ResumeMode": "none",
            "ReasonCode": "CHECKPOINTER_NOT_DURABLE",
            "Reason": "LangGraph checkpointer backend is not recognized as durable",
        }

    @staticmethod
    def _invalid_lazy_checkpoint_capability(
        capability: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        source = capability or {}
        return {
            "Supported": False,
            "Backend": str(source.get("Backend") or "unknown").strip().lower(),
            "Scope": str(source.get("Scope") or "unknown").strip().lower(),
            "Durable": bool(source.get("Durable")),
            "SharedAcrossPods": bool(source.get("SharedAcrossPods")),
            "ResumeMode": "none",
            "ReasonCode": "CHECKPOINTER_NOT_DURABLE",
            "Reason": "Lazy LangGraph checkpoint capability is invalid or not durably resumable",
        }

    @classmethod
    def _normalize_lazy_checkpoint_capability(cls, capability: Any) -> dict[str, Any]:
        if not isinstance(capability, Mapping):
            return cls._invalid_lazy_checkpoint_capability()

        backend = str(capability.get("Backend") or "unknown").strip().lower()
        scope = str(capability.get("Scope") or "unknown").strip().lower()
        durable = capability.get("Durable") is True
        shared = capability.get("SharedAcrossPods") is True
        resume_mode = str(capability.get("ResumeMode") or "none").strip().lower()
        supported = capability.get("Supported") is True

        if supported:
            valid = (
                durable
                and resume_mode == "time_travel"
                and (
                    (backend == "postgres" and scope == "shared" and shared)
                    or (backend == "sqlite" and scope == "pod_local" and not shared)
                )
            )
            if not valid:
                return cls._invalid_lazy_checkpoint_capability(capability)

        return {
            "Supported": supported,
            "Backend": backend,
            "Scope": scope,
            "Durable": durable,
            "SharedAcrossPods": shared,
            "ResumeMode": resume_mode if supported else "none",
            "Reason": str(capability.get("Reason") or "").strip(),
        }

    def describe_checkpoint_capability(self) -> dict[str, Any]:
        agent = getattr(self, "_agent", None)
        checkpointer = getattr(agent, "checkpointer", None)
        if checkpointer is None:
            checkpointer = getattr(agent, "_checkpointer", None)
        if checkpointer is False:
            return {
                "Supported": False, "Backend": "none", "Scope": "unknown",
                "Durable": False, "SharedAcrossPods": False, "ResumeMode": "none",
                "ReasonCode": "CHECKPOINT_DISABLED",
                "Reason": "LangGraph checkpointer is explicitly disabled",
            }
        if checkpointer is None:
            lazy_capability = self.describe_lazy_checkpoint_capability()
            if lazy_capability is not None:
                return self._normalize_lazy_checkpoint_capability(lazy_capability)
            if self._managed_checkpoint_error is not None:
                reason_code, reason = self._managed_checkpoint_error
                return {
                    "Supported": False,
                    "Backend": "postgres",
                    "Scope": "unknown",
                    "Durable": False,
                    "SharedAcrossPods": False,
                    "ResumeMode": "none",
                    "ReasonCode": reason_code,
                    "Reason": reason,
                }
            return {
                "Supported": False,
                "Backend": "none",
                "Scope": "unknown",
                "Durable": False,
                "SharedAcrossPods": False,
                "ReasonCode": "CHECKPOINTER_NOT_DURABLE",
                "Reason": "LangGraph graph has no configured checkpointer",
            }
        return self.checkpoint_capability_for_saver(checkpointer)

    @classmethod
    def checkpoint_capability_for_saver(cls, checkpointer: Any) -> dict[str, Any]:
        backend = cls._checkpoint_backend_from_saver(checkpointer)
        if backend == "unknown" and checkpointer is not None and checkpointer is not False:
            configured_backend = str(os.getenv("KSADK_CHECKPOINT_BACKEND") or "").strip().lower()
            if configured_backend in {"postgres", "sqlite", "memory"}:
                backend = configured_backend
        return cls._checkpoint_capability_for_backend(backend, checkpointer=checkpointer)

    def get_runtime_capabilities(self) -> dict[str, Any]:
        capabilities = super().get_runtime_capabilities()
        capabilities["model_call_boundaries"] = True
        reason_code = str(capabilities["Checkpoint"].get("ReasonCode") or "")
        if reason_code:
            capabilities["ResumeRun"]["ReasonCode"] = reason_code
        capabilities["SessionContinuity"] = {
            "Supported": True,
            "Type": (
                "checkpoint" if capabilities["Checkpoint"].get("Supported") else "semantic_replay"
            ),
            "Level": "runtime" if capabilities["Checkpoint"].get("Supported") else "semantic",
            "Reason": "",
        }
        return capabilities

    @staticmethod
    def _env_flag(name: str) -> bool:
        return str(os.getenv(name) or "").strip().lower() in {
            "1",
            "true",
            "yes",
            "on",
        }

    async def _create_managed_postgres_saver(self, dsn: str) -> tuple[Any, Any]:
        from psycopg.rows import dict_row
        from psycopg_pool import AsyncConnectionPool

        from ksadk.harness.engine.postgres_checkpointer import bounded_postgres_saver_class

        budget = session_db_budget()
        timeout = budget.connect_seconds
        # Reserve checkout time for replacing one silent idle socket. Spending
        # the entire checkout budget on its probe would fail a healthy run
        # even when a fresh database connection is immediately available.
        probe_timeout = min(budget.read_acquire_seconds / 2, timeout / 2)

        async def check_connection(connection):
            # Pool checkout's deadline does not bound its check callback.
            # A silent idle socket must not hold the saver lock indefinitely.
            probe = asyncio.create_task(AsyncConnectionPool.check_connection(connection))
            try:
                done, _ = await asyncio.wait((probe,), timeout=probe_timeout)
                if not done:
                    # Close before cancellation: psycopg's query cancellation
                    # also needs a responding server and can itself stall.
                    await connection.close()
                    raise TimeoutError("checkpoint connection health check timed out")
                await probe
            except asyncio.CancelledError:
                await connection.close()
                raise
            finally:
                if not probe.done():
                    probe.cancel()
                await asyncio.gather(probe, return_exceptions=True)

        pool = AsyncConnectionPool(
            conninfo=dsn,
            min_size=1,
            max_size=10,
            open=False,
            timeout=budget.write_acquire_seconds,
            # Discard dead idle sockets before a checkpoint operation starts.
            # This retries connection checkout, never graph execution or writes.
            check=check_connection,
            kwargs={
                "autocommit": True,
                "prepare_threshold": 0,
                "row_factory": dict_row,
                "connect_timeout": max(1, int(budget.connect_seconds + 0.999)),
                "options": f"-c statement_timeout={max(1, int(budget.write_sql_seconds * 1000))} "
                           f"-c lock_timeout={max(1, int(budget.lock_seconds * 1000))}",
            },
        )
        try:
            await pool.open(wait=True, timeout=timeout)
            saver = bounded_postgres_saver_class()(pool, budget=budget)
            await saver.setup()
            return saver, pool
        except Exception:
            await pool.close(timeout=budget.cleanup_seconds)
            raise

    async def prepare_runtime_capabilities(self) -> None:
        await self._prepare_managed_checkpoint(allow_transient_retry=False)
        if (
            self._effective_session_target is not None
            and self._managed_checkpoint_error is not None
        ):
            code, _ = self._managed_checkpoint_error
            raise RuntimeError(f"{code}: managed Kernel checkpoint initialization failed")

    async def refresh_runtime_capabilities(self) -> None:
        await self._prepare_managed_checkpoint(allow_transient_retry=True)

    async def attach_runtime_handle(self, handle: Any) -> bool:
        """Validate a persisted LangGraph checkpoint handle for Runtime v2.

        The concrete graph resolves the checkpoint during its native resume
        call.  Attachment verifies the durable backend and the complete native
        address without fabricating process-local ownership.
        """

        if str(getattr(handle, "runtime_type", "") or "").strip().lower() != "langgraph":
            return False
        native_ref = getattr(handle, "native_ref", None)
        if not isinstance(native_ref, Mapping):
            return False
        framework_ref = native_ref.get("framework_ref")
        langgraph_ref = (
            framework_ref.get("langgraph") if isinstance(framework_ref, Mapping) else None
        )
        checkpoint_id = str(
            native_ref.get("checkpoint_id")
            or (langgraph_ref.get("checkpoint_id") if isinstance(langgraph_ref, Mapping) else "")
            or ""
        ).strip()
        thread_id = str(
            native_ref.get("thread_id")
            or (langgraph_ref.get("thread_id") if isinstance(langgraph_ref, Mapping) else "")
            or ""
        ).strip()
        if not checkpoint_id or not thread_id:
            return False

        await self.prepare_runtime_capabilities()
        capability = self.describe_checkpoint_capability()
        if not bool(
            capability.get("Supported")
            and capability.get("Durable")
        ):
            return False

        configurable = {
            "thread_id": thread_id,
            "checkpoint_id": checkpoint_id,
        }
        checkpoint_ns = str(
            native_ref.get("checkpoint_ns")
            or (langgraph_ref.get("checkpoint_ns") if isinstance(langgraph_ref, Mapping) else "")
            or ""
        ).strip()
        # Explicit SQLite lookups reuse this config when rebuilding the parent
        # map. The root namespace must be present even though its value is "".
        configurable["checkpoint_ns"] = checkpoint_ns
        config = {"configurable": configurable}

        if callable(
            getattr(self._agent, "aget_state", None) or getattr(self._agent, "get_state", None)
        ):
            return await self._checkpoint_state_resolves(
                config,
                thread_id=thread_id,
                checkpoint_id=checkpoint_id,
                checkpoint_ns=checkpoint_ns,
            )

        with_graph = getattr(self, "_with_graph", None)
        if not callable(with_graph):
            return False

        async def validate_lazy_graph() -> bool:
            return await self._checkpoint_state_resolves(
                config,
                thread_id=thread_id,
                checkpoint_id=checkpoint_id,
                checkpoint_ns=checkpoint_ns,
            )

        return bool(await with_graph(validate_lazy_graph))

    async def _checkpoint_state_resolves(
        self,
        config: Mapping[str, Any],
        *,
        thread_id: str,
        checkpoint_id: str,
        checkpoint_ns: str,
    ) -> bool:
        """Confirm one exact persisted checkpoint through the active graph."""

        state, _error = await self._read_graph_state(config)
        if state is None:
            return False
        state_created_at = (
            state.get("created_at")
            if isinstance(state, Mapping)
            else getattr(state, "created_at", None)
        )
        state_metadata = (
            state.get("metadata")
            if isinstance(state, Mapping)
            else getattr(state, "metadata", None)
        )
        if state_created_at is None and state_metadata is None:
            return False
        resolved_ref = self._checkpoint_ref_from_state(state).get("langgraph", {})
        if not isinstance(resolved_ref, Mapping):
            return False
        if str(resolved_ref.get("thread_id") or "").strip() != thread_id:
            return False
        if str(resolved_ref.get("checkpoint_id") or "").strip() != checkpoint_id:
            return False
        if checkpoint_ns and str(resolved_ref.get("checkpoint_ns") or "").strip() != checkpoint_ns:
            return False
        return True

    async def _prepare_managed_checkpoint(self, *, allow_transient_retry: bool) -> None:
        if self._managed_checkpoint_state in {"ready", "terminal_failure"}:
            return
        if self._managed_checkpoint_state == "transient_failure" and not allow_transient_retry:
            return
        async with self._managed_checkpoint_lock:
            if self._managed_checkpoint_state in {"ready", "terminal_failure"}:
                return
            if self._managed_checkpoint_state == "transient_failure" and not allow_transient_retry:
                return

            auto_enabled = self._env_flag("KSADK_LANGGRAPH_AUTO_CHECKPOINT")
            if auto_enabled and self._agent is None:
                self.load_agent()

            checkpointer = getattr(self._agent, "checkpointer", None)
            if checkpointer is None:
                checkpointer = getattr(self._agent, "_checkpointer", None)
            # A caller-owned saver (including False) is never an invitation to replace it.
            if checkpointer is not None:
                self._managed_checkpoint_prepared = True
                self._managed_checkpoint_state = "ready"
                return

            if not auto_enabled:
                self._managed_checkpoint_prepared = True
                self._managed_checkpoint_state = "terminal_failure"
                return

            topology = resolve_persistence_topology(
                framework="langgraph", effective_session=self._effective_session_target,
            )
            checkpoint_target = topology.checkpoint
            if not checkpoint_target.dsn:
                backend = os.getenv("KSADK_CHECKPOINT_BACKEND", "").strip().lower()
                if backend == "postgres" or topology.session.backend == "postgres":
                    self._managed_checkpoint_error = (
                        "CHECKPOINT_DSN_REQUIRED",
                        "PostgreSQL checkpoint was selected without a connection address",
                    )
                    self._managed_checkpoint_prepared = True
                    self._managed_checkpoint_state = "terminal_failure"
                    return
                if backend not in {"", "local", "sqlite", "memory"}:
                    raise ValueError("Unsupported LangGraph checkpoint backend")
                await self._bind_local_checkpoint(
                    backend="memory" if backend == "memory" else "sqlite",
                )
                self._managed_checkpoint_prepared = True
                self._managed_checkpoint_state = "ready"
                return

            # 探测路径可能先于首个 chat 请求 probe（本地调试与手动部署形态的
            # capability adapter 均未 preflight）。此时驻留图还没加载，先完成
            # 模块加载：既避免把"未加载"误判为"无 durable checkpointer"，
            # 也避免对未初始化的 _module 抛 AttributeError 被静默吞掉。
            if self._agent is None:
                self.load_agent()

            factory = self._graph_factory()
            if not callable(factory):
                self._managed_checkpoint_error = (
                    "LANGGRAPH_FACTORY_REQUIRED",
                    "LangGraph graph has no durable checkpointer; export "
                    "ksadk_graph_factory(*, checkpointer) for managed PostgreSQL checkpoints",
                )
                self._managed_checkpoint_prepared = True
                self._managed_checkpoint_state = "terminal_failure"
                return

            # 标准消息图由 Runner 统一处理历史；非标准业务状态继续使用原 hook。
            from ksadk.runners._langgraph_context import framework_summary, standard_messages

            prepare_state_hook = getattr(self._module, "ksadk_prepare_state", None)
            if (not callable(prepare_state_hook) and self._sdk_mcp_agent() is None
                    and not standard_messages(self._agent) and not framework_summary(self._agent)):
                self._managed_checkpoint_error = (
                    "PREPARE_STATE_HOOK_REQUIRED",
                    "Managed PostgreSQL checkpoint requires ksadk_prepare_state hook to "
                    "avoid double history injection (checkpointer messages restore + "
                    "_to_state history). Export ksadk_prepare_state(payload, "
                    "session_context) in the agent module.",
                )
                self._managed_checkpoint_prepared = True
                self._managed_checkpoint_state = "terminal_failure"
                return

            pool = None
            try:
                saver, pool = await self._create_managed_postgres_saver(checkpoint_target.dsn)
                managed_graph = factory(checkpointer=saver)
                if not callable(getattr(managed_graph, "invoke", None)):
                    raise TypeError("ksadk_graph_factory must return a compiled LangGraph graph")
                self._agent = managed_graph
                self._managed_checkpoint_pool = pool
                self._managed_checkpoint_error = None
                self._managed_checkpoint_state = "ready"
            except (ModuleNotFoundError, ImportError):
                self._managed_checkpoint_error = (
                    "DEPENDENCY_MISSING",
                    "langgraph-checkpoint-postgres and psycopg are required "
                    "for managed checkpoints",
                )
                self._managed_checkpoint_state = "terminal_failure"
            except Exception as exc:
                error_name = type(exc).__name__.lower()
                authentication_failure = any(
                    marker in error_name
                    for marker in ("password", "authentication", "authorization")
                )
                permission_failure = any(
                    marker in error_name for marker in ("privilege", "permission")
                )
                terminal = (
                    authentication_failure
                    or permission_failure
                    or isinstance(exc, (TypeError, ValueError))
                )
                reason_code = (
                    "AUTH_FAILED"
                    if authentication_failure
                    else "SCHEMA_PERMISSION_DENIED"
                    if permission_failure
                    else "CHECKPOINTER_NOT_DURABLE"
                    if terminal
                    else "CHECKPOINT_STORE_UNREACHABLE"
                )
                self._managed_checkpoint_error = (
                    reason_code,
                    "Managed LangGraph PostgreSQL checkpointer initialization failed",
                )
                self._managed_checkpoint_state = (
                    "terminal_failure" if terminal else "transient_failure"
                )
            finally:
                if pool is not None and self._managed_checkpoint_pool is None:
                    try:
                        await pool.close()
                    except Exception:
                        pass
                self._managed_checkpoint_prepared = True

    async def close(self) -> None:
        await self._close_local_checkpoint()
        pool = self._managed_checkpoint_pool
        self._managed_checkpoint_pool = None
        if pool is not None:
            await pool.close()
        await super().close()

    def _resolve_recursion_limit(self) -> int:
        """解析本次运行的 recursion_limit。

        LangChain 的 ``astream_events`` 入口会用库默认值 25 填充调用 config，
        随后 ``Pregel.astream`` 的合并里这个显式 25 会覆盖图实例
        ``with_config`` 设置的图级默认值——业务侧的 recursion_limit 在流式
        路径上因此静默失效（生产 GraphRecursionError 的根因）。所以 runner
        必须在调用 config 里显式携带非默认值：优先图自身 config（业务
        ``with_config`` 的设置），其次环境变量，最后 runner 默认 50。
        """
        agent_config = getattr(self._agent, "config", None)
        if isinstance(agent_config, Mapping):
            try:
                value = int(agent_config.get("recursion_limit") or 0)
            except (TypeError, ValueError):
                value = 0
            if value > 0:
                return value
        raw = str(os.getenv("KSADK_LANGGRAPH_RECURSION_LIMIT") or "").strip()
        if raw:
            try:
                value = int(raw)
            except ValueError:
                value = 0
            if value > 0:
                return value
        return 50

    def _get_config(self, session_id: str) -> dict:
        """获取运行配置

        只写 thread_id：checkpoint_ns 是 LangGraph 的子图寻址字段，不是租户
        隔离字段。把租户/agent scope 塞进 configurable.checkpoint_ns 会让
        Pregel 的 aget_state 走子图重定向并抛 "Subgraph <scope> not found"，
        静默打掉流式路径的待审批探测。租户隔离由 thread_id 承担。

        recursion_limit 见 ``_resolve_recursion_limit``：astream_events 会用
        默认 25 覆盖图级设置，必须在这里显式携带非默认值。
        """
        return {
            "configurable": {"thread_id": session_id},
            "recursion_limit": self._resolve_recursion_limit(),
        }

    @staticmethod
    def _extract_langgraph_checkpoint_ref(payload: Dict[str, Any]) -> dict[str, Any]:
        framework_ref = payload.get("framework_ref") or {}
        if not isinstance(framework_ref, dict):
            return {}
        langgraph_ref = framework_ref.get("langgraph") or {}
        if not isinstance(langgraph_ref, dict):
            return {}
        return dict(langgraph_ref)

    def _known_subgraph_namespaces(self) -> set[str]:
        """当前图里真实存在的子图 namespace 集合（无法探测时返回空集）。"""
        return known_subgraph_namespaces(self._agent)

    async def _graph_execution_config(
        self,
        session_id: str,
        checkpoint_ref: dict[str, Any] | None,
        *,
        resume_context: dict[str, Any] | None = None,
    ) -> tuple[dict[str, Any], RootInterrupt | None, frozenset[str] | None]:
        config = await self._get_session_config(session_id)
        if checkpoint_ref is not None:
            config = self._apply_checkpoint_resume_config(
                config,
                session_id=session_id,
                checkpoint_ref=checkpoint_ref,
                enforce_bound_thread=bool(self._invocation_identity_scope_ref()),
            )
        address = config["configurable"]
        child_interrupt_ids = None
        if resume_context and resume_context.get("submitted"):
            from ksadk.runners._langgraph_interactions import native_resume_root

            root_id = await native_resume_root(self, config, resume_context)
        elif checkpoint_ref is None:
            return config, None, None
        elif namespace := address["checkpoint_ns"]:
            # A child namespace includes its parent task ID. Verify the head of
            # that exact task, even when the thread has moved to another turn.
            child, error = await self._read_graph_state(self._latest_checkpoint_config(config))
            saved = (getattr(child, "config", None) or {}).get("configurable") or {}
            checkpoints = saved.get("checkpoint_map") or {}
            if (
                error
                or any(
                    saved.get(key) != address[key]
                    for key in ("thread_id", "checkpoint_ns", "checkpoint_id")
                )
                or not checkpoints.get("")
                or checkpoints.get(namespace) != address["checkpoint_id"]
            ):
                raise ValueError(
                    "Cannot resolve the saved LangGraph subgraph checkpoint"
                ) from error

            root_id = checkpoints[""]
            child_interrupt_ids = frozenset(i.id for i in getattr(child, "interrupts", ()))
        else:
            # A root waiting on a child may also have completed parallel tasks.
            # Keep ordinary (non-waiting) time travel on its explicit snapshot.
            root, error = await self._read_graph_state(config)
            if error:
                raise ValueError("Cannot read the saved LangGraph checkpoint") from error
            root_id = address["checkpoint_id"] if getattr(root, "interrupts", ()) else None
            if root_id and not any(
                task.interrupts and task.result is None for task in root.tasks
            ):
                # Historical snapshots retain interrupts after their tasks
                # commit. Reusing their writes would run successors again.
                raise ValueError("LangGraph checkpoint is no longer waiting for input")

        if root_id:
            # Pin only the root. Explicit replay IDs (including child entries
            # in checkpoint_map) discard resume writes and redo completed tasks.
            address.pop("checkpoint_id")
            address.update(checkpoint_ns="", checkpoint_map={"": root_id})

        from langchain_core.runnables.config import merge_configs

        interrupt = RootInterrupt()
        return merge_configs(config, {"callbacks": [interrupt]}), interrupt, child_interrupt_ids

    def _apply_checkpoint_resume_config(
        self,
        config: dict[str, Any],
        *,
        session_id: str,
        checkpoint_ref: dict[str, Any],
        enforce_bound_thread: bool = False,
    ) -> dict[str, Any]:
        checkpoint_id = str(checkpoint_ref.get("checkpoint_id") or "").strip()
        if not checkpoint_id:
            raise ValueError("checkpoint_resume requires framework_ref.langgraph.checkpoint_id")

        configured = dict(config.get("configurable") or {})
        bound_thread_id = str(configured.get("thread_id") or session_id or "").strip()
        requested_thread_id = str(checkpoint_ref.get("thread_id") or "").strip()
        if enforce_bound_thread and requested_thread_id and requested_thread_id != bound_thread_id:
            raise ValueError("checkpoint_resume thread does not belong to this session")
        thread_id = requested_thread_id or bound_thread_id
        if not thread_id:
            raise ValueError(
                "checkpoint_resume requires session_id or framework_ref.langgraph.thread_id"
            )

        next_config = dict(config)
        configurable = dict(next_config.get("configurable") or {})
        configurable["thread_id"] = thread_id
        # checkpoint_ns 只承载 LangGraph 子图寻址语义。真实运行时 namespace 的
        # 格式是 "<子图名>:<task_path>"（如 inner:<task-id>），get_subgraphs()
        # 返回的是裸子图名——所以校验必须只比对首段，合法时保留原始完整
        # namespace（带任务路径；否则 aget_state 定位不到对应 checkpoint）。
        # 不匹配的地址（含历史租户/agent scope 残留）显性报错，绝不静默改写
        # 成根地址——静默改写曾让恢复悄悄指向不存在的 checkpoint。
        requested_namespace = str(checkpoint_ref.get("checkpoint_ns") or "").strip()
        if requested_namespace:
            known = self._known_subgraph_namespaces()
            leading = requested_namespace.split(":", 1)[0]
            if leading not in known:
                raise ValueError(
                    "checkpoint_resume checkpoint_ns does not address any subgraph "
                    f"of this graph: {requested_namespace!r} "
                    f"(known subgraphs: {sorted(known) or 'none'})"
                )
        configurable["checkpoint_ns"] = requested_namespace
        configurable["checkpoint_id"] = checkpoint_id
        next_config["configurable"] = configurable
        return next_config

    @staticmethod
    def _unwrap_resume_value(resume_value: Any) -> Any:
        """从 ksadk_resume 包装中提取实际 resume value。

        KsADK 的 ksadk_resume 协议把用户决策包在 ``{"type":"ksadk_resume",
        "interrupt_id":..., "value":{...}}`` 里，但 ``Command(resume=...)``
        期望直接收到框架能识别的值（如 HumanInTheLoopMiddleware 的
        ``{"decisions":[...]}``）。这里拆掉外层包装，把 ``value`` 内容
        作为 resume value 返回。有 interrupt_id 时保留原生 {id: value} 定向
        恢复语义，避免并行 interrupt 丢失目标；无 ID 时保留单 interrupt 值路径。

        非 ksadk_resume 类型（mcp_approval_response 等）原样返回，保持
        既有内置工具审批路径不变；ToolGateway 走 semantic resume 分支，
        不经过此处。
        """
        if isinstance(resume_value, Mapping):
            item_type = str(resume_value.get("type") or "").strip()
            if item_type in {"ksadk_resume", "ksadk.approval_response"}:
                inner = resume_value.get("value")
                if inner is not None:
                    interrupt_id = str(
                        resume_value.get("interrupt_id")
                        or resume_value.get("approval_request_id")
                        or resume_value.get("id")
                        or ""
                    ).strip()
                    # Parallel graph tasks must receive only their own decision.
                    return {interrupt_id: inner} if interrupt_id else inner
        return resume_value

    @staticmethod
    def _checkpoint_resume_input(
        value: Any,
        *,
        payload_provided: bool,
        interrupt_id: str,
        child_interrupt_ids: frozenset[str] | None = None,
    ) -> Command | None:
        if not payload_provided:
            return None
        if child_interrupt_ids is not None:
            # The command runs at the root. Restrict both explicit IDs and
            # LangGraph's 32-hex-key resume maps to the selected child.
            addressed = isinstance(value, dict) and bool(value) and all(
                isinstance(key, str) and re.fullmatch(r"[0-9a-f]{32}", key) for key in value
            )
            if interrupt_id and interrupt_id not in child_interrupt_ids:
                raise ValueError("Interrupt does not belong to the selected subgraph")
            if addressed:
                allowed = {interrupt_id} if interrupt_id else child_interrupt_ids
                if not value.keys() <= allowed:
                    raise ValueError("Resume map does not belong to the selected subgraph")
                return Command(resume=value)
            if not interrupt_id and len(child_interrupt_ids) == 1:
                (interrupt_id,) = child_interrupt_ids
            if not interrupt_id:
                raise ValueError("A single pending interrupt is required in the selected subgraph")
        resume_value = {interrupt_id: value} if interrupt_id else value
        return Command(resume=resume_value)

    @staticmethod
    def _is_gateway_approval_semantic_resume(value: Any) -> bool:
        """Return whether a completed ToolGateway approval needs a fresh turn."""

        return bool(
            isinstance(value, Mapping)
            and value.get("_ksadk_gateway_approval_resume") is True
            and str(value.get("type") or "") == "function_call_output"
        )

    @staticmethod
    def _gateway_approval_follow_up_input() -> str:
        """Build the neutral prompt used after an approved terminal tool call."""

        return (
            "系统已完成此前获批的操作。请基于会话记录中的真实结果，直接向用户说明完成情况；"
            "不要重试，也不要再次要求确认。"
        )

    @staticmethod
    def _checkpoint_ref_from_state(state: Any) -> dict[str, Any]:
        state_config = None
        if isinstance(state, dict):
            state_config = state.get("config")
        else:
            state_config = getattr(state, "config", None)
        if not isinstance(state_config, dict):
            return {}
        configurable = state_config.get("configurable") or {}
        if not isinstance(configurable, dict):
            return {}
        thread_id = str(configurable.get("thread_id") or "").strip()
        checkpoint_id = str(configurable.get("checkpoint_id") or "").strip()
        if not thread_id or not checkpoint_id:
            return {}
        next_nodes_raw = (
            state.get("next") if isinstance(state, dict) else getattr(state, "next", None)
        )
        next_nodes: list[str] = []
        if isinstance(next_nodes_raw, str):
            if next_nodes_raw.strip():
                next_nodes = [next_nodes_raw.strip()]
        elif isinstance(next_nodes_raw, (list, tuple, set)):
            next_nodes = [str(item).strip() for item in next_nodes_raw if str(item or "").strip()]
        return {
            "langgraph": {
                "thread_id": thread_id,
                **(
                    {"checkpoint_ns": str(configurable.get("checkpoint_ns")).strip()}
                    if str(configurable.get("checkpoint_ns") or "").strip()
                    else {}
                ),
                "checkpoint_id": checkpoint_id,
                **({"next_node": next_nodes[0], "next_nodes": next_nodes} if next_nodes else {}),
            }
        }

    async def _latest_checkpoint_metadata(self, config: dict[str, Any]) -> dict[str, Any]:
        state, _error = await self._read_graph_state(config)
        if state is None:
            return {}
        framework_ref = self._checkpoint_ref_from_state(state)
        if not framework_ref:
            return {}
        langgraph_ref = framework_ref.get("langgraph") if isinstance(framework_ref, dict) else {}
        next_node = ""
        if isinstance(langgraph_ref, dict):
            next_node = str(langgraph_ref.get("next_node") or "").strip()
        checkpoint_capability = self.describe_checkpoint_capability()
        is_terminal = not bool(next_node)
        is_resumable = bool(
            checkpoint_capability.get("Supported")
            and next_node
            and checkpoint_capability.get("Scope") != "process_local"
        )
        return {
            "agentengine": {
                "framework": "langgraph",
                "framework_ref": framework_ref,
                "next_node": next_node,
                "is_terminal": is_terminal,
                "is_resumable": is_resumable,
                "resume_status": "resumable" if is_resumable else "disabled",
                "resume_disabled_reason": (
                    "该 checkpoint 已是终态；可选择更早恢复点重跑"
                    if is_terminal
                    else str(checkpoint_capability.get("Reason") or "")
                ),
                "backend": checkpoint_capability.get("Backend"),
                "scope": checkpoint_capability.get("Scope"),
                "durable": bool(checkpoint_capability.get("Durable")),
            }
        }

    async def _latest_state_usage(self, config: dict[str, Any]) -> dict[str, Any]:
        state, _error = await self._read_graph_state(config)
        if state is None:
            return {}
        values = getattr(state, "values", None)
        if values is not None:
            return self._extract_usage(values)
        return {}

    @staticmethod
    def _latest_checkpoint_config(
        config: dict[str, Any], interrupt: RootInterrupt | None = None
    ) -> dict[str, Any]:
        """Read the actual interrupted root, or the latest state after a completed turn."""
        latest_config = dict(config)
        configurable = dict(latest_config.get("configurable") or {})
        configurable.pop("checkpoint_id", None)
        configurable.pop("checkpoint_map", None)
        if interrupt and interrupt.checkpoint_id:
            configurable["checkpoint_id"] = interrupt.checkpoint_id
        latest_config["configurable"] = configurable
        return latest_config

    @staticmethod
    def _ambient_context_text(payload: Dict[str, Any]) -> str:
        sections: list[str] = []
        kb_context = payload.get("kb_context") or {}
        kb_text = (
            str(kb_context.get("formatted_text") or "").strip()
            if isinstance(kb_context, dict)
            else ""
        )
        if kb_text:
            sections.append(f"Knowledge base context:\n{kb_text}")

        memory_context = payload.get("memory_context") or {}
        memory_text = (
            str(memory_context.get("formatted_text") or "").strip()
            if isinstance(memory_context, dict)
            else ""
        )
        if memory_text:
            sections.append(f"Long-term memory context:\n{memory_text}")

        return "\n\n".join(section for section in sections if section)

    @staticmethod
    def _strip_platform_context_fields(payload: Dict[str, Any]) -> Dict[str, Any]:
        return {
            key: value
            for key, value in payload.items()
            if key not in {"platform_context", "kb_context", "memory_context"}
        }

    def _has_prepare_state_hook(self) -> bool:
        module = getattr(self, "_module", None)
        return (
            callable(getattr(module, "ksadk_prepare_state", None))
            or self._sdk_mcp_agent() is not None
        )

    def uses_ksadk_model_context(self) -> bool:
        from ksadk.runners._langgraph_context import framework_summary, standard_messages

        return standard_messages(self._agent) and not framework_summary(self._agent)

    async def _prepare_new_turn_state(
        self,
        payload: Dict[str, Any],
        session_id: str,
        history: list,
        *,
        config: dict | None = None,
        is_resume: bool = False,
    ) -> Dict[str, Any]:
        from copy import deepcopy

        from langchain_core.messages import SystemMessage, convert_to_messages
        from langgraph.types import Overwrite

        from ksadk.runners._langgraph_context import (
            TURN_KEY,
            checkpoint_messages,
            current_hook_messages,
            effective_history,
            framework_summary,
            merge_hook_current,
            standard_messages,
        )

        payload = dict(payload)
        projection = payload.pop("langgraph_model_context", None)
        standard = standard_messages(self._agent)
        native_summary = framework_summary(self._agent)
        append_messages = bool(
            getattr(getattr(self._agent, "channels", {}).get("messages"), "operator", None)
        )
        projected = (
            self.uses_ksadk_model_context() and isinstance(projection, dict) and not is_resume
        )
        saver = getattr(self._agent, "checkpointer", None)
        saved = []
        if (standard or native_summary) and saver and not is_resume:
            saved = await checkpoint_messages(
                self._agent, config or await self._get_session_config(session_id)
            )
        sdk_messages = (
            deepcopy(self._to_state(payload, []).get("messages", [])) if projected else None
        )
        prepare_history = history
        owns_history = projected or (
            ((standard and append_messages) or native_summary) and saved and not is_resume
        )
        has_hook = self._has_prepare_state_hook()
        if owns_history and not has_hook:
            history = []
            payload["history"] = []
        state = (
            self._prepare_state_with_hook(payload, session_id, history, is_resume=is_resume)
            if has_hook
            else self._to_state(payload, history)
        )
        if projected:
            # History remains SDK-owned. Preserve legacy hook policies and
            # custom current input without accepting its history.
            state["messages"] = merge_hook_current(
                sdk_messages,
                state.get("messages"),
                payload.get("input"),
                [prepare_history, projection.get("history", [])],
            )
        elif owns_history and has_hook and isinstance(state.get("messages"), list):
            state["messages"] = current_hook_messages(
                state["messages"],
                [prepare_history, projection.get("history", []) if projected else []],
                payload.get("input"),
            )
        if not projected or not isinstance(state.get("messages"), list):
            return state

        current = convert_to_messages(state["messages"])
        invocation = str(
            projection.get("invocation_id") or payload.get("invocation_id") or uuid.uuid4()
        )
        current = [
            message.model_copy(
                update={
                    "id": message.id
                    or str(
                        uuid.uuid5(uuid.NAMESPACE_URL, f"ksadk:{session_id}:{invocation}:{index}")
                    ),
                    "response_metadata": {**message.response_metadata, TURN_KEY: invocation},
                }
            )
            for index, message in enumerate(current)
        ]
        if not getattr(self._agent.channels["messages"], "operator", None):
            # LastValue nodes may return only their answer. Session history is
            # needed on the next turn even when that answer was checkpointed.
            projection = {**projection, "uncompacted": False}
        policies = [m for m in current if isinstance(m, SystemMessage)]
        previous = effective_history(projection, saved)
        messages = [
            *policies,
            *(m for m in previous if not (
                isinstance(m, SystemMessage)
                and any(p.content == m.content for p in policies)
            )),
            *(m for m in current if not isinstance(m, SystemMessage)),
        ]
        # Public LangGraph reducer bypass: replace this turn's messages only.
        # Other state channels and historical checkpoints are not rewritten.
        state["messages"] = (
            Overwrite(messages)
            if (
                saver
                and not getattr(saver, "_ksadk_resume_only", False)
                and getattr(self._agent.channels["messages"], "operator", None)
            )
            else messages
        )
        return state

    def _prepare_state_with_hook(
        self,
        payload: Dict[str, Any],
        session_id: str,
        history: list,
        *,
        is_resume: bool = False,
    ) -> Dict[str, Any]:
        module = getattr(self, "_module", None)
        prepare_state = getattr(module, "ksadk_prepare_state", None)
        if not callable(prepare_state):
            saver = getattr(self._agent, "checkpointer", None)
            if self._has_prepare_state_hook() and saver and not getattr(saver, "_ksadk_resume_only", False):
                return self._to_state(payload, [])
            return self._to_state(payload, history)

        normalized_payload = self._strip_platform_context_fields(payload)
        session_context = {
            "session_id": session_id,
            "history": list(history),
            "is_resume": bool(is_resume),
            "platform_context": payload.get("platform_context"),
            "kb_context": payload.get("kb_context"),
            "memory_context": payload.get("memory_context"),
        }
        prepared = prepare_state(dict(normalized_payload), session_context)
        if not isinstance(prepared, dict):
            raise TypeError("ksadk_prepare_state(payload, session_context) must return a dict")
        # A custom state hook owns application state, but must not accidentally
        # erase protocol namespaces that framework middleware consumes. In
        # particular CopilotKit reads ``ag-ui`` to decide whether to inject the
        # official A2UI tool, and reads ``copilotkit.actions`` for frontend
        # actions. Keep these namespaces narrow and transport-owned.
        for namespace in ("ag-ui", "copilotkit"):
            if namespace in normalized_payload:
                prepared.setdefault(namespace, normalized_payload[namespace])
        return prepared

    def _to_state(self, payload: Dict[str, Any], history: list) -> Dict[str, Any]:
        """将简化输入转换为 state，并保留除 input 外的附加字段。"""
        normalized_payload = self._strip_platform_context_fields(payload)
        ambient_text = self._ambient_context_text(payload)
        instructions = str(normalized_payload.pop("instructions", "") or "").strip()
        system_sections = [section for section in (instructions, ambient_text) if section]
        system_text = "\n\n".join(system_sections)

        if "input" in normalized_payload and "messages" not in normalized_payload:
            from langchain_core.messages import AIMessage, HumanMessage, SystemMessage

            messages: list[Any] = []
            if system_text:
                messages.append(SystemMessage(content=system_text))
            for msg in history:
                role = msg.get("role")
                content = msg.get("content", "")
                # Runtime-owned tool/approval records are preserved in the durable
                # transcript, but must not be taught back to LangGraph as plain text.
                if isinstance(content, str) and content.startswith(
                    ("[tool_call]", "[tool_result]", "[approval_request]", "[approval_response]")
                ):
                    continue
                if role == "user":
                    messages.append(HumanMessage(content=content))
                elif role in ("assistant", "model"):
                    messages.append(AIMessage(content=content))

            user_input = normalized_payload["input"] or "[empty message]"
            attachments = list(normalized_payload.get("attachments") or [])
            model_metadata = normalized_payload.get("model_metadata")
            user_content = self._build_langgraph_human_content(
                user_input,
                attachments,
                model_metadata=model_metadata if isinstance(model_metadata, dict) else None,
            )
            if (
                isinstance(user_content, list)
                and normalized_payload.get("has_current_files")
                and messages
                and isinstance(messages[-1], HumanMessage)
                and self._history_tail_matches_user_content(history, user_input)
            ):
                # The persisted text echo is this turn. Upgrade it in place to
                # the multimodal message instead of sending two user messages.
                messages[-1] = HumanMessage(content=user_content)
            elif not self._history_tail_matches_user_content(history, user_content):
                messages.append(HumanMessage(content=user_content))
            state = {k: v for k, v in normalized_payload.items() if k != "input"}
            state["messages"] = messages
            return state

        if "messages" in normalized_payload:
            state = dict(normalized_payload)
            if system_text and isinstance(state.get("messages"), list):
                from langchain_core.messages import SystemMessage

                state["messages"] = [SystemMessage(content=system_text), *state["messages"]]
            return state

        return normalized_payload

    @classmethod
    def _history_tail_matches_user_content(cls, history: list, user_content: Any) -> bool:
        if not history:
            return False
        tail = history[-1]
        if not isinstance(tail, dict) or tail.get("role") != "user":
            return False
        tail_text = cls._normalizable_text_content(tail.get("content"))
        user_text = cls._normalizable_text_content(user_content)
        return tail_text is not None and tail_text == user_text

    @staticmethod
    def _normalizable_text_content(content: Any) -> str | None:
        if isinstance(content, str):
            return content.strip()
        if isinstance(content, list):
            text_parts: list[str] = []
            for item in content:
                if not isinstance(item, dict) or item.get("type") != "text":
                    return None
                text_parts.append(str(item.get("text") or ""))
            return "\n".join(text_parts).strip()
        return None

    def _build_langgraph_human_content(
        self,
        user_input: str,
        attachments: list[dict[str, Any]],
        *,
        model_metadata: dict[str, Any] | None,
    ) -> Any:
        del model_metadata
        image_blocks: list[dict[str, Any]] = []

        for attachment in attachments or []:
            if not isinstance(attachment, dict):
                continue

            mime_type = str(attachment.get("mime_type") or "application/octet-stream")
            display_name = str(attachment.get("display_name") or "")
            if classify_attachment_kind(mime_type, display_name) != "image":
                continue

            data_b64 = str(attachment.get("data") or "").strip()
            transport = str(attachment.get("transport") or "")
            file_uri = str(attachment.get("file_uri") or "").strip()

            if transport == "inline" and data_b64:
                image_blocks.append(
                    {
                        "type": "image_url",
                        "image_url": {
                            "url": f"data:{mime_type};base64,{data_b64}",
                        },
                    }
                )
                continue

            if file_uri.startswith(("http://", "https://")):
                image_blocks.append(
                    {
                        "type": "image_url",
                        "image_url": {
                            "url": file_uri,
                        },
                    }
                )
                continue

            attachment_uri = attachment.get("file_uri")
            if not attachment_uri:
                continue

            raw = read_attachment_uri_bytes(
                str(attachment_uri), owner_scope_ref=self._invocation_identity_scope_ref() or None
            )
            if not raw:
                continue

            image_blocks.append(
                {
                    "type": "image_url",
                    "image_url": {
                        "url": f"data:{mime_type};base64,{base64.b64encode(raw).decode('ascii')}",
                    },
                }
            )

        if not image_blocks:
            return user_input

        content: list[dict[str, Any]] = []
        if user_input:
            content.append({"type": "text", "text": user_input})
        content.extend(image_blocks)
        return content

    async def _invoke_graph(
        self,
        payload: Any,
        *,
        config: dict[str, Any],
        context: dict[str, Any] | None,
    ) -> Any:
        if hasattr(self._agent, "ainvoke"):
            kwargs = self._build_optional_call_kwargs(
                self._agent.ainvoke,
                config=config,
                context=context,
            )
            return await self._agent.ainvoke(payload, **kwargs)
        kwargs = self._build_optional_call_kwargs(
            self._agent.invoke,
            config=config,
            context=context,
        )
        return self._agent.invoke(payload, **kwargs)

    async def _invoke_from_stream_events(self, input_data: Dict[str, Any]) -> Dict[str, Any]:
        chunks: list[dict[str, Any]] = []
        accumulated_text = ""
        final_chunk: dict[str, Any] | None = None
        metadata: dict[str, Any] = {}

        async for chunk in self.stream(input_data):
            chunks.append(dict(chunk))
            chunk_type = chunk.get("type")
            if chunk_type == "text":
                accumulated_text += str(chunk.get("delta") or "")
            elif chunk_type == "final":
                final_chunk = dict(chunk)
            elif chunk_type == "checkpoint":
                chunk_metadata = chunk.get("metadata")
                if isinstance(chunk_metadata, Mapping):
                    metadata.update(dict(chunk_metadata))
            elif chunk_type == "interrupt":
                return {
                    "type": "interrupt",
                    "interrupt_info": chunk.get("interrupt_info"),
                    "session_id": chunk.get("session_id") or input_data.get("session_id"),
                    "output": (
                        chunk.get("interrupt_info", {}).get("message", "需要用户确认")
                        if isinstance(chunk.get("interrupt_info"), Mapping)
                        else "需要用户确认"
                    ),
                    "raw": {"chunks": chunks},
                }

        if final_chunk:
            output_text = str(final_chunk.get("output") or accumulated_text)
            final_metadata = final_chunk.get("metadata")
            if isinstance(final_metadata, Mapping):
                metadata = {**dict(final_metadata), **metadata}
            result: dict[str, Any] = {
                "output": output_text, "raw": {"chunks": chunks},
                **skill_eval_response_fields(final_chunk),
            }
            usage = final_chunk.get("usage")
            if isinstance(usage, Mapping) and usage:
                result["usage"] = dict(usage)
            if timing := extract_timing(final_chunk):
                result["timing"] = timing
            if metadata:
                result["metadata"] = metadata
            return result

        return {"output": accumulated_text, "raw": {"chunks": chunks}}

    @fresh_user_checkpoint
    @model_budget_scope
    async def invoke(self, input_data: Dict[str, Any]) -> Dict[str, Any]:
        """调用 LangGraph 图

        支持两种输入格式：
        1. 简化格式: {"input": "hello"} - 自动转换为 messages
        2. 原生格式: {"messages": [...]} 或自定义 State - 直接透传
        """
        await self.prepare_runtime_capabilities()
        payload = dict(input_data)
        force_graph_invoke = bool(payload.pop("_ksadk_force_graph_invoke", False))
        if not force_graph_invoke and hasattr(self._agent, "astream_events"):
            return await self._invoke_from_stream_events(payload)

        session_id = payload.pop("session_id", None) or str(uuid.uuid4())[:8]
        is_resume = payload.pop("resume", False)
        is_checkpoint_resume = bool(payload.pop("checkpoint_resume", False))
        resume_payload_provided = bool(payload.pop("resume_payload_provided", False))
        resume_interrupt_id = str(payload.pop("resume_interrupt_id", "") or "")
        resume_value = payload.get("input")
        checkpoint_ref = self._extract_langgraph_checkpoint_ref(payload)
        history = payload.pop("history", [])
        native_context = self.build_native_context(
            payload.get("platform_context"),
            context_schema=getattr(self._agent, "context_schema", None),
        )
        config, root_interrupt, child_interrupt_ids = await self._graph_execution_config(
            session_id, checkpoint_ref if is_checkpoint_resume else None
        )

        # 判断输入格式 / resume
        if is_checkpoint_resume:
            state = resume_value
        elif is_resume:
            # ``Command(resume=...)`` is delivered to the graph's suspended
            # interrupt. A custom prepare-state hook is for new user input;
            # applying it here can rewrite an approval decision into ordinary
            # graph state and turn an approved HITL action into a rejection.
            from ksadk.runners._langgraph_interactions import resolve_form_resume

            state = await resolve_form_resume(self, config, resume_value, session_id)
        else:
            state = await self._prepare_new_turn_state(payload, session_id, history, config=config)

        if not is_resume and not is_checkpoint_resume:
            state = await fresh_memory_input(self._agent, config, state)

        try:
            if is_checkpoint_resume:
                result = await self._invoke_graph(
                    self._checkpoint_resume_input(
                        state,
                        payload_provided=resume_payload_provided,
                        interrupt_id=resume_interrupt_id,
                        child_interrupt_ids=child_interrupt_ids,
                    ),
                    config=config,
                    context=native_context,
                )
            elif is_resume:
                result = await self._invoke_graph(
                    Command(resume=state),
                    config=config,
                    context=native_context,
                )
            else:
                result = await self._invoke_graph(
                    state,
                    config=config,
                    context=native_context,
                )

            output = {
                "output": self._extract_output(result), "raw": result,
                **skill_eval_response_fields(result),
            }
            if timing := extract_timing(result):
                output["timing"] = timing
            usage = self._extract_usage(result)
            if usage:
                output["usage"] = usage
            last_usage = self._extract_last_usage(result)
            if last_usage:
                output.setdefault("metadata", {})["last_usage"] = last_usage
            # A resume config names the historical input checkpoint. Read the
            # newly committed state in the same thread/namespace after execution.
            metadata = await self._latest_checkpoint_metadata(
                self._latest_checkpoint_config(config, root_interrupt)
            )
            if metadata:
                output["metadata"] = {**(output.get("metadata") or {}), **metadata}
            return output

        except Exception as e:
            from ksadk.tunnel.failure import tunnel_failure

            if failure := tunnel_failure(e):
                return {"output": failure.message, "metadata": failure.metadata}
            if "Interrupt" in type(e).__name__:
                state, error = await self._read_graph_state(
                    self._latest_checkpoint_config(config, root_interrupt), include_subgraphs=True
                )
                if state is None:
                    # 图已经抛出 interrupt，但状态读不回来：这里必须显性失败，
                    # 不能返回空 interrupt_info，更不能伪装成正常完成。
                    raise RuntimeError(
                        "graph interrupted but its checkpoint state could not be read"
                    ) from error
                interrupt_info = self._get_interrupt_info(state)
                return {
                    "type": "interrupt",
                    "interrupt_info": interrupt_info,
                    "session_id": session_id,
                    "output": (
                        interrupt_info.get("message", "需要用户确认")
                        if isinstance(interrupt_info, dict)
                        else "需要用户确认"
                    ),
                }
            raise

    def _extract_output(self, result: Any) -> str:
        return extract_output(result)

    async def _read_graph_state(
        self,
        config: Mapping[str, Any],
        *,
        include_subgraphs: bool = False,
    ) -> tuple[Any | None, Exception | None]:
        """统一的图状态读取入口（实现在 `_langgraph_state_reader`，全仓唯一）。"""
        return await read_graph_state(
            self._agent, config, include_subgraphs=include_subgraphs
        )

    def _get_interrupt_info(self, state) -> dict:
        """从 state 中获取 interrupt 信息（含子图嵌套任务）。"""
        return interrupt_info_from_state(state)



    def _filter_tool_tags(self, content: str) -> str:
        """过滤 <tool_call> 标签"""
        if not isinstance(content, str):
            return content
        content = re.sub(r"<tool_call>.*?</tool_call>", "", content, flags=re.DOTALL)
        content = re.sub(r"</?(?:tool_call|arg_key|arg_value)>", "", content)
        return content
