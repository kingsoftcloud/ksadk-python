"""create_runtime_app — 普通 runtime 与 HarnessApp 共用的 app factory (goal-01)。

H2 §4.2:这是三线公共装配入口,替代 `ksadk/server/app.py` 的模块级单例 +
`set_runner` 全局态。纯结构性重构,不动业务逻辑。

设计要点:

- **per-app state**:RuntimeExecutor / RuntimeLaunchContext / detached-stream registry 全部挂在
  `app.state.runtime`(:class:`RuntimeAppState`)上,每个 app 实例一份,普通 app 与
  HarnessApp 互不共享。不再有模块级 ``runner`` / ``_DETACHED_*`` 全局可变态。
- **请求级桥接**:中间件把当前 app 的 state 写入 :data:`current_state` 的
  contextvar,handler 内既有辅助函数经 :func:`get_state` 取 state,从而**不必逐个
  改写约 30 个 handler 的签名**。后台 detached task 脱离请求上下文,在创建时
  从 state 捕获 registry(见 ``_detached_streaming_response``)。
- **route group 化**:路由按域拆成 APIRouter,factory 按 ``config.route_groups``
  可插拔装配;数据面 group 进 HarnessApp,控制面(cancel/resume/builder/debug)
  不进。
- **薄兼容壳**:`ksadk/server/app.py` 仍以 ``app`` / ``set_runner`` 暴露,内部
  改为调用本 factory,老调用方(TestClient / run_server / builders / deploy
  manager)零改动。
"""

from __future__ import annotations

import asyncio
import contextvars
import logging
import os
import sqlite3
from contextlib import contextmanager
from typing import TYPE_CHECKING, Any, Callable, Iterator, Optional

from fastapi import FastAPI

from ksadk.runtime.adapter import RuntimeAdapter, RuntimeLaunchContext
from ksadk.runtime.executor import RuntimeExecutor
from ksadk.sandbox.registry import (
    SandboxRegistry,
    bind_sandbox_registry,
    set_fallback_sandbox_registry,
)
from ksadk.server.persistence_capability import PersistenceCapabilityCoordinator

logger = logging.getLogger(__name__)

if TYPE_CHECKING:
    from ksadk.server.terminal_sessions import TerminalSessionManager


# ---------------------------------------------------------------------------
# route group 注册表(冻结稿 G0.1):数据面 vs 控制面
# ---------------------------------------------------------------------------

#: 数据面 route group —— 可插拔装配进 HarnessApp。
DATA_PLANE_GROUPS: frozenset[str] = frozenset(
    {
        "health_meta",
        "database_access",
        "sessions",
        "sessions_adk_compat",
        "run",
        "openai_compat",
        "workspace",
        "models",
        "feedback",
        "tools",
        "ui_bootstrap",
        "agui",
    }
)

#: 控制面 route group —— 不进入 HarnessApp(H2 §4.2:控制面 action 不进入)。
CONTROL_PLANE_GROUPS: frozenset[str] = frozenset(
    {
        "control",  # cancel / resume / checkpoint-resume-preview
        "builder",
        "debug",
    }
)

#: 全部 group(普通 runtime app 默认装配)。
ALL_GROUPS: frozenset[str] = DATA_PLANE_GROUPS | CONTROL_PLANE_GROUPS


class StreamRegistry:
    """per-app detached SSE stream + resume-key 状态。

    替代 `app.py` 曾经的模块级 ``_DETACHED_STREAMS`` / ``_DETACHED_STREAMS_BY_INVOCATION``
    / ``_DETACHED_RESUME_KEYS_BY_INVOCATION`` / ``_ACTIVE_DETACHED_RESUME_INVOCATION_BY_KEY``。
    生命周期绑定所属 app(lifespan 清理)。SSE/cancel 行为与旧模块级实现逐点一致。
    """

    def __init__(self) -> None:
        self.streams: set[asyncio.Task[Any]] = set()
        self.streams_by_invocation: dict[str, Any] = {}
        self.resume_keys_by_invocation: dict[str, tuple[str, str]] = {}
        self.active_resume_invocation_by_key: dict[tuple[str, str], str] = {}
        self.resume_key_lock = asyncio.Lock()

    def clear(self) -> None:
        self.streams.clear()
        self.streams_by_invocation.clear()
        self.resume_keys_by_invocation.clear()
        self.active_resume_invocation_by_key.clear()


class RuntimeAppState:
    """per-app 运行时状态及其拥有的可清理资源。"""

    def __init__(
        self,
        *,
        executor: RuntimeExecutor | None = None,
        launch_context: RuntimeLaunchContext | None = None,
        session_service_provider: Callable[[], Any] | None = None,
        session_backend_provider: Callable[[], dict[str, Any]] | None = None,
    ) -> None:
        self.app: Optional[FastAPI] = None
        self.executor = executor
        self.launch_context = launch_context
        self.stream_registry = StreamRegistry()
        self.sandbox_registry = SandboxRegistry()
        self.session_service: Any = None
        self._owns_session_service = True
        self._session_services_by_loop: dict[asyncio.AbstractEventLoop, Any] = {}
        self._sync_session_service: Any = None
        # The legacy ``server.app`` facade exposes monkeypatchable providers.
        # New factory callers leave these unset and get per-app owned services.
        self._session_service_provider = session_service_provider
        self._session_backend_provider = session_backend_provider
        # app.py 在装配 terminal routes 时创建，避免 factory 反向依赖 server。
        self.terminal_manager: Optional[TerminalSessionManager] = None
        # A2A 装配产物(config.a2a.enabled 时由 _wire_a2a_if_enabled 写入)。
        self.a2a_server: Any = None
        self.a2a_bootstrap: Any = None
        # AG-UI endpoint 及其 app-owned RuntimeAdapter handle registry。
        self.agui_agent: Any = None
        self.agui_config: Any = None
        self.local_interactions: Any = None
        self.persistence_capability = PersistenceCapabilityCoordinator()

    def resolve_session_service(self) -> Any:
        """Return this app's session service for the current execution loop."""
        if self.session_service is not None:
            return self.session_service
        if self._session_service_provider is not None:
            return self._session_service_provider()

        from ksadk.sessions import create_session_service

        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            if self._sync_session_service is None:
                self._sync_session_service = create_session_service()
            return self._sync_session_service

        service = self._session_services_by_loop.get(loop)
        if service is None:
            service = create_session_service()
            self._session_services_by_loop[loop] = service
        return service

    def session_services(self) -> list[Any]:
        """Return all unique services owned by this app for shutdown."""
        candidates = [
            self.session_service if self._owns_session_service else None,
            self._sync_session_service,
            *self._session_services_by_loop.values(),
        ]
        services: list[Any] = []
        for service in candidates:
            if service is not None and all(service is not item for item in services):
                services.append(service)
        return services

    def describe_session_backend(self) -> dict[str, Any]:
        if (
            self.app is not None
            and getattr(self.app.state, "agent_kernel_runtime", None) is not None
        ):
            from ksadk.sessions import describe_session_backend
            from ksadk.sessions.persistence import session_service_storage_target
            from ksadk.sessions.resilient import ResilientSessionService

            service = self.resolve_session_service()
            target = session_service_storage_target(service)
            declared = dict(self._session_backend_provider()) if self._session_backend_provider else {}
            storage_keys = {
                "Backend", "Shared", "ProductionSafe", "ContinuityDefault", "FailureMode",
                "FallbackBackend", "Path", "Dsn", "Namespace", "TenantId", "WorkspaceId",
            }
            declared = {key: value for key, value in declared.items() if key not in storage_keys}
            actual = (
                dict(describe_session_backend(backend=target.backend))
                if target.backend in {"postgres", "local", "memory"}
                else {
                    "Backend": "none", "Shared": False, "ProductionSafe": False,
                    "ContinuityDefault": "local_only",
                }
            )
            if target.backend == "postgres":
                if isinstance(service, ResilientSessionService):
                    actual.update(FailureMode="fail_open", FallbackBackend="memory")
                else:
                    actual["FailureMode"] = "fail_closed"
                    actual.pop("FallbackBackend", None)
            return {**declared, **actual}
        if self._session_backend_provider is not None:
            return dict(self._session_backend_provider())
        from ksadk.sessions import describe_session_backend

        return dict(describe_session_backend())


class RuntimeAppConfig:
    """create_runtime_app 的装配配置。

    - ``runtime_executor``:统一 Runtime 生命周期入口。
    - ``launch_context``:当前 Runtime 与项目的不可变启动上下文。
    - ``runtime_type``:runtime 类型标识(普通 / harness / codex ...)。
    - ``route_groups``:要装配的 route group 集合;默认 :data:`ALL_GROUPS`,
      HarnessApp 传 :data:`DATA_PLANE_GROUPS`。
    """

    def __init__(
        self,
        *,
        runtime_type: str = "local",
        route_groups: Optional[set[str]] = None,
        a2a: Optional[Any] = None,
        a2a_runtime_adapter: RuntimeAdapter | None = None,
        agui: Optional[Any] = None,
        runtime_executor: RuntimeExecutor | None = None,
        launch_context: RuntimeLaunchContext | None = None,
        kernel_adapter_provider: Callable[[], RuntimeAdapter] | None = None,
        session_service_provider: Callable[[], Any] | None = None,
        session_backend_provider: Callable[[], dict[str, Any]] | None = None,
        teams_host_factory: Any | None = None,
        a2ui_catalog_registry: Any | None = None,
        local_mcp_oauth: bool = False,
        auto_tracing: bool = True,
    ) -> None:
        self.runtime_type = runtime_type
        self.route_groups: set[str] = (
            set(route_groups) if route_groups is not None else set(ALL_GROUPS)
        )
        # A2A 协议装配配置(``ksadk.a2a.routes.A2AConfig``);enabled 时 factory 装配
        # A2A 数据面端点(契约 §8)。用 Any 避免本模块硬依赖可选的 a2a-sdk。
        self.a2a = a2a
        self.a2a_runtime_adapter = a2a_runtime_adapter
        self.agui = agui
        self.runtime_executor = runtime_executor
        self.launch_context = launch_context
        # 特殊 runtime 可显式提供 worker/recovery 的 adapter；常规部署从
        # runtime_executor 的同一 registry 派生，见 _kernel_adapter_provider。
        self.kernel_adapter_provider = kernel_adapter_provider
        self.session_service_provider = session_service_provider
        self.session_backend_provider = session_backend_provider
        self.teams_host_factory = teams_host_factory
        self.a2ui_catalog_registry = a2ui_catalog_registry
        # Composition-only switch. Never populated from Agent YAML or env.
        self.local_mcp_oauth = local_mcp_oauth
        # Composition-only opt-out for callers such as `ksadk run --no-trace`.
        self.auto_tracing = auto_tracing


# ---------------------------------------------------------------------------
# 请求级 state 桥接
# ---------------------------------------------------------------------------

_current_state: contextvars.ContextVar[Optional[RuntimeAppState]] = contextvars.ContextVar(
    "ksadk_runtime_app_state", default=None
)

# 非请求上下文(直接调用内部 helper 的测试 / run_server 启动前)的兜底 state。
# 由 app.py 在 factory 建 app 后指向 ``app.state.runtime``。
_fallback_state: RuntimeAppState = RuntimeAppState()


def set_fallback_state(state: RuntimeAppState) -> None:
    """把兜底 state 指向某个 app 的 state(兼容壳用)。"""
    global _fallback_state
    _fallback_state = state
    set_fallback_sandbox_registry(state.sandbox_registry)


def get_state() -> RuntimeAppState:
    """取当前请求对应的 app state;非请求上下文退回兜底 state。"""
    state = _current_state.get()
    return state if state is not None else _fallback_state


def get_runtime_execution() -> tuple[RuntimeExecutor, RuntimeLaunchContext]:
    """Resolve the current app's canonical runtime execution dependencies."""

    from fastapi import HTTPException

    state = get_state()
    if state.executor is None or state.launch_context is None:
        raise HTTPException(status_code=500, detail="RuntimeExecutor 未初始化")
    return state.executor, state.launch_context


@contextmanager
def bind_runtime_state(state: RuntimeAppState) -> Iterator[None]:
    """Bind one app state for non-HTTP scopes such as WebSockets."""
    token = _current_state.set(state)
    try:
        with bind_sandbox_registry(state.sandbox_registry):
            yield
    finally:
        _current_state.reset(token)


# ---------------------------------------------------------------------------
# factory
# ---------------------------------------------------------------------------

# configure 回调签名:由 app.py 提供,负责把各 domain router 挂到 app 上。
ConfigureApp = Callable[[FastAPI, RuntimeAppState, set[str]], None]


async def shutdown_runtime_resources(state: RuntimeAppState) -> None:
    """Close only resources owned by one runtime app."""
    manager = state.terminal_manager
    if manager is not None:
        try:
            await manager.close()
        except Exception:
            logger.exception("failed to close terminal sessions on shutdown")

    registry = state.stream_registry
    pending_streams = list(registry.streams)
    for task in pending_streams:
        task.cancel()
    if pending_streams:
        await asyncio.gather(*pending_streams, return_exceptions=True)
    registry.clear()

    await state.persistence_capability.aclose()

    if state.executor is not None:
        try:
            await state.executor.close_all()
        except Exception:
            logger.exception("failed to close runtime adapters on shutdown")

    if state.local_interactions is not None:
        await state.local_interactions.close()

    for service in state.session_services():
        close = getattr(service, "aclose", None)
        if callable(close):
            try:
                await close()
            except Exception:
                logger.exception("failed to close app session service on shutdown")

    try:
        state.sandbox_registry.close()
    except Exception:
        logger.exception("failed to clear sandbox registry on shutdown")


def _is_agent_execution_path(path: str, method: str) -> bool:
    """是否 agent 执行类请求(需要 root span 兜底,让 tool 内 outbound 挂到该 trace)。

    session 管理(GetAgentUiBootstrap/ListSessionMessages 等轮询)与 UI/health 不建 span。
    """
    m = (method or "").upper()
    p = (path or "").strip()
    if m == "POST" and p in {
        "/v1/responses",
        "/v1/chat/completions",
        "/run",
        "/run_sse",
        "/agentengine/api/v1/RunAgent",
    }:
        return True
    if m == "GET" and p in {"/agentengine/api/v1/SubscribeRunEvents"}:
        return True
    return False


def _setup_runtime_tracing() -> None:
    """Initialize configured OTLP tracing before composing a Runtime app.

    Unconfigured processes and application-owned providers stay untouched.
    The existing setup function serializes initialization and owns exporters.
    """
    if os.getenv("OTEL_SDK_DISABLED", "").strip().lower() == "true":
        return
    if not any(os.getenv(name, "").strip() for name in (
        "OTEL_EXPORTER_OTLP_ENDPOINT", "OTEL_EXPORTER_OTLP_TRACES_ENDPOINT",
        "CLOUD_MONITOR_OTLP_ENDPOINT", "CLOUD_MONITOR_OTLP_TRACES_ENDPOINT",
        "CLOUD_MONITOR_OTLP_HEADERS", "CLOUD_MONITOR_OTLP_TRACES_HEADERS",
        "CLOUD_MONITOR_APP_KEY",
    )):
        return
    try:
        from opentelemetry import trace

        # Includes explicit SDK setup, routed tracing and OTel auto-instrumentation.
        # Do not replace a user's provider or attach a second static exporter.
        if not isinstance(trace.get_tracer_provider(), trace.ProxyTracerProvider):
            return
        from ksadk.tracing import setup_tracing

        setup_tracing()
    except Exception:
        logger.warning("Runtime tracing initialization failed; continuing without automatic tracing", exc_info=True)


def create_runtime_app(
    config: RuntimeAppConfig,
    configure: Optional[ConfigureApp] = None,
) -> FastAPI:
    """装配一个 runtime app。

    参数:
        config: :class:`RuntimeAppConfig`(executor / launch_context / route_groups)。
        configure: 路由装配回调 ``configure(app, state, route_groups)``;由
            ``ksadk/server/app.py`` 提供,负责按 group 把 domain router include 进 app。
            factory 自身只负责 FastAPI 实例、state、中间件、lifespan、异常处理器,
            不 import 全局 ``base_app`` 再过滤复制路由(H2 禁止)。
    """
    from contextlib import asynccontextmanager
    from typing import AsyncIterator

    from fastapi.middleware.cors import CORSMiddleware
    from fastapi.responses import Response

    from ksadk.tunnel.runtime import DeferredTunnel, configure_app_tunnel

    if config.auto_tracing:
        _setup_runtime_tracing()

    config, tunnel_binding = configure_app_tunnel(config)

    if config.a2ui_catalog_registry is not None:
        from ksadk.a2ui.registry import A2uiCatalogRegistry

        if not isinstance(config.a2ui_catalog_registry, A2uiCatalogRegistry):
            raise TypeError("a2ui_catalog_registry must be an A2uiCatalogRegistry")
        if config.runtime_executor is not None:
            config.runtime_executor.configure_a2ui_catalog_registry(config.a2ui_catalog_registry)
        configure_catalogs = getattr(config.a2a_runtime_adapter, "configure_a2ui_catalog_registry", None)
        if callable(configure_catalogs):
            configure_catalogs(config.a2ui_catalog_registry)
    state = RuntimeAppState(
        executor=config.runtime_executor,
        launch_context=config.launch_context,
        session_service_provider=config.session_service_provider,
        session_backend_provider=config.session_backend_provider,
    )
    from ksadk.kernel.teams_runtime_bootstrap import CloudTeamsRuntimeHost

    teams_host = config.teams_host_factory or CloudTeamsRuntimeHost.from_env()

    @asynccontextmanager
    async def _lifespan(app: FastAPI) -> AsyncIterator[None]:
        # 生产 kernel 的 composition root 必须启动 worker/lease/recovery，
        # 不能只注册一个可接收命令、却永远不会消费的 ingress kernel。
        from ksadk.kernel import ingress as _kernel_ingress
        from ksadk.kernel.bootstrap import (
            bootstrap_agent_kernel_runtime_from_env,
            clear_agent_kernel_runtime,
        )
        from ksadk.runtime.factory import kernel_start_request_defaults

        if tunnel_binding is not None:
            await tunnel_binding.start()

        adapter_provider = _kernel_adapter_provider(config)
        from ksadk.kernel.session_storage import postgres_kernel_enabled
        if teams_host is not None:
            adapter_provider = teams_host.wrap_adapter_provider(adapter_provider)
        request_defaults = (
            kernel_start_request_defaults(config.launch_context)
            if config.launch_context is not None
            else {}
        )
        try:
            kernel_runtime = await bootstrap_agent_kernel_runtime_from_env(
                adapter_provider=adapter_provider,
                runtime_executor=config.runtime_executor,
                launch_context=config.launch_context,
                start_request_defaults=request_defaults,
                session_service=(
                    None if postgres_kernel_enabled()
                    and config.session_service_provider is None
                    else state.resolve_session_service()
                ),
                session_service_explicit=config.session_service_provider is not None,
                storage_owner=state,
                **({"before_start": teams_host.before_start} if teams_host is not None else {}),
            )
        except BaseException:
            if tunnel_binding is not None:
                await tunnel_binding.close()
            if teams_host is not None:
                await teams_host.close()
                _kernel_ingress.set_teams_ingress_gate(None)
            await shutdown_runtime_resources(state)
            if config.a2a_runtime_adapter is not None:
                close_app_resources = getattr(config.a2a_runtime_adapter, "close_app_resources", None)
                if callable(close_app_resources):
                    await close_app_resources()
            raise
        app.state.agent_kernel_runtime = kernel_runtime
        if teams_host is not None and kernel_runtime is None:
            await teams_host.close()
            raise RuntimeError("Teams Host requires an enabled durable Kernel")
        if kernel_runtime is not None:
            if kernel_runtime.worker._mcp_authorization is not None:
                from ksadk.mcp_runtime.oauth.kernel import install_routes
                install_routes(app, kernel_runtime.worker._mcp_authorization)
            # Kernel canonical events are the replay authority for the normal
            # Session APIs as well.  In memory/ephemeral mode bootstrap reuses
            # the app-owned service above; in PostgreSQL mode it owns the
            # durable service and the HTTP routes must adopt that exact one.
            # Keeping two services made foreground SSE look correct while a
            # later ListSessionEvents call returned an empty history forever.
            kernel_session_service = kernel_runtime.config.session_service
            if kernel_session_service is None:  # pragma: no cover - defensive
                raise RuntimeError("agent kernel runtime has no Session service")
            state.session_service = kernel_session_service
            if getattr(kernel_runtime.config, "session_storage_target", None) is not None:
                state._owns_session_service = False  # owned by Kernel or its caller
            state.persistence_capability.invalidate()
        try:
            if state.a2a_bootstrap is not None:
                await state.a2a_bootstrap.start()
            yield
        finally:
            if tunnel_binding is not None:
                await tunnel_binding.close()
            if state.a2a_bootstrap is not None:
                await state.a2a_bootstrap.stop()
            if state.local_interactions is not None:
                await state.local_interactions.stop()
            if kernel_runtime is not None:
                await kernel_runtime.close()
            if teams_host is not None:
                await teams_host.close()
                _kernel_ingress.set_teams_ingress_gate(None)
            clear_agent_kernel_runtime()
            _kernel_ingress.clear_agent_kernel()
            await shutdown_runtime_resources(state)
            if config.a2a_runtime_adapter is not None:
                close_app_resources = getattr(config.a2a_runtime_adapter, "close_app_resources", None)
                if callable(close_app_resources):
                    await close_app_resources()

    app = FastAPI(
        title="ADK Core API",
        description="Agent Development Kit HTTP API",
        version="1.0.0",
        lifespan=_lifespan,
    )
    state.app = app
    app.state.runtime = state
    if tunnel_binding is not None:
        from ksadk.tunnel.server import mount_tunnel

        if isinstance(tunnel_binding, DeferredTunnel):
            from ksadk.tunnel.server import install_connector_fallback

            install_connector_fallback(app, tunnel_binding)
        else:
            mount_tunnel(app, policies=[tunnel_binding.policy], registry=tunnel_binding.registry)
    if teams_host is not None:
        from ksadk.kernel.teams_host_http import create_teams_host_router

        app.include_router(create_teams_host_router(teams_host.resolve_host))
        app.state.teams_host = teams_host

    # 中间件:把当前 app 的 state 写入请求级 contextvar(handler 经 get_state() 取)。
    @app.middleware("http")
    async def _runtime_state_bridge(request, call_next):
        from ksadk.server.routes.dependencies import bind_session_service

        with (
            bind_runtime_state(state),
            bind_session_service(
                state.resolve_session_service(),
                backend=state.describe_session_backend(),
            ),
        ):
            # 提取 inbound OTel trace context(traceparent);无有效 inbound 时建一个
            # 覆盖整个请求的 root server span,让 langchain/openinference 的 agent span 与
            # tool 内 outbound(A2A)调用都挂到这条 trace 上(openinference 只在 LLM 调用
            # 期间建 span,tool 执行时其 span 已 detach,需一个贯穿 span 兜底)。
            # 只对 agent 执行类路径建 root span;session/UI 管理路径(GetAgentUiBootstrap/
            # ListSessionMessages 等轮询)不建,避免一次问答产生一堆独立 trace。
            try:
                from opentelemetry import context as _otel_ctx
                from opentelemetry import propagate
                from opentelemetry import trace as _otel_trace

                _carrier = dict(request.headers)
                _parent = propagate.extract(_carrier)
                _parent_span_ctx = _otel_trace.get_current_span(_parent).get_span_context()
            except Exception:
                logger.exception("failed to initialize request tracing; continuing without OTel")
                response = await call_next(request)
            else:
                if _parent_span_ctx.is_valid:
                    try:
                        _token = _otel_ctx.attach(_parent)
                    except Exception:
                        logger.exception(
                            "failed to attach inbound trace context; continuing without OTel"
                        )
                        response = await call_next(request)
                    else:
                        try:
                            response = await call_next(request)
                        finally:
                            try:
                                _otel_ctx.detach(_token)
                            except Exception:
                                logger.exception("failed to detach inbound trace context")
                elif _is_agent_execution_path(request.url.path, request.method):
                    try:
                        _tracer = _otel_trace.get_tracer("ksadk.server")
                        _span_scope = _tracer.start_as_current_span(
                            f"{request.method} {request.url.path}"
                        )
                        _span_scope.__enter__()
                    except Exception:
                        logger.exception(
                            "failed to start request span; continuing without OTel"
                        )
                        response = await call_next(request)
                    else:
                        try:
                            response = await call_next(request)
                        except BaseException as exc:
                            try:
                                _span_scope.__exit__(type(exc), exc, exc.__traceback__)
                            except Exception:
                                logger.exception("failed to close request span after handler error")
                            raise
                        else:
                            try:
                                _span_scope.__exit__(None, None, None)
                            except Exception:
                                logger.exception("failed to close request span")
                else:
                    response = await call_next(request)
            path = request.url.path
            if path == "/" or path.endswith(".html"):
                response.headers["Cache-Control"] = "no-cache, no-store, must-revalidate"
                response.headers["Pragma"] = "no-cache"
                response.headers["Expires"] = "0"
            return response

    from ksadk.server.history_deadline import HistoryDeadlineMiddleware

    app.add_middleware(HistoryDeadlineMiddleware)

    # CORS(与旧 app 一致,默认对 ADK 工具放开)。
    app.add_middleware(
        CORSMiddleware,
        allow_origins=["*"],
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )

    # 异常处理器(与旧 app 一致)。
    import json as _json

    from ksadk.sessions.errors import SessionBackendUnavailable

    @app.exception_handler(SessionBackendUnavailable)
    async def session_backend_unavailable_handler(_request, exc: SessionBackendUnavailable):
        return Response(
            content=_json.dumps(
                {"Code": 503, "Message": str(exc), "Data": None,
                 "ReasonCode": "SESSION_BACKEND_UNAVAILABLE",
                 "detail": {"code": "session_backend_unavailable", "message": str(exc)}},
                ensure_ascii=False,
            ),
            status_code=503,
            media_type="application/json",
        )

    from ksadk.sessions.errors import (
        CheckpointLookupTimeout,
        HistoryProjectionBudgetExceeded,
        HistoryReloadRequired,
    )

    @app.exception_handler(CheckpointLookupTimeout)
    async def checkpoint_lookup_timeout_handler(_request, exc: CheckpointLookupTimeout):
        return Response(
            content=_json.dumps({"Code": 504, "Message": str(exc), "Data": None,
                                 "ReasonCode": "CHECKPOINT_LOOKUP_TIMEOUT"}),
            status_code=504, media_type="application/json",
        )

    @app.exception_handler(HistoryProjectionBudgetExceeded)
    async def history_projection_budget_handler(_request, exc: HistoryProjectionBudgetExceeded):
        return Response(
            content=_json.dumps({"Code": 422, "Message": str(exc), "Data": None,
                                 "ReasonCode": "HISTORY_PROJECTION_BUDGET_EXCEEDED"}),
            status_code=422, media_type="application/json",
        )

    @app.exception_handler(HistoryReloadRequired)
    async def history_reload_handler(_request, exc: HistoryReloadRequired):
        return Response(
            content=_json.dumps({"Code": 409, "Message": str(exc), "Data": None,
                                 "ReasonCode": "HISTORY_RELOAD_REQUIRED"}),
            status_code=409, media_type="application/json",
        )

    # PostgreSQL replies to these cases, so resilience must not turn them into
    # independent live writes. Expose explicit HTTP classifications instead.
    try:
        import asyncpg
    except ImportError:  # local-only SDK installation
        pass
    else:
        @app.exception_handler(asyncpg.QueryCanceledError)
        async def postgres_statement_timeout_handler(_request, _exc):
            return Response(
                content=_json.dumps({"Code": 504, "Message": "Database statement timed out",
                                     "Data": None, "ReasonCode": "DATABASE_STATEMENT_TIMEOUT"}),
                status_code=504, media_type="application/json",
            )

        @app.exception_handler(asyncpg.LockNotAvailableError)
        async def postgres_lock_timeout_handler(_request, _exc):
            return Response(
                content=_json.dumps({"Code": 503, "Message": "Database lock unavailable",
                                     "Data": None, "ReasonCode": "DATABASE_LOCK_TIMEOUT"}),
                status_code=503, media_type="application/json",
            )

        @app.exception_handler(asyncpg.UniqueViolationError)
        async def postgres_unique_handler(_request, _exc):
            return Response(
                content=_json.dumps({"Code": 409, "Message": "Conflicting database record",
                                     "Data": None, "ReasonCode": "DATABASE_CONFLICT"}),
                status_code=409, media_type="application/json",
            )

        @app.exception_handler(asyncpg.CheckViolationError)
        async def postgres_check_handler(_request, _exc):
            return Response(
                content=_json.dumps({"Code": 422, "Message": "Database constraint rejected request",
                                     "Data": None, "ReasonCode": "DATABASE_CONSTRAINT"}),
                status_code=422, media_type="application/json",
            )

    # A2A 端点须在 configure 之前装配:health_meta 含 GET catch-all ``/{requested_path:path}``,
    # 若 A2A 后挂,A2A 的 GET 路由(agent-card / tasks/{id})会被 catch-all 遮蔽成 404。
    _wire_a2a_if_enabled(app, state, config)
    _wire_agui_if_enabled(app, state, config)

    if configure is not None:
        configure(app, state, set(config.route_groups))

    return app


def _kernel_adapter_provider(
    config: RuntimeAppConfig,
) -> Callable[[], RuntimeAdapter] | None:
    """Return the adapter source used by the durable kernel runtime.

    Hosted startup deliberately fails when neither a provider nor a Runtime
    launch context is available. It must never construct an unrelated local
    adapter merely to make the ingress look healthy.
    """

    if config.kernel_adapter_provider is not None:
        def configured_adapter():
            adapter = config.kernel_adapter_provider()
            configure = getattr(adapter, "configure_a2ui_catalog_registry", None)
            if config.a2ui_catalog_registry is not None and callable(configure):
                configure(config.a2ui_catalog_registry)
            return adapter
        return configured_adapter
    if config.a2a_runtime_adapter is not None:
        adopt_app_lifetime = getattr(config.a2a_runtime_adapter, "adopt_app_lifetime", None)
        if callable(adopt_app_lifetime):
            adopt_app_lifetime()
        return lambda: config.a2a_runtime_adapter
    if config.runtime_executor is not None and config.launch_context is not None:
        return lambda: config.runtime_executor.create_adapter(config.launch_context)
    return None


def _wire_a2a_if_enabled(app: FastAPI, state: RuntimeAppState, config: RuntimeAppConfig) -> None:
    """Mount A2A with an explicitly injected RuntimeAdapter.

    The server composition root never resolves or wraps a Runner.  Framework
    internals may still use one behind their adapter factory, but A2A only sees
    the frozen RuntimeAdapter contract.
    """
    a2a_cfg = config.a2a
    if a2a_cfg is None:
        return
    from ksadk.managed_a2a_card import ManagedA2ACardMount

    if isinstance(a2a_cfg, ManagedA2ACardMount):
        a2a_cfg.mount(app)
        state.a2a_bootstrap = a2a_cfg
        logger.info(
            "managed A2A discovery card mounted(agent_name=%s base_url=%s)",
            a2a_cfg.config.agent_name,
            a2a_cfg.config.base_url,
        )
        return
    from ksadk.a2a.bootstrap import AgentEngineA2ABootstrap

    adapter = config.a2a_runtime_adapter
    if adapter is None:
        raise ValueError("A2A requires an explicitly injected RuntimeAdapter")
    runtime_type = adapter.runtime.runtime_type or config.runtime_type

    if isinstance(a2a_cfg, AgentEngineA2ABootstrap):
        if config.runtime_executor is not None:
            config.runtime_executor.configure_managed_a2a(a2a_cfg)
        configure_adapter = getattr(adapter, "configure_managed_a2a", None)
        if callable(configure_adapter):
            configure_adapter(a2a_cfg)
        server = a2a_cfg.mount(
            app,
            runtime_adapter=adapter,
            runtime_type=runtime_type,
        )
        state.a2a_bootstrap = a2a_cfg
        state.a2a_server = server
        logger.info(
            "managed A2A Runtime mounted(agent=%s inbound_enabled=%s)",
            a2a_cfg.runtime_metadata.agent_id,
            a2a_cfg.inbound_enabled,
        )
        return
    if not getattr(a2a_cfg, "enabled", False):
        return
    from ksadk.a2a.routes import add_a2a_protocol_routes
    from ksadk.a2a.task_adapter import A2ARuntimeTaskAdapter

    task_adapter = A2ARuntimeTaskAdapter(adapter, runtime_type=runtime_type)
    server = add_a2a_protocol_routes(app, a2a_cfg, task_adapter=task_adapter)
    state.a2a_server = server
    logger.info("A2A 协议端点已装配进 runtime app(agent=%s)", a2a_cfg.agent_name)


def _wire_agui_if_enabled(app: FastAPI, state: RuntimeAppState, config: RuntimeAppConfig) -> None:
    """Mount the optional official AG-UI endpoint before the static catch-all."""
    agui_cfg = config.agui
    from ksadk.agui.config import hosted_agui_requested
    if not hosted_agui_requested(getattr(agui_cfg, "runtime_type", "")):
        return
    if (os.getenv("AGENT_RUNTIME_ID") and getattr(agui_cfg, "runtime_type", None) == "langgraph"
            and "agui" in config.route_groups):
        from ksadk.agui.config import agui_dependency_errors
        if agui_dependency_errors():
            from fastapi.responses import JSONResponse

            @app.post(agui_cfg.path, include_in_schema=False)
            async def agui_dependency_missing():
                return JSONResponse({"detail": "AGUI_DEPENDENCY_MISSING: install ksadk[agui] in the deployed artifact"}, status_code=503)
            return
    if (
        agui_cfg is None
        or not getattr(agui_cfg, "enabled", False)
        or "agui" not in config.route_groups
    ):
        return

    from ksadk.agui.config import require_agui_dependencies

    require_agui_dependencies()

    from ksadk.agui.routes import add_ksadk_agui_endpoint
    from ksadk.events.store import RuntimeEventStore
    from ksadk.server.routes import dependencies as route_dependencies

    if state.executor is None or state.launch_context is None:
        raise ValueError("AG-UI requires RuntimeExecutor and RuntimeLaunchContext")

    class _AutoSessionRuntimeEventStore:
        """Create a session on first AG-UI event when HttpAgent starts fresh."""

        def __init__(self, service: Any) -> None:
            self._service = service
            self._store = RuntimeEventStore(service)

        async def _ensure_session(self, session_id: str, event: Any) -> None:
            meta = event.source.metadata
            asserted_agent = str(meta.get("agent_id") or "").strip()
            asserted_user = str(meta.get("user_id") or "").strip()
            agent_id = asserted_agent or "agent"
            user_id = asserted_user or "user"
            authority = getattr(self._service, "canonical_event_service", self._service)
            header = getattr(self._service, "get_session_header", None)
            if not callable(header):
                header = self._service.get_session_metadata
            existing = await header(session_id)
            if existing is None:
                try:
                    ensure = getattr(self._service, "ensure_canonical_session_header", None)
                    if not callable(ensure):
                        ensure = getattr(authority, "ensure_session_header", None)
                    existing = (await ensure(agent_id, user_id, session_id)
                                if callable(ensure) else
                                await authority.create_session(agent_id, user_id, session_id))
                except Exception as exc:
                    if not (getattr(exc, "sqlite_errorcode", None) in
                            {sqlite3.SQLITE_CONSTRAINT_UNIQUE, sqlite3.SQLITE_CONSTRAINT_PRIMARYKEY}
                            or getattr(exc, "sqlstate", None) == "23505"):
                        raise
                    existing = await header(session_id)
                    if existing is None:
                        raise
            if ((asserted_agent and existing.agent_id != asserted_agent)
                    or (asserted_user and existing.user_id != asserted_user)):
                raise ValueError("AG-UI session id belongs to a different agent or user")
            # Canonical events are persisted by the durable authority even when
            # the session service has a dirty process-local fallback session.
            degraded = getattr(self._service, "persistence_degraded", None)
            if authority is not self._service and callable(degraded) and degraded(session_id):
                authority_header = getattr(authority, "get_session_header", None)
                if not callable(authority_header):
                    authority_header = authority.get_session_metadata
                durable = await authority_header(session_id)
                if durable is None:
                    from ksadk.sessions.errors import SessionBackendUnavailable

                    raise SessionBackendUnavailable(
                        "Canonical AG-UI session is unavailable in durable storage"
                    )
                if ((asserted_agent and durable.agent_id != asserted_agent)
                        or (asserted_user and durable.user_id != asserted_user)):
                    raise ValueError("AG-UI session id belongs to a different agent or user")

        async def append_one(self, session_id: str, event: Any) -> Any:
            await self._ensure_session(session_id, event)
            return await self._store.append_one(session_id, event)

        async def reserve_once(self, event: Any) -> Any:
            session_id = str(event.source.metadata.get("session_id") or "")
            await self._ensure_session(session_id, event)
            return await self._store.persist_one(session_id, event)

        async def list(self, session_id: str, **kwargs: Any) -> Any:
            return await self._store.list(session_id, **kwargs)

    if getattr(agui_cfg, "auto_local_interactions", True) and "control" in config.route_groups:
        from ksadk.kernel.local_interactions import LocalInteractionRuntime

        state.local_interactions = LocalInteractionRuntime(
            provider=(
                _kernel_adapter_provider(config)
                if config.kernel_adapter_provider is not None or config.a2a_runtime_adapter is not None
                else lambda: state.executor.capability_adapter(state.launch_context)
            ), launch_context=state.launch_context,
            # Startup/recovery may run outside an HTTP request, or while a
            # different app is bound. This runtime owns this app's storage.
            session_service=state.resolve_session_service,
            agent_name=agui_cfg.agent_name,
            on_ready=state.persistence_capability.invalidate,
            adapter_owned=(config.kernel_adapter_provider is not None
                           and config.a2a_runtime_adapter is None),
        )
        # Local OAuth is an app-owned optional module. Platform bootstrap never
        # imports it, starts a listener, or reads a developer's local vault.
        launch = state.launch_context
        if (
            config.local_mcp_oauth
            and launch.deployment_mode == "local"
            and launch.runtime_type == "langgraph"
            and not any(os.getenv(key, "").strip() for key in (
                "AGENTENGINE_MANAGED_RUNTIME", "AGENT_CONTROL_JWKS_URL",
                "KSADK_MCP_OAUTH_PROJECTION", "AGENT_RUNTIME_ID",
                "AGENT_KERNEL_ENABLED", "KSADK_AGENT_KERNEL",
            ))
            and os.getenv("AGENT_KERNEL_AUTHORITY_MODE", "local") == "local"
        ):
            from ksadk.mcp_runtime.oauth.local.runtime import LocalOAuthRuntime

            local = state.local_interactions
            local.oauth = LocalOAuthRuntime(local)
            local.oauth.install_routes(app)
    agent = add_ksadk_agui_endpoint(
        app,
        state.executor,
        state.launch_context,
        agui_cfg,
        event_store_factory=lambda: _AutoSessionRuntimeEventStore(
            route_dependencies.resolve_session_service()
        ),
        session_service_factory=route_dependencies.resolve_session_service,
        local_kernel_provider=(state.local_interactions.ensure if state.local_interactions else None),
    )
    state.agui_agent = agent
    state.agui_config = agui_cfg
    logger.info("AG-UI endpoint mounted at %s", agui_cfg.path)


__all__ = [
    "ALL_GROUPS",
    "CONTROL_PLANE_GROUPS",
    "DATA_PLANE_GROUPS",
    "RuntimeAppConfig",
    "RuntimeAppState",
    "bind_runtime_state",
    "StreamRegistry",
    "create_runtime_app",
    "get_runtime_execution",
    "get_state",
    "set_fallback_state",
]
