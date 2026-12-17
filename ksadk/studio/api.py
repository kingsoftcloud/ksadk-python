"""FastAPI application for the loopback-only AgentKit Studio control plane."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import json
import logging
import os
import secrets
import shutil
import subprocess
import sys
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, Literal
from urllib.parse import quote

import httpx
from fastapi import FastAPI, File, Header, Query, Request, Response, UploadFile
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from starlette.background import BackgroundTask

from ksadk.api.client import AgentEngineAPIError
from ksadk.conversations.contracts import (
    ConversationAttachmentPart,
    ConversationTextPart,
    validate_conversation_input,
)
from ksadk.conversations.projector import project_conversation_item
from ksadk.conversations.runtime_payloads import extract_responses_resume_input
from ksadk.events.canonical import parse_runtime_event_lenient
from ksadk.scheduler.contracts import ScheduledTask
from ksadk.studio.api_a2a_routes import register_a2a_routes
from ksadk.studio.api_catalog_routes import register_catalog_routes
from ksadk.studio.api_contracts import (
    AgentScheduleRequest,
    AuthoringCommitRequest,
    BuildRequest,
    CancelChildRequest,
    ChildInputRequest,
    CloudAgentVersionRollbackRequest,
    CloudChatInteractionSubmitRequest,
    CloudChatMessageRequest,
    ContextPreviewRequest,
    ConversationAuthoringRequest,
    ConversationTurnRequest,
    CreateAgentRequest,
    ImportRootRequest,
    InteractionSubmitRequest,
    LinkedDirectoryRequest,
    ProjectInspectRequest,
    ProjectInstructionTrustRequest,
    PromoteChildRequest,
    PromptCompileRequest,
    QuickAuthoringRequest,
    RollbackRequest,
    RunRequest,
    SessionExchangeRequest,
    SteerRunRequest,
    StudioEvaluationCreate,
    ValidationRequest,
    WorkspaceOpenRequest,
)
from ksadk.studio.api_helpers import (
    error_response as _error_response,
)
from ksadk.studio.api_helpers import (
    is_local_origin,
)
from ksadk.studio.api_helpers import (
    optional_int as _optional_int,
)
from ksadk.studio.api_helpers import (
    parse_revision as _parse_revision,
)
from ksadk.studio.api_helpers import (
    require_idempotency_key as _require_idempotency_key,
)
from ksadk.studio.api_helpers import (
    responses_input as _responses_input,
)
from ksadk.studio.api_helpers import (
    responses_session_id as _responses_session_id,
)
from ksadk.studio.api_helpers import (
    sse as _sse,
)
from ksadk.studio.api_memory_routes import register_memory_routes
from ksadk.studio.api_plugin_routes import register_plugin_routes
from ksadk.studio.api_resource_connections import register_resource_connection_routes
from ksadk.studio.channel_connections import (
    CHANNEL_ACTIONS,
    ChannelAgentConnectionInput,
    ChannelConnectionSettings,
)
from ksadk.studio.cloud_history import (
    ForwardCloudHistory,
    cloud_event_sequence,
    legacy_cloud_history,
)
from ksadk.studio.cloud_shared_web import CloudSharedWebBridge, cloud_chat_target, is_cloud_agent_id
from ksadk.studio.codex_manifest import CodexAgentManifest
from ksadk.studio.contracts import (
    AgentAppearance,
    AgentBindings,
    AgentSpec,
    AgentTemplateComposeRequest,
    DeploymentRequest,
    OperationStatus,
)
from ksadk.studio.errors import StudioError
from ksadk.studio.native_documents import (
    NativeDocumentActionRequest,
    document_metadata,
    is_local_desktop_request,
    perform_document_action,
)
from ksadk.studio.run_activity import register_activity_routes
from ksadk.studio.run_documents import read_document
from ksadk.studio.service import StudioService
from ksadk.studio.shared_web import StudioSharedWebBridge
from ksadk.studio.workspace_registry import (
    LinkedDirectoryPolicy,
    WorkspaceRegistry,
    WorkspaceRuntimeManager,
)
from ksadk.version import __version__ as _sdk_version

logger = logging.getLogger(__name__)

_WRITE_METHODS = {"POST", "PUT", "PATCH", "DELETE"}
_PUBLIC_API_PATHS = {
    "/api/v1/system/health",
    "/api/v1/system/session",
}
_LOCAL_HOSTS = {"127.0.0.1", "::1", "localhost", "testserver"}

# RuntimeEvent/v2 itself is snake_case.  Some pre-existing cloud SessionEvent
# projections, however, serialized the *envelope* with the REST camelCase
# convention.  This is a narrow transport normalizer, not a provider payload
# rewrite: only fields owned by the frozen RuntimeEvent envelope/content
# contracts are translated before strict parsing.
_RUNTIME_EVENT_WIRE_ALIASES = {
    "schemaVersion": "schema_version",
    "eventId": "event_id",
    "runId": "run_id",
    "runSeq": "run_seq",
    "scopeId": "scope_id",
    "parentScopeId": "parent_scope_id",
    "eventType": "event_type",
    "itemId": "item_id",
    "itemKind": "item_kind",
    "interactionId": "interaction_id",
    "interactionKind": "interaction_kind",
    "continuationId": "continuation_id",
    "resumeAttemptId": "resume_attempt_id",
    "outputRefs": "output_refs",
    "inputTokens": "input_tokens",
    "outputTokens": "output_tokens",
    "totalTokens": "total_tokens",
    "cachedTokens": "cached_tokens",
    "reasoningTokens": "reasoning_tokens",
}
_SOURCE_WIRE_ALIASES = {
    "nativeEventId": "native_event_id",
    "nativeCursor": "native_cursor",
    "nativeRunId": "native_run_id",
    "nativeItemId": "native_item_id",
}
_CONTENT_WIRE_ALIASES = {
    "contentType": "content_type",
    "partId": "part_id",
    "callId": "call_id",
    "artifactId": "artifact_id",
    "mimeType": "mime_type",
    "isError": "is_error",
}


def _normalize_cloud_runtime_event_wire(value: dict[str, Any]) -> dict[str, Any]:
    """Normalize only historic REST casing at the RuntimeEvent boundary."""

    normalized = {_RUNTIME_EVENT_WIRE_ALIASES.get(key, key): item for key, item in value.items()}
    source = normalized.get("source")
    if isinstance(source, dict):
        normalized["source"] = {
            _SOURCE_WIRE_ALIASES.get(key, key): item for key, item in source.items()
        }

    def normalize_content(content: Any) -> Any:
        if not isinstance(content, dict):
            return content
        return {_CONTENT_WIRE_ALIASES.get(key, key): item for key, item in content.items()}

    normalized["update"] = normalize_content(normalized.get("update"))
    for key in ("initial", "snapshot"):
        snapshot = normalized.get(key)
        if not isinstance(snapshot, dict):
            continue
        parts = snapshot.get("parts")
        if isinstance(parts, list):
            normalized[key] = {
                **snapshot,
                "parts": [normalize_content(part) for part in parts],
            }
    return normalized


def _cloud_event_conversation_item(
    event: dict[str, Any], *, session_id: str
) -> dict[str, Any] | None:
    """Project a complete cloud RuntimeEvent without inventing a browser item.

    Cloud SessionEvent history has a compatibility envelope around the runtime
    payload.  Keep the source event untouched, but add the same typed
    ConversationItem that local Studio streams use whenever the nested event
    validates against RuntimeEvent/v2.  A malformed or older envelope is still
    observable to diagnostics, never guessed into an actionable chat card.
    """

    payload = event.get("payload") if isinstance(event.get("payload"), dict) else event
    content = payload.get("content") if isinstance(payload.get("content"), dict) else {}
    candidates = (
        content.get("runtime_event"),
        content.get("runtimeEvent"),
        payload.get("runtime_event"),
        payload.get("runtimeEvent"),
        event.get("runtime_event"),
        event.get("runtimeEvent"),
    )
    raw_event = next((candidate for candidate in candidates if isinstance(candidate, dict)), None)
    if raw_event is None:
        return None
    try:
        runtime_event = parse_runtime_event_lenient(_normalize_cloud_runtime_event_wire(raw_event))
        item = project_conversation_item(
            runtime_event,  # type: ignore[arg-type]
            session_id=session_id,
            run_id=runtime_event.run_id,
        )
    except (TypeError, ValueError):
        return None
    return item.model_dump(by_alias=True, exclude_none=True, mode="json")


import re as _re

# 内容 hash 文件名（如 index-CQj_Jm9z.js）可安全 immutable 强缓存；
# index.html 与动态 HTML 仍需每次校验。
_HASHED_ASSET_RE = _re.compile(r"-[A-Za-z0-9_]{8,}\.(js|css|woff2?|ttf|png|svg|webp|mp4|wasm)$")


def _cache_control_for(path: str, response: Any) -> str:
    if path.startswith(("/api/", "/v1/")):
        return "no-store"
    if _HASHED_ASSET_RE.search(path) and 200 <= response.status_code < 300:
        return "public, max-age=31536000, immutable"
    return response.headers.get("Cache-Control", "no-cache")


_PYPI_LATEST_URL = "https://pypi.org/pypi/ksadk/json"


def _version_key(value: str) -> tuple[int, ...]:
    parts = [int(piece) for piece in value.split(".") if piece.isdigit()]
    return tuple(parts) or (0,)


async def _fetch_latest_ksadk_version() -> str:
    async with httpx.AsyncClient(timeout=httpx.Timeout(6.0)) as client:
        response = await client.get(_PYPI_LATEST_URL)
        response.raise_for_status()
        return str(response.json()["info"]["version"])


def create_studio_app(
    root: Path | str,
    *,
    service: StudioService | None = None,
    configuration_overrides: dict[str, str] | None = None,
    native_background_connection_ref: str | None = None,
    native_background_e2b_domain: str | None = None,
    session_token: str | None = None,
    csrf_token: str | None = None,
    security_enabled: bool = True,
) -> FastAPI:
    # Copy the overrides map so later mutations by the caller do not affect
    # workspace-switch factory construction (封存当时值, no new config system).
    _sealed_overrides = dict(configuration_overrides or {})

    def _make_service(workspace_root):
        return StudioService(
            workspace_root,
            configuration_overrides=_sealed_overrides,
            native_background_connection_ref=native_background_connection_ref,
            native_background_e2b_domain=native_background_e2b_domain,
        )

    initial_service = service or _make_service(root)
    studio = WorkspaceRuntimeManager(
        initial_service, _make_service
    )
    session_secret = session_token or secrets.token_urlsafe(32)
    csrf_secret = csrf_token or secrets.token_urlsafe(24)
    session_cookie_name = "agentkit_studio_session_" + hashlib.sha256(
        session_secret.encode("utf-8")
    ).hexdigest()[:16]
    legacy_session_cookie_name = "agentkit_studio_session"

    @asynccontextmanager
    async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
        lazy_desktop_start = os.environ.get("KSADK_STUDIO_LAZY_START") == "1"
        warmups: set[asyncio.Task[None]] = set()

        def schedule_runtime_warmup(runtime: StudioService) -> None:
            async def warm_runtime() -> None:
                try:
                    await runtime.start()
                except Exception:
                    # Runtime warmup is best effort; core Studio remains usable
                    # while optional DSH capability discovery is unavailable.
                    return
                # The Channel UI is a wheel-owned client bundle.  Bootstrap it
                # after the listener is available and through the same Profile
                # maintenance fence used by other DSH mutations.
                if (
                    os.environ.get("KSADK_STUDIO_CHANNEL_DEFAULT", "1")
                    .strip()
                    .lower()
                    not in {"0", "false", "no", "off"}
                    and not os.environ.get("KSADK_DSH_HOME", "").strip()
                    and not os.environ.get("KSADK_DSH_PROFILE", "").strip()
                ):
                    try:
                        from ksadk.plugins.dsh_channels import (
                            channel_default_bootstrap_needed,
                            configure_channel_profile,
                        )
                        from ksadk.studio.api_plugin_routes import _studio_dsh_options

                        home, profile, command, _ = await asyncio.to_thread(
                            _studio_dsh_options, runtime
                        )
                        # 可选 bootstrap 必须先确认 DSH 命令真实可用：无工具链的
                        # 环境进入 Profile 维护栅栏后，恢复失败会按契约保持
                        # admission 关闭，导致整个会话面永久 503（回归过）。
                        if command and shutil.which(str(command[0])) is None:
                            logger.info(
                                "Channel 默认激活跳过：DSH 命令不可用 (%s)",
                                command[0],
                            )
                        elif profile == "web" and command and channel_default_bootstrap_needed(home):
                            async def configure_channel():
                                await asyncio.to_thread(
                                    configure_channel_profile,
                                    workspace=runtime.workspace.root,
                                    dsh_home=home,
                                    dsh_command=command,
                                )

                            await runtime.reconfigure_dsh_profile(configure_channel)
                    except Exception as error:
                        logger.info("Channel 默认激活未完成（可手动启用）: %s", error)

                if os.environ.get(
                    "KSADK_STUDIO_TEAMS_DEFAULT", "1"
                ).strip().lower() not in {"0", "false", "no", "off"}:
                    installation = getattr(runtime, "teams_installation", None)
                    if installation is not None and not installation.status().get("enabled"):
                        try:
                            await installation.enable()
                        except Exception as error:
                            # 默认启用是预期行为，但 DSH 工具链/权威不可用时必须静默
                            # 降级，核心 Studio 与其他插件不受影响；页面仍保留手动入口。
                            logger.info(
                                "Teams 默认激活未完成（可手动启用）: %s", error
                            )

            task = asyncio.create_task(warm_runtime())
            warmups.add(task)
            task.add_done_callback(warmups.discard)

        try:
            app.state.runtime_warmups = schedule_runtime_warmup
            await studio.start(wait_for_dsh=not lazy_desktop_start)
            # Optional plugin activation must not hold the HTTP listener closed
            # while DSH starts subprocesses or acquires an authority lease.
            schedule_runtime_warmup(studio.active)
            # Pre-resolve the entry redirect choice once off the request path;
            # failures are swallowed and ``index()`` has its own bounded wait.
            probe_warmup = getattr(
                studio.active.dsh_capabilities, "schedule_plugin_probe_warmup", None
            )
            if callable(probe_warmup):
                probe_warmup()
            await studio.run_service.recover_interrupted(studio.resolve_run_spec)
            await studio.scheduler.start_if_available()
            yield
        finally:
            app.state.runtime_warmups = None
            for task in tuple(warmups):
                task.cancel()
            if warmups:
                await asyncio.gather(*warmups, return_exceptions=True)
            for runtime in studio.services():
                await runtime.scheduler.stop()
                await runtime.aclose()
                runtime.credentials.clear_session()

    app = FastAPI(
        title="AgentKit Local Studio",
        version="1.0.0",
        docs_url=None,
        redoc_url=None,
        openapi_url="/api/v1/openapi.json",
        lifespan=lifespan,
    )
    app.state.studio_service = studio
    app.state.session_token = session_secret
    app.state.csrf_token = csrf_secret
    from ksadk.studio.dsh_models import studio_model_projection

    studio.dsh_capabilities.model_projection = lambda: studio_model_projection(
        studio.catalog, studio.credentials
    )

    def _stream_studio_run(
        build_id: str,
        *,
        user_input: str,
        session_id: str | None,
        model: str | None,
        sandbox: str | None,
        reasoning_effort: str | None = None,
        approval_mode: str | None = None,
        collaboration_mode: str | None = None,
        goal_objective: str | None = None,
        runtime_input: Any = None,
        presentation_profile: Literal["flat-v1", "agent-block-v1"] = "flat-v1",
        idempotency_key: str,
    ) -> StreamingResponse:
        """Create an observer-only SSE response for one durable Studio run."""

        queue: asyncio.Queue = asyncio.Queue()
        from ksadk.studio.presentation import StudioConversationProjection

        presentation = StudioConversationProjection(session_id, presentation_profile)

        def observe(event):
            queue.put_nowait(presentation.apply(event))

        # The Operation owns the runtime task. The SSE response is only one
        # observer, so refreshing or switching chats cannot cancel the Run.
        operation = studio.submit_studio_run(
            build_id,
            user_input,
            session_id=session_id,
            model=model,
            sandbox=sandbox,
            reasoning_effort=reasoning_effort,
            approval_mode=approval_mode,
            collaboration_mode=collaboration_mode,
            goal_objective=goal_objective,
            runtime_input=runtime_input,
            idempotency_key=idempotency_key,
            on_event=observe,
            **(
                {"presentation_profile": presentation_profile}
                if presentation_profile != "flat-v1" else {}
            ),
        )

        async def render():
            while True:
                try:
                    event = await asyncio.wait_for(queue.get(), timeout=0.1)
                except TimeoutError:
                    event = None
                if event is not None:
                    data = json.dumps(
                        event.data,
                        ensure_ascii=False,
                        separators=(",", ":"),
                    )
                    yield f"id: {event.id}\nevent: {event.type}\ndata: {data}\n\n"
                current = studio.operations.get(operation.id)
                if (
                    current.status
                    in {
                        OperationStatus.SUCCEEDED,
                        OperationStatus.FAILED,
                        OperationStatus.CANCELLED,
                        OperationStatus.INTERRUPTED,
                    }
                    and queue.empty()
                ):
                    if current.status == OperationStatus.FAILED:
                        data = json.dumps(current.error or {}, ensure_ascii=False)
                        yield f"event: run.failed\ndata: {data}\n\n"
                    break

        return StreamingResponse(
            render(),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"},
        )

    static_root = Path(__file__).with_name("static")
    shared_web = StudioSharedWebBridge(studio)
    register_activity_routes(app, studio, resolve_run_id=shared_web.resolve_run_reference)
    cloud_web = CloudSharedWebBridge(studio)
    app.state.shared_web_bridge = shared_web
    # Source-only compatibility APIs can run without the retired React bundle.
    if static_root.is_dir():
        app.mount("/static", StaticFiles(directory=static_root), name="studio-static")
    else:
        # Keep retired asset requests out of the catch-all DSH proxy.
        app.mount("/static", Response(status_code=404), name="studio-static")

    @app.middleware("http")
    async def local_security(request: Request, call_next):
        request.state.request_id = request.headers.get("X-Request-Id") or (
            f"req_{secrets.token_hex(12)}"
        )
        host = (request.url.hostname or "").lower()
        if host not in _LOCAL_HOSTS:
            return _error_response(
                StudioError(
                    "LOCAL_HOST_FORBIDDEN",
                    "Studio 只接受 loopback Host",
                    status_code=403,
                ),
                request,
            )
        origin = request.headers.get("Origin")
        if origin and not is_local_origin(origin, local_hosts=_LOCAL_HOSTS):
            return _error_response(
                StudioError(
                    "LOCAL_ORIGIN_FORBIDDEN",
                    "请求 Origin 不是本地 Studio",
                    status_code=403,
                ),
                request,
            )
        content_length = request.headers.get("Content-Length")
        large_upload_paths = {
            "/api/v1/catalog/skills:import": 52 * 1024 * 1024,
            "/api/v1/authoring/imports:inspect": 102 * 1024 * 1024,
            "/api/v1/evaluation-files": 2 * 1024 * 1024 + 64 * 1024,
        }
        request_limit = large_upload_paths.get(request.url.path, 2 * 1024 * 1024)
        if content_length and int(content_length) > request_limit:
            return _error_response(
                StudioError(
                    "REQUEST_TOO_LARGE",
                    "请求体超过 2 MiB 限制",
                    status_code=413,
                ),
                request,
            )
        studio_api = request.url.path.startswith("/api/v1")
        shared_web_api = request.url.path.startswith("/agentengine/api/v1")
        responses_api = request.url.path == "/v1/responses" or request.url.path.startswith(
            "/v1/responses/"
        )
        if security_enabled and (
            (studio_api and request.url.path not in _PUBLIC_API_PATHS)
            or shared_web_api
            or responses_api
        ):
            supplied = (
                request.cookies.get(session_cookie_name)
                or request.cookies.get(legacy_session_cookie_name)
                or request.headers.get("X-AgentKit-Session")
            )
            if not supplied or not hmac.compare_digest(supplied, session_secret):
                return _error_response(
                    StudioError(
                        "LOCAL_SESSION_REQUIRED",
                        "缺少有效的 Studio 本地会话",
                        status_code=401,
                    ),
                    request,
                )
            channel_api = shared_web_api and request.url.path.rsplit("/", 1)[-1] in CHANNEL_ACTIONS
            if (studio_api or responses_api or channel_api) and request.method in _WRITE_METHODS:
                csrf = request.headers.get("X-CSRF-Token")
                if not csrf or not hmac.compare_digest(csrf, csrf_secret):
                    return _error_response(
                        StudioError(
                            "CSRF_TOKEN_INVALID",
                            "缺少有效的 CSRF token",
                            status_code=403,
                        ),
                        request,
                    )
        response = await call_next(request)
        response.headers["X-Request-Id"] = request.state.request_id
        response.headers["Cache-Control"] = _cache_control_for(request.url.path, response)
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["X-Frame-Options"] = "DENY"
        response.headers["Referrer-Policy"] = "no-referrer"
        return response

    @app.exception_handler(StudioError)
    async def studio_error_handler(request: Request, exc: StudioError):
        return _error_response(exc, request)

    @app.exception_handler(AgentEngineAPIError)
    async def agentengine_api_error_handler(request: Request, exc: AgentEngineAPIError):
        http_status = exc.details.get("http_status", 502)
        status_code = (
            http_status if isinstance(http_status, int) and 400 <= http_status < 600 else 502
        )
        return _error_response(
            StudioError(
                "CLOUD_API_ERROR",
                exc.message or "云端服务返回错误",
                status_code=status_code,
                details={"api_code": exc.code, "raw_code": exc.raw_code},
            ),
            request,
        )

    @app.exception_handler(Exception)
    async def generic_error_handler(request: Request, exc: Exception):
        # Catch-all for bare Exception raises from the API client (e.g. HTTP
        # errors, JSON parse failures) so they surface as structured JSON
        # instead of opaque 500s.  StudioError and AgentEngineAPIError are
        # handled by their own dedicated handlers above.
        if isinstance(exc, StudioError):
            return _error_response(exc, request)
        return _error_response(
            StudioError(
                "INTERNAL_ERROR",
                "Studio 内部错误，请根据请求 ID 查看本地诊断日志。",
                status_code=500,
            ),
            request,
        )

    @app.exception_handler(RequestValidationError)
    async def validation_error_handler(request: Request, exc: RequestValidationError):
        first = exc.errors()[0] if exc.errors() else {}
        field = ".".join(str(value) for value in first.get("loc", [])[1:])
        return _error_response(
            StudioError(
                "REQUEST_VALIDATION_FAILED",
                str(first.get("msg") or "请求参数无效"),
                status_code=422,
                field=field or None,
            ),
            request,
        )

    @app.get("/")
    @app.get("/studio-recovery/")
    @app.get("/studio-shell/")
    async def index(request: Request):
        from ksadk.studio.entry import studio_entry_response

        response = await studio_entry_response(studio, request, static_root)
        if security_enabled:
            response.set_cookie(
                session_cookie_name,
                session_secret,
                httponly=True,
                samesite="strict",
                secure=False,
                path="/",
            )
            response.set_cookie(
                legacy_session_cookie_name,
                session_secret,
                httponly=True,
                samesite="strict",
                secure=False,
                path="/",
            )
        return response

    @app.get("/api/v1/plugin-ecosystems/dsh/recovery")
    async def dsh_recovery_status():
        # This endpoint must remain a read-only snapshot: no Core startup, Profile
        # projection, credential resolution, or filesystem repair is attempted.
        return studio.dsh_capabilities.startup_status

    @app.get("/api/v1/plugins/workspace-contributions")
    async def workspace_contributions():
        """Expose enabled UI contributions without booting the DSH Core."""
        from ksadk.plugins.dsh_channels import channel_workspace_contributions
        from ksadk.plugins.dsh_home import studio_dsh_home

        runtime = studio.active
        contributions = await asyncio.to_thread(
            channel_workspace_contributions,
            studio_dsh_home(runtime.workspace.root),
            os.environ.get("KSADK_DSH_PROFILE", "").strip() or "web",
        )
        # Teams remains served by its existing lifecycle endpoint; this endpoint
        # only adds client-only contributions that have no domain lifecycle.
        return {"items": contributions}

    @app.get("/api/v1/channels/connection")
    async def channel_connection_status():
        return studio.channel_connections.status()

    @app.put("/api/v1/channels/connection")
    async def configure_channel_connection(payload: ChannelConnectionSettings):
        return await studio.channel_connections.configure(payload)

    @app.put("/api/v1/channels/agents/{agent_id}/connection")
    async def configure_channel_agent_connection(
        agent_id: str, payload: ChannelAgentConnectionInput
    ):
        return await studio.channel_connections.configure_agent(agent_id, payload)

    @app.get("/favicon.ico")
    async def favicon():
        return Response(status_code=204)

    async def runtime_model_catalog():
        api_base = os.getenv("OPENAI_BASE_URL") or os.getenv("OPENAI_API_BASE")
        current_model = os.getenv("OPENAI_MODEL_NAME") or os.getenv("MODEL_NAME")
        try:
            api_key = studio.credentials.resolve("env://OPENAI_API_KEY")
        except StudioError:
            api_key = None
        return await studio.catalog.discover_provider_models(
            api_base=api_base,
            api_key=api_key,
            current_model=current_model,
        )

    @app.get("/v1/models")
    async def openai_models():
        models, source = await runtime_model_catalog()
        return {
            "object": "list",
            "data": [dict(item.contract.get("metadata") or {"id": item.name}) for item in models],
            "current": os.getenv("OPENAI_MODEL_NAME") or os.getenv("MODEL_NAME"),
            "source": source,
        }

    @app.post("/v1/responses")
    async def openai_responses(payload: dict[str, Any]):
        metadata = payload.get("metadata")
        metadata = metadata if isinstance(metadata, dict) else {}
        agentengine_metadata = metadata.get("agentengine")
        agentengine_metadata = (
            agentengine_metadata if isinstance(agentengine_metadata, dict) else {}
        )
        agent_id = (
            str(
                metadata.get("agent_id")
                or metadata.get("agentId")
                or agentengine_metadata.get("agent_id")
                or agentengine_metadata.get("agentId")
                or ""
            )
            or None
        )
        requested_approval_mode = (
            str(
                metadata.get("approval_mode")
                or metadata.get("approvalMode")
                or agentengine_metadata.get("tool_approval_mode")
                or agentengine_metadata.get("approval_mode")
                or agentengine_metadata.get("approvalMode")
                or ""
            )
            .strip()
            .lower()
        )
        if requested_approval_mode and requested_approval_mode not in {"ask", "risk", "full"}:
            raise StudioError(
                "APPROVAL_MODE_INVALID",
                "批准模式必须是 ask、risk 或 full",
                status_code=422,
                field="metadata.approval_mode",
            )
        collaboration_mode = (
            str(
                metadata.get("collaboration_mode")
                or metadata.get("collaborationMode")
                or agentengine_metadata.get("collaboration_mode")
                or agentengine_metadata.get("collaborationMode")
                or ""
            )
            .strip()
            .lower()
        )
        if collaboration_mode and collaboration_mode not in {"default", "plan"}:
            raise StudioError(
                "COLLABORATION_MODE_INVALID",
                "协作模式必须是 default 或 plan",
                status_code=422,
                field="metadata.collaboration_mode",
            )
        goal_objective = str(
            metadata.get("goal_objective")
            or metadata.get("goalObjective")
            or agentengine_metadata.get("goal_objective")
            or agentengine_metadata.get("goalObjective")
            or ""
        ).strip()
        reasoning = payload.get("reasoning")
        reasoning = reasoning if isinstance(reasoning, dict) else {}
        reasoning_effort = str(reasoning.get("effort") or "").strip().lower()
        if reasoning_effort and reasoning_effort not in {"low", "medium", "high", "xhigh", "max"}:
            raise StudioError(
                "REASONING_EFFORT_INVALID",
                "推理强度必须是 low、medium、high、xhigh 或 max",
                status_code=422,
                field="reasoning.effort",
            )
        session_id = _responses_session_id(payload, bridge=shared_web)
        response_id = str(
            metadata.get("invocation_id")
            or metadata.get("invocationId")
            or f"resp_{secrets.token_hex(12)}"
        )
        resume_input = extract_responses_resume_input(payload.get("input"))
        if resume_input is not None:
            previous_response_id = str(payload.get("previous_response_id") or "").strip()
            if not previous_response_id:
                raise StudioError(
                    "PREVIOUS_RESPONSE_REQUIRED",
                    "恢复审批时必须提供 previous_response_id",
                    status_code=422,
                    field="previous_response_id",
                )
            shared_web.validate_response_owner(
                previous_response_id, session_id=session_id, agent_id=agent_id
            )
            if bool(payload.get("stream")):
                return StreamingResponse(
                    shared_web.stream_response_resume(
                        previous_response_id=previous_response_id,
                        response_id=response_id,
                        resume_input=resume_input,
                    ),
                    media_type="text/event-stream",
                    headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"},
                )
            return await shared_web.invoke_response_resume(
                previous_response_id=previous_response_id,
                response_id=response_id,
                resume_input=resume_input,
            )
        bridge_payload: dict[str, Any] = {
            "AgentId": shared_web.resolve_agent_id(agent_id),
            "SessionId": session_id or f"ses_{secrets.token_hex(12)}",
            "InvocationId": response_id,
            "Model": str(payload.get("model") or ""),
            "ResponsesInput": _responses_input(payload.get("input")),
            "ApprovalMode": requested_approval_mode,
            "CollaborationMode": collaboration_mode,
            "GoalObjective": goal_objective,
            "ReasoningEffort": reasoning_effort,
            "ModelExplicit": bool(str(payload.get("model") or "").strip()),
        }
        # The shared bridge validates the model after ensuring the current
        # immutable Build.  Do not validate here: provider-backed catalogs are
        # discovered during a cold Build and may legitimately be empty now.
        if bool(payload.get("stream")):
            return StreamingResponse(
                shared_web.stream_run(bridge_payload),
                media_type="text/event-stream",
                headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"},
            )
        return await shared_web.invoke_response(bridge_payload)

    @app.post("/v1/responses/{response_id}/cancel")
    async def cancel_openai_response(response_id: str):
        result = await shared_web.cancel_run(response_id)
        return {
            "id": response_id,
            "object": "response",
            "status": "cancelled" if result["Cancelled"] else "not_found",
        }

    @app.post("/v1/responses/{response_id}:pause", status_code=202)
    async def pause_openai_response(response_id: str):
        return await shared_web.pause_run(response_id)

    @app.post("/v1/responses/{response_id}:resume", status_code=202)
    async def resume_openai_response(response_id: str):
        return await shared_web.resume_run(response_id)

    @app.post("/agentengine/api/v1/{action}")
    async def shared_chat_action(
        action: str,
        request: Request,
        payload: dict[str, Any],
    ):
        try:
            cookie_agent_id = request.cookies.get("agentkit_studio_chat_agent")
            requested_agent_id = str(payload.get("AgentId") or cookie_agent_id or "")
            cloud_mode = is_cloud_agent_id(requested_agent_id)
            if cloud_mode:
                # Cloud agents project onto the same shared-web action
                # contract through the cloud-chat proxy, so the ksadk-web
                # headless data layer drives them like hosted-ui does.
                cloud_target = cloud_chat_target(requested_agent_id)
                data = None
                if action == "GetAgentUiBootstrap":
                    data = await cloud_web.bootstrap(cloud_target)
                elif action == "ListAgentModels":
                    data = await cloud_web.list_models(cloud_target)
                elif action == "ListSessions":
                    data = await cloud_web.list_sessions(
                        cloud_target,
                        page=int(payload.get("Page") or 1),
                        page_size=int(payload.get("PageSize") or 30),
                    )
                elif action == "CreateSession":
                    data = await cloud_web.create_session(cloud_target)
                elif action == "GetSession":
                    data = await cloud_web.get_session(
                        cloud_target, str(payload.get("SessionId") or "")
                    )
                elif action == "DeleteSession":
                    data = await cloud_web.delete_session(
                        cloud_target, str(payload.get("SessionId") or "")
                    )
                elif action == "ListSessionMessages":
                    data = await cloud_web.list_messages(
                        cloud_target,
                        str(payload.get("SessionId") or ""),
                        after_seq_id=_optional_int(payload.get("AfterSeqId")),
                        before_seq_id=_optional_int(payload.get("BeforeSeqId")),
                        limit=int(payload.get("Limit") or 50),
                        **{
                            name: payload[key]
                            for key, name in {
                                "CursorSource": "cursor_source",
                                "HistoryEpoch": "history_epoch",
                                "SnapshotSeqId": "snapshot_seq_id",
                                "IncludeReasoning": "include_reasoning",
                                "IncludeToolEvents": "include_tool_events",
                                "IncludeAttachments": "include_attachments",
                            }.items()
                            if key in payload
                        },
                    )
                elif action == "ListSessionEvents":
                    data = await cloud_web.list_session_events(
                        cloud_target,
                        str(payload.get("SessionId") or ""),
                        after_seq_id=_optional_int(payload.get("AfterSeqId")),
                        offset=_optional_int(payload.get("Offset")),
                        limit=int(payload.get("Limit") or 200),
                        **{
                            name: payload[key]
                            for key, name in {
                                "BeforeSeqId": "before_seq_id",
                                "CursorSource": "cursor_source",
                                "HistoryEpoch": "history_epoch",
                                "SnapshotSeqId": "snapshot_seq_id",
                                "EventTypes": "event_types",
                            }.items()
                            if key in payload
                        },
                    )
                elif action == "SubmitInteraction":
                    data = await cloud_web.submit_interaction(
                        cloud_target, str(payload.get("SessionId") or ""), payload
                    )
                elif action in {"GetMcpAuthorizationWait", "OpenMcpAuthorization", "RetryMcpAuthorization", "RetryMcpConnection", "CancelMcpAuthorizationWait"}:
                    data = await cloud_web.cloud.shared_web_action(cloud_target, action, payload)
                elif action == "CancelRun" or (
                    action == "RunAgent" and payload.get("Background") is True
                ):
                    data = await cloud_web.cloud.shared_web_action(cloud_target, action, payload)
                elif action == "RunAgent":
                    # Open the upstream connection before StreamingResponse
                    # commits status 200, so admission failures remain a
                    # structured HTTP error instead of an empty SSE body.
                    upstream_stream = await cloud_web.open_run_stream(cloud_target, payload)
                    return StreamingResponse(
                        cloud_web.stream_run(
                            cloud_target,
                            payload,
                            upstream_stream=upstream_stream,
                        ),
                        media_type="text/event-stream",
                        headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"},
                    )
                elif action in {
                    "GetResponseFeedback",
                    "UpsertResponseFeedback",
                    "DeleteResponseFeedback",
                    "ListSessionCheckpoints",
                    "ListToolReceipts",
                }:
                    data = {"Feedback": None} if action == "GetResponseFeedback" else {}
                else:
                    return JSONResponse(
                        status_code=404,
                        content={
                            "Code": 404,
                            "Message": f"Studio 尚未实现云端共享 Web 动作：{action}",
                            "Data": {},
                        },
                    )
                return {"Code": 0, "Message": "OK", "Data": data}
            if action == "GetAgentUiBootstrap":
                bootstrap_agent_id = shared_web.resolve_agent_id(
                    requested_agent_id or None
                )
                # 冷启动时 provider 模型描述符尚未发现；绑定 model:provider:*
                # 的 Agent（尤其 Harness）若直接解析会 RESOURCE_NOT_FOUND，
                # 前端只能无限转圈。访问资源库不应该是打开对话的前置条件。
                if not bootstrap_agent_id.startswith(("ar-", "account:")):
                    await runtime_model_catalog()
                data = shared_web.bootstrap(bootstrap_agent_id)
            elif action == "ListAgentModels":
                model_agent_id = shared_web.resolve_agent_id(requested_agent_id or None)
                # A cold Studio process has no discovered provider descriptors.
                # Resolve the same cached catalog as Resources before projecting
                # model windows; visiting Resources must not be a prerequisite.
                await runtime_model_catalog()
                data = shared_web.list_models(model_agent_id)
            elif action == "ListSessions":
                data = await shared_web.list_sessions(
                    shared_web.resolve_agent_id(requested_agent_id or None),
                    page=int(payload.get("Page") or 1),
                    page_size=int(payload.get("PageSize") or 30),
                )
            elif action == "CreateSession":
                data = await shared_web.create_session(
                    shared_web.resolve_agent_id(requested_agent_id or None)
                )
            elif action == "GetSession":
                data = await shared_web.get_session(str(payload.get("SessionId") or ""))
            elif action == "GetRunReceipt":
                data = shared_web.run_receipt(
                    shared_web.resolve_agent_id(requested_agent_id or None),
                    str(payload.get("SessionId") or ""),
                    str(payload.get("InvocationId") or ""),
                )
            elif action == "CompactSession":
                data = await shared_web.compact_session(
                    shared_web.resolve_agent_id(requested_agent_id or None),
                    str(payload.get("SessionId") or ""),
                )
            elif action == "DeleteSession":
                data = await shared_web.delete_session(str(payload.get("SessionId") or ""))
            elif action == "ListSessionMessages":
                data = await shared_web.list_messages(
                    str(payload.get("SessionId") or ""),
                    after_seq_id=_optional_int(payload.get("AfterSeqId")),
                    before_seq_id=_optional_int(payload.get("BeforeSeqId")),
                    limit=int(payload.get("Limit") or 50),
                )
            elif action == "ListSessionEvents":
                data = await shared_web.list_session_events(str(payload.get("SessionId") or ""))
            elif action == "RunAgent":
                # A cold process has not discovered provider model descriptors
                # yet. Run admission may need to materialize a current Build,
                # so chat must not depend on visiting the Models page first.
                await runtime_model_catalog()
                return StreamingResponse(
                    shared_web.stream_run(payload, shared_ui=True),
                    media_type="text/event-stream",
                    headers={
                        "Cache-Control": "no-store",
                        "X-Accel-Buffering": "no",
                    },
                )
            elif action == "CancelRun":
                data = await shared_web.cancel_run(str(payload.get("InvocationId") or ""))
            elif action == "SteerRun":
                instruction = payload.get("Text")
                if (
                    not isinstance(instruction, str)
                    or not instruction.strip()
                    or len(instruction) > 32768
                ):
                    raise StudioError(
                        "RUN_STEER_INVALID", "插话内容必须是非空文本", status_code=422
                    )
                data = await shared_web.steer_run(
                    str(payload.get("InvocationId") or ""),
                    instruction,
                    delivery=payload.get("Delivery", "replace"),
                )
            elif action in {"GetMcpAuthorizationWait", "OpenMcpAuthorization", "RetryMcpAuthorization", "RetryMcpConnection", "CancelMcpAuthorizationWait"}:
                raise StudioError("MCP_OAUTH_RUNTIME_UNSUPPORTED", "本地 Studio 直连执行器未配置持久化授权 Broker，请使用已配置的 Kernel 运行环境", status_code=409)
            elif action == "SubmitInteraction":
                run_id = str(payload.get("RunId") or "")
                studio._require_direct_run(run_id)
                interaction_id = str(payload.get("InteractionId") or "")
                resolved = await studio.run_service.submit_interaction(
                    run_id,
                    interaction_id,
                    name=str(payload.get("Action") or "submit"),
                    data=(
                        dict(payload.get("Response"))
                        if isinstance(payload.get("Response"), dict)
                        else {}
                    ),
                    expected_revision=int(payload.get("ExpectedRevision") or 0),
                    idempotency_key=str(payload.get("IdempotencyKey") or ""),
                )
                data = {
                    "schema_version": 1,
                    "command_id": str(
                        resolved.get("eventId")
                        or resolved.get("resolutionEventId")
                        or f"interaction:{interaction_id}"
                    ),
                    "status": "accepted",
                    "message_id": None,
                    "run_id": run_id,
                    "accepted_seq": int(resolved.get("eventId") or 0),
                }
            elif action in {
                "GetResponseFeedback",
                "UpsertResponseFeedback",
                "DeleteResponseFeedback",
            }:
                data = {"Feedback": None} if action == "GetResponseFeedback" else {}
            elif action == "ListSessionCheckpoints":
                data = {"Checkpoints": []}
            elif action == "ListToolReceipts":
                data = {"ToolReceipts": []}
            else:
                # Channel-related actions: proxy to channel backend
                if action in CHANNEL_ACTIONS:
                    status, body = await studio.channel_connections.proxy(action, payload)
                    return JSONResponse(status_code=status, content=body)
                return JSONResponse(
                    status_code=404,
                    content={
                        "Code": 404,
                        "Message": f"Studio 尚未实现共享 Web 动作：{action}",
                        "Data": {},
                    },
                )
            return {"Code": 0, "Message": "OK", "Data": data}
        except StudioError as exc:
            return JSONResponse(
                status_code=exc.status_code,
                content={
                    "Code": exc.status_code,
                    "Message": exc.message,
                    "Data": {"errorCode": exc.code},
                },
            )

    @app.get("/agentengine/api/v1/SubscribeSessionEvents")
    async def shared_chat_subscribe_session_events(
        request: Request,
        session_id: str = Query(alias="SessionId"),
        after_seq: int = Query(default=0, ge=0),
        agent_id: str | None = Query(default=None, alias="AgentId"),
        command_id: str | None = Query(default=None, alias="CommandId"),
    ):
        requested_agent_id = str(
            agent_id or request.cookies.get("agentkit_studio_chat_agent") or ""
        )
        if not is_cloud_agent_id(requested_agent_id):
            raise StudioError("CLOUD_AGENT_REQUIRED", "需要云端 Agent", status_code=400)
        stream = await cloud_web.cloud.subscribe_cloud_session_events(
            cloud_chat_target(requested_agent_id), session_id=session_id, after_seq=after_seq,
            **({"command_id": command_id} if command_id is not None else {}),
        )
        async def forward():
            try:
                async for chunk in stream:
                    yield chunk
            finally:
                close = getattr(stream, "aclose", None)
                if close is not None:
                    await close()
        return StreamingResponse(
            forward(), media_type="text/event-stream",
            headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"},
        )

    @app.get("/agentengine/api/v1/SubscribeRunEvents")
    async def shared_chat_subscribe_run_events(
        request: Request,
        session_id: str = Query(alias="SessionId"),
        invocation_id: str = Query(alias="InvocationId"),
        after_seq_id: int = Query(default=0, alias="AfterSeqId", ge=0),
        agent_id: str | None = Query(default=None, alias="AgentId"),
    ):
        requested_agent_id = str(
            agent_id or request.cookies.get("agentkit_studio_chat_agent") or ""
        )
        if is_cloud_agent_id(requested_agent_id):
            cloud_target = cloud_chat_target(requested_agent_id)
            return StreamingResponse(
                cloud_web.subscribe_run_events(
                    cloud_target,
                    session_id,
                    invocation_id,
                    after_seq_id=after_seq_id,
                ),
                media_type="text/event-stream",
                headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"},
            )
        # Validate before StreamingResponse sends headers; invalid identities
        # remain ordinary actionable HTTP errors.
        await shared_web.subscription_run_id(session_id, invocation_id)
        return StreamingResponse(
            shared_web.subscribe_run_events(
                session_id,
                invocation_id,
                after_seq_id=after_seq_id,
            ),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"},
        )

    @app.get("/api/v1/system/health")
    async def health():
        return {
            "status": "ok",
            "version": "1.0.0",
            "workspaceReady": studio.workspace.root.is_dir(),
        }

    @app.post("/api/v1/system/session")
    async def exchange_session(payload: SessionExchangeRequest, response: Response):
        if security_enabled and not hmac.compare_digest(payload.token, session_secret):
            raise StudioError(
                "LOCAL_SESSION_INVALID",
                "Studio 启动会话无效",
                status_code=401,
            )
        response.set_cookie(
            session_cookie_name,
            session_secret,
            httponly=True,
            samesite="strict",
            secure=False,
            path="/",
        )
        response.set_cookie(
            legacy_session_cookie_name,
            session_secret,
            httponly=True,
            samesite="strict",
            secure=False,
            path="/",
        )
        return {"csrfToken": csrf_secret}

    @app.get("/api/v1/system/bootstrap")
    async def bootstrap():
        return {
            "serverVersion": "1.0.0",
            "apiVersion": "v1",
            "sdkVersion": _sdk_version,
            "sessionTokenRequired": security_enabled,
            "csrfToken": csrf_secret,
            "workspace": {
                "name": studio.workspace.root.name,
                "path": str(studio.workspace.root),
                "workspaceId": studio.workspace_record.workspace_id,
            },
            "operationScope": studio.deployment_operation_scope(),
            "frontend": studio.frontend_assets(),
            "features": {
                "build": True,
                "run": True,
                "runtimeRegistry": True,
                "runtimeTypes": ["harness", "codex", "adk", "langgraph"],
                "evaluation": True,
                "deployment": True,
                "cloudRebuild": False,
                "reactChat": True,
                "scheduler": studio.scheduler.availability(),
            },
            "runtimes": studio.runtime_catalog(),
            "importableProject": studio.detect_importable_project(),
        }

    @app.get("/api/v1/system/settings")
    async def get_settings():
        return studio.get_settings()

    @app.put("/api/v1/system/settings")
    async def update_settings(payload: dict[str, Any]):
        return await studio.apply_settings(payload)

    @app.get("/api/v1/system/update-check")
    async def update_check():
        try:
            latest = await _fetch_latest_ksadk_version()
        except Exception as exc:  # noqa: BLE001 - 检查更新失败只降级展示，不进错误链路
            return {
                "currentVersion": _sdk_version,
                "latestVersion": None,
                "hasUpdate": False,
                "error": type(exc).__name__,
            }
        return {
            "currentVersion": _sdk_version,
            "latestVersion": latest,
            "hasUpdate": _version_key(latest) > _version_key(_sdk_version),
        }

    @app.get("/api/v1/schedules")
    async def list_schedules():
        return {
            "items": studio.scheduler.list_tasks(),
            "taskOccurrences": studio.scheduler.task_occurrence_summaries(),
            "availability": studio.scheduler.availability(),
        }

    @app.post("/api/v1/schedules", status_code=201)
    async def create_schedule(payload: ScheduledTask):
        studio.validate_schedule_build(
            payload.target.agent_version_ref,
            agent_id=payload.target.agent_id,
        )
        return studio.scheduler.create_task(payload)

    @app.get("/api/v1/schedules/{task_id}")
    async def get_schedule(task_id: str):
        return studio.scheduler.get_task(task_id)

    @app.put("/api/v1/schedules/{task_id}")
    async def update_schedule(task_id: str, payload: ScheduledTask):
        studio.validate_schedule_build(
            payload.target.agent_version_ref,
            agent_id=payload.target.agent_id,
        )
        return studio.scheduler.update_task(task_id, payload)

    @app.delete("/api/v1/schedules/{task_id}", status_code=204)
    async def delete_schedule(task_id: str):
        studio.scheduler.delete_task(task_id)
        return Response(status_code=204)

    @app.post("/api/v1/schedules/{task_id}:run", status_code=202)
    async def run_schedule_now(task_id: str):
        return await studio.scheduler.run_now(task_id)

    @app.get("/api/v1/schedules/{task_id}/occurrences")
    async def list_schedule_occurrences(task_id: str, limit: int = Query(default=50, ge=1, le=200)):
        return {"items": studio.scheduler.list_occurrences(task_id, limit=limit)}

    @app.get("/api/v1/schedule-occurrences")
    async def list_all_schedule_occurrences(
        limit: int = Query(default=200, ge=1, le=500),
    ):
        return {"items": studio.scheduler.list_all_occurrences(limit=limit)}

    @app.get("/api/v1/agents/{agent_id}/schedules")
    async def list_agent_schedules(agent_id: str):
        return {
            "items": studio.list_agent_schedules(agent_id),
            "availability": studio.scheduler.availability(),
        }

    @app.post("/api/v1/agents/{agent_id}/schedules", status_code=201)
    async def create_agent_schedule(agent_id: str, payload: AgentScheduleRequest):
        return await studio.create_agent_schedule(
            agent_id,
            display_name=payload.display_name,
            prompt=payload.prompt,
            schedule=payload.schedule,
            enabled=payload.enabled,
            continuity=payload.continuity,
            session_id=payload.session_id,
        )

    @app.get("/api/v1/agents/{agent_id}/schedules/{task_id}")
    async def get_agent_schedule(agent_id: str, task_id: str):
        return studio.get_agent_schedule(agent_id, task_id)

    @app.put("/api/v1/agents/{agent_id}/schedules/{task_id}")
    async def update_agent_schedule(
        agent_id: str,
        task_id: str,
        payload: AgentScheduleRequest,
    ):
        existing = studio.get_agent_schedule(agent_id, task_id)
        await studio.validate_schedule_session(
            agent_id, payload.continuity, payload.session_id, existing.target.agent_version_ref
        )
        return studio.update_agent_schedule(
            agent_id,
            task_id,
            display_name=payload.display_name,
            prompt=payload.prompt,
            schedule=payload.schedule,
            enabled=payload.enabled,
            continuity=payload.continuity,
            session_id=payload.session_id,
        )

    @app.delete("/api/v1/agents/{agent_id}/schedules/{task_id}", status_code=204)
    async def delete_agent_schedule(agent_id: str, task_id: str):
        studio.get_agent_schedule(agent_id, task_id)
        studio.scheduler.delete_task(task_id)
        return Response(status_code=204)

    @app.post("/api/v1/agents/{agent_id}/schedules/{task_id}:run", status_code=202)
    async def run_agent_schedule_now(agent_id: str, task_id: str):
        return await studio.run_agent_schedule_now(agent_id, task_id)

    @app.get("/api/v1/agents/{agent_id}/schedules/{task_id}/occurrences")
    async def list_agent_schedule_occurrences(
        agent_id: str,
        task_id: str,
        limit: int = Query(default=50, ge=1, le=200),
    ):
        studio.get_agent_schedule(agent_id, task_id)
        return {"items": studio.scheduler.list_occurrences(task_id, limit=limit)}

    def _decode_text_file(path: Path) -> str:
        """Decode with an encoding fallback chain so legacy GBK/GB18030 files
        written by agents preview correctly instead of turning into mojibake."""
        raw = path.read_bytes()
        for encoding in ("utf-8-sig", "utf-8", "gb18030"):
            try:
                return raw.decode(encoding)
            except UnicodeDecodeError:
                continue
        return raw.decode("utf-8", errors="replace")

    @app.get("/api/v1/workspace/file")
    async def read_workspace_file(path: str = Query(...), download: bool = Query(default=False)):
        """Read one file inside the workspace (or a linked directory) for preview.

        Absolute paths outside the workspace and its linked directories are
        rejected, as are oversized files; preview clients render the payload
        according to the returned contentType.
        """
        import mimetypes
        from urllib.parse import quote

        raw = Path(path).expanduser()
        candidate = raw if raw.is_absolute() else studio.workspace.root / raw
        try:
            resolved = candidate.resolve()
        except OSError as error:
            raise StudioError("WORKSPACE_FILE_INVALID", "文件路径无效", status_code=422) from error

        allowed_roots = [studio.workspace.root.resolve()]
        for item in LinkedDirectoryPolicy(studio.workspace.root).list():
            linked = Path(item.path).expanduser().resolve()
            if linked.is_dir():
                allowed_roots.append(linked)
        if not any(
            resolved == root or resolved.is_relative_to(root) for root in allowed_roots
        ):
            raise StudioError(
                "WORKSPACE_FILE_FORBIDDEN", "路径不在工作区（或链接目录）内", status_code=403
            )
        if not resolved.is_file():
            raise StudioError("WORKSPACE_FILE_NOT_FOUND", "文件不存在", status_code=404)
        size = resolved.stat().st_size
        if size > 2 * 1024 * 1024:
            raise StudioError(
                "WORKSPACE_FILE_TOO_LARGE", "文件超过 2MB 预览上限", status_code=413
            )
        suffix = resolved.suffix.lower()
        if suffix in {
            ".png", ".jpg", ".jpeg", ".gif", ".webp", ".svg", ".bmp", ".ico",
        }:
            content_type = mimetypes.guess_type(resolved.name)[0] or "application/octet-stream"
            media_category = "image"
            payload: bytes | str = resolved.read_bytes()
        elif suffix in {".md", ".markdown"}:
            content_type, media_category = "text/markdown", "markdown"
            payload = _decode_text_file(resolved)
        else:
            text_types = {
                ".txt", ".json", ".csv", ".tsv", ".log", ".py", ".js", ".ts", ".tsx",
                ".jsx", ".html", ".css", ".yaml", ".yml", ".toml", ".xml", ".sh",
                ".sql", ".rs", ".go", ".java", ".c", ".cpp", ".h", ".diff", ".ini",
            }
            if suffix not in text_types:
                raise StudioError(
                    "WORKSPACE_FILE_UNSUPPORTED", "该文件类型暂不支持预览", status_code=415
                )
            content_type, media_category = "text/plain", "text"
            payload = _decode_text_file(resolved)
        response = {
            "path": str(resolved),
            "name": resolved.name,
            "sizeBytes": size,
            "contentType": content_type,
            "mediaCategory": media_category,
        }
        if download:
            quoted = quote(resolved.name)
            return Response(
                content=payload if isinstance(payload, bytes) else payload.encode("utf-8"),
                media_type=content_type,
                headers={"Content-Disposition": f"attachment; filename*=UTF-8''{quoted}"},
            )
        if media_category == "image":
            import base64

            response["dataBase64"] = base64.b64encode(payload).decode("ascii")
        else:
            response["content"] = payload
        return response

    @app.post("/api/v1/workspaces:open")
    async def open_workspace(payload: WorkspaceOpenRequest):
        try:
            # A user-selected directory is itself the workspace. The registry
            # entry is created as part of opening it; callers do not need to
            # pre-register paths in a separate settings screen.
            record = studio.switch(payload.path, create=True)
            # Start local state immediately, but keep optional DSH/Profile
            # discovery off the workspace-switch response path.
            runtime = studio.active
            await runtime.start(wait_for_dsh=False)
            schedule_runtime_warmup = getattr(app.state, "runtime_warmups", None)
            if schedule_runtime_warmup is not None:
                schedule_runtime_warmup(runtime)
        except FileNotFoundError as error:
            raise StudioError("WORKSPACE_NOT_FOUND", "工作区目录不存在", status_code=404) from error
        response = {
            "name": record.name,
            "path": record.path,
            "workspaceId": record.workspace_id,
        }
        # Preserve the legacy reconnect response shape for the daemon root;
        # switched workspaces include the stable identity for scoped clients.
        if os.path.normcase(record.path) == os.path.normcase(str(initial_service.workspace.root)):
            response.pop("workspaceId", None)
        return response

    @app.post("/api/v1/workspaces:choose")
    async def choose_workspace_directory():
        """Open the host folder chooser for a local Web Studio session."""
        if sys.platform != "darwin":
            raise StudioError(
                "WORKSPACE_PICKER_UNAVAILABLE",
                "当前系统没有可用的原生目录选择器，请输入目录路径",
                status_code=501,
            )
        script = (
            'tell application "System Events" to set selectedFolder to choose folder '
            'with prompt "选择 AgentKit Studio 工作区"\n'
            'POSIX path of selectedFolder'
        )
        result = await asyncio.to_thread(
            subprocess.run,
            ["osascript", "-e", script],
            capture_output=True,
            text=True,
            check=False,
        )
        if result.returncode != 0:
            return {"path": None, "cancelled": True}
        path = result.stdout.strip()
        return {"path": path or None, "cancelled": not bool(path)}

    @app.get("/api/v1/workspaces")
    async def list_workspaces():
        active_path = os.path.normcase(str(studio.workspace.root))
        items = []
        for record in WorkspaceRegistry().list():
            item = record.__dict__.copy()
            item["active"] = os.path.normcase(record.path) == active_path
            items.append(item)
        return {"items": items}

    # This loopback control plane owns the local session principal. No payload
    # field can select another tenant/user, path or workspace. Remote hosts must
    # register their authenticated principals through their own policy layer.
    def project_instruction_principal():
        return {"tenant_id": "local-studio", "user_id": "local-user",
                "workspace_id": studio.workspace_record.workspace_id}

    @app.get("/api/v1/workspace/project-instructions")
    async def project_instruction_trust_state():
        trusted, revision = studio.project_instruction_trust.state(
            studio.workspace.root, **project_instruction_principal(),
        )
        return {"trusted": trusted, "revision": revision,
                "workspaceId": studio.workspace_record.workspace_id}

    @app.put("/api/v1/workspace/project-instructions")
    async def set_project_instruction_trust(payload: ProjectInstructionTrustRequest):
        trusted, revision = studio.project_instruction_trust.set(
            studio.workspace.root, payload.trusted, **project_instruction_principal(),
        )
        return {"trusted": trusted, "revision": revision,
                "workspaceId": studio.workspace_record.workspace_id}

    @app.post("/api/v1/workspaces/{workspace_id}/linked-directories")
    async def add_linked_directory(workspace_id: str, payload: LinkedDirectoryRequest):
        record = next(
            (r for r in WorkspaceRegistry().list() if r.workspace_id == workspace_id), None
        )
        if record is None or os.path.normcase(record.path) != os.path.normcase(
            str(studio.workspace.root)
        ):
            raise StudioError(
                "WORKSPACE_NOT_FOUND", "工作区不存在或不属于当前 Studio", status_code=404
            )
        item = LinkedDirectoryPolicy(studio.workspace.root).set(
            payload.path, payload.mode, payload.label
        )
        return item.__dict__

    @app.get("/api/v1/workspaces/{workspace_id}/linked-directories")
    async def list_linked_directories(workspace_id: str):
        record = next(
            (r for r in WorkspaceRegistry().list() if r.workspace_id == workspace_id), None
        )
        if record is None or os.path.normcase(record.path) != os.path.normcase(
            str(studio.workspace.root)
        ):
            raise StudioError(
                "WORKSPACE_NOT_FOUND", "工作区不存在或不属于当前 Studio", status_code=404
            )
        return {
            "items": [item.__dict__ for item in LinkedDirectoryPolicy(studio.workspace.root).list()]
        }

    @app.delete("/api/v1/workspaces/{workspace_id}/linked-directories")
    async def remove_linked_directory(workspace_id: str, path: str):
        record = next(
            (r for r in WorkspaceRegistry().list() if r.workspace_id == workspace_id), None
        )
        if record is None or os.path.normcase(record.path) != os.path.normcase(
            str(studio.workspace.root)
        ):
            raise StudioError(
                "WORKSPACE_NOT_FOUND", "工作区不存在或不属于当前 Studio", status_code=404
            )
        return {"removed": LinkedDirectoryPolicy(studio.workspace.root).remove(path)}

    @app.get("/api/v1/workspaces/{workspace_id}/linked-directories/authorize")
    async def authorize_linked_directory(
        workspace_id: str,
        path: str,
        operation: Literal["read", "write"] = "read",
    ):
        record = next(
            (r for r in WorkspaceRegistry().list() if r.workspace_id == workspace_id), None
        )
        if record is None or os.path.normcase(record.path) != os.path.normcase(
            str(studio.workspace.root)
        ):
            raise StudioError(
                "WORKSPACE_NOT_FOUND", "工作区不存在或不属于当前 Studio", status_code=404
            )
        allowed = LinkedDirectoryPolicy(studio.workspace.root).authorize(path, operation)
        return {"path": path, "operation": operation, "allowed": allowed}

    @app.get("/api/v1/codex/manifest")
    async def get_codex_manifest():
        return studio.codex_manifest_state()

    @app.put("/api/v1/codex/manifest")
    async def put_codex_manifest(payload: CodexAgentManifest):
        return studio.save_codex_manifest(payload)

    @app.post("/api/v1/codex/manifest:validate")
    async def validate_codex_manifest(_payload: CodexAgentManifest):
        return {"valid": True, "diagnostics": []}

    @app.post("/api/v1/codex/builds", status_code=202)
    async def create_codex_build(
        idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    ):
        return studio.submit_codex_build(idempotency_key=_require_idempotency_key(idempotency_key))

    @app.get("/api/v1/codex/builds")
    async def list_codex_builds():
        return {"items": studio.codex_builds.list()}

    @app.get("/api/v1/codex/builds/{build_id}")
    async def get_codex_build(build_id: str):
        return studio.codex_builds.get(build_id)

    @app.post("/api/v1/codex/builds/{build_id}/runs", status_code=202)
    async def create_codex_run(
        build_id: str,
        payload: RunRequest,
        idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    ):
        if payload.environment != "local":
            raise StudioError(
                "RUN_ENVIRONMENT_UNSUPPORTED",
                "Codex Studio 只支持只读本地运行",
                status_code=422,
            )
        return studio.submit_codex_run(
            build_id,
            payload.input.content,
            session_id=payload.session_id,
            model=payload.model,
            idempotency_key=_require_idempotency_key(idempotency_key),
        )

    @app.post("/api/v1/builds/{build_id}/run:stream")
    async def stream_run(
        build_id: str,
        payload: RunRequest,
        idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    ):
        key = _require_idempotency_key(idempotency_key)
        if payload.environment != "local":
            raise StudioError(
                "RUN_ENVIRONMENT_UNSUPPORTED",
                "Codex Studio 只支持只读本地运行",
                status_code=422,
            )
        return _stream_studio_run(
            build_id,
            user_input=payload.input.content,
            session_id=payload.session_id,
            model=payload.model,
            sandbox=payload.sandbox,
            idempotency_key=key,
        )

    @app.get("/api/v1/builds/{build_id}/conversation-surface")
    async def get_conversation_surface(
        build_id: str,
        session_id: str = Query(alias="sessionId", min_length=1, max_length=256),
    ):
        return studio.conversation_surface(build_id, session_id=session_id)

    @app.get("/api/v1/agents/{agent_id}/conversation-surface")
    async def get_agent_conversation_surface(
        agent_id: str,
        session_id: str = Query(alias="sessionId", min_length=1, max_length=256),
    ):
        """Resolve the immutable Build and its composer contract atomically.

        The browser selects an Agent, not a mutable Draft or a Build id.  This
        route gives it the same current-Build decision used by chat and local
        Scheduler authoring, so controls cannot be rendered from a stale or
        unrelated Build.
        """

        await runtime_model_catalog()
        build = await studio.ensure_current_build(agent_id)
        return {
            "buildId": build.id,
            "surface": studio.conversation_surface(
                build.id,
                session_id=session_id,
            ),
        }

    @app.post("/api/v1/builds/{build_id}/conversation:stream")
    async def stream_conversation_turn(
        build_id: str,
        payload: ConversationTurnRequest,
        idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    ):
        key = _require_idempotency_key(idempotency_key)
        conversation_input = payload.input
        if conversation_input.idempotency_key != key:
            raise StudioError(
                "CONVERSATION_IDEMPOTENCY_MISMATCH",
                "ConversationInput 的幂等键必须与请求头一致",
                status_code=422,
            )
        surface = studio.conversation_surface(
            build_id,
            session_id=conversation_input.session_id,
        )
        try:
            validate_conversation_input(surface, conversation_input)
        except ValueError as exc:
            raise StudioError(
                "CONVERSATION_INPUT_UNSUPPORTED",
                "当前 Agent 不支持此会话输入",
                status_code=422,
                details={"reason": str(exc), "surfaceId": surface.surface_id},
            ) from exc
        text_parts = [
            part.text for part in conversation_input.parts if isinstance(part, ConversationTextPart)
        ]
        runtime_parts: list[dict[str, str]] = [
            {"type": "text", "text": value} for value in text_parts
        ]
        attachment_names: list[str] = []
        for part in conversation_input.parts:
            if not isinstance(part, ConversationAttachmentPart):
                continue
            stored = studio.conversation_attachments.resolve(part.attachment_ref)
            if part.media_type.lower() != stored.media_type.lower():
                raise StudioError(
                    "CONVERSATION_ATTACHMENT_METADATA_MISMATCH",
                    "会话附件类型与已上传内容不一致",
                    status_code=422,
                    details={"attachmentRef": part.attachment_ref},
                )
            encoded = base64.b64encode(stored.path.read_bytes()).decode("ascii")
            data_url = f"data:{stored.media_type};base64,{encoded}"
            attachment_names.append(part.name or stored.name)
            if stored.media_type.startswith("image/"):
                runtime_parts.append({"type": "image", "url": data_url})
            else:
                runtime_parts.append(
                    {
                        "type": "input_file",
                        "filename": part.name or stored.name,
                        "file_data": data_url,
                    }
                )
        display_input = "\n".join(text_parts).strip()
        if not display_input:
            display_input = "请处理本轮附件：" + "、".join(attachment_names)
        from ksadk.a2a.presentation import negotiate_presentation_profile

        requested_profile = conversation_input.extensions.get("ksadk.presentation", {}).get(
            "profile"
        )
        presentation_profile = negotiate_presentation_profile(
            producer_declares_capability=any(
                capability.name == "agent.block" and capability.mode in {"native", "translated"}
                for capability in surface.outputs
            ),
            requested_profile=requested_profile,
            renderer_supports_agent_block=requested_profile == "agent-block-v1",
        )
        return _stream_studio_run(
            build_id,
            user_input=display_input,
            session_id=conversation_input.session_id,
            model=conversation_input.model_ref,
            sandbox=payload.sandbox,
            reasoning_effort=conversation_input.reasoning,
            approval_mode=conversation_input.approval_mode,
            collaboration_mode=conversation_input.collaboration_mode,
            goal_objective=conversation_input.goal_objective,
            presentation_profile=presentation_profile,
            runtime_input=runtime_parts if attachment_names else None,
            idempotency_key=key,
        )

    @app.post("/api/v1/agents", status_code=201)
    async def create_agent(payload: CreateAgentRequest):
        return studio.create_studio_agent(
            agent_id=payload.id,
            name=payload.name,
            description=payload.description,
            template=payload.template,
            spec=payload.spec,
            runtime=payload.runtime,
        )

    @app.post("/api/v1/conversation-attachments", status_code=201)
    async def upload_conversation_attachment(file: UploadFile = File(...)):
        content = await file.read(studio.conversation_attachments.MAX_BYTES + 1)
        return studio.conversation_attachments.store(
            content,
            filename=file.filename or "attachment",
            media_type=file.content_type or "application/octet-stream",
        )

    @app.post("/api/v1/assets/agent-avatars", status_code=201)
    async def upload_agent_avatar(request: Request):
        declared_size = request.headers.get("Content-Length")
        if (
            declared_size
            and declared_size.isdigit()
            and int(declared_size) > studio.avatar_assets.MAX_BYTES
        ):
            raise StudioError(
                "AGENT_AVATAR_TOO_LARGE",
                "头像文件不能超过 2 MiB",
                status_code=413,
                field="file",
                details={"maxBytes": studio.avatar_assets.MAX_BYTES},
            )
        return studio.avatar_assets.store(
            await request.body(),
            content_type=request.headers.get("Content-Type", ""),
        )

    @app.get("/api/v1/assets/agent-avatars/{asset_name}")
    async def get_agent_avatar(asset_name: str):
        path, media_type = studio.avatar_assets.get(asset_name)
        return FileResponse(
            path,
            media_type=media_type,
            headers={"Cache-Control": "private, max-age=31536000, immutable"},
        )

    @app.get("/api/v1/agent-templates")
    async def agent_templates():
        return {"items": studio.list_agent_templates()}

    @app.post("/api/v1/agent-templates/{template_id}:compose")
    async def compose_agent_template(
        template_id: str,
        payload: AgentTemplateComposeRequest,
    ):
        return studio.compose_agent_template(template_id, payload)

    @app.post("/api/v1/authoring/quick", status_code=201)
    async def quick_author_agent(payload: QuickAuthoringRequest):
        return studio.create_authored_agent(
            name=payload.name,
            slug=payload.slug,
            runtime_type=payload.runtime_type,
            template=payload.template,
            description=payload.description,
            spec=payload.spec,
        )

    @app.post("/api/v1/authoring/conversations:compose")
    async def compose_authoring_conversation(payload: ConversationAuthoringRequest):
        return await studio.compose_agent_conversation(
            messages=[item.model_dump(mode="json") for item in payload.messages],
            model_profile_id=payload.model_profile_id,
            runtime_type=payload.runtime_type,
            agent_model_profile_ids=payload.agent_model_profile_ids,
            agent_default_model_profile_id=payload.agent_default_model_profile_id,
            tool_resource_ids=payload.tool_resource_ids,
            mcp_resource_ids=payload.mcp_resource_ids,
            skill_resource_ids=payload.skill_resource_ids,
            request_id=payload.request_id,
        )

    @app.get("/api/v1/authoring/conversations:status/{request_id}")
    async def get_authoring_conversation_status(request_id: str):
        status = studio.conversation_authoring_status(request_id)
        if status is None:
            raise StudioError(
                "AUTHORING_STATUS_NOT_FOUND",
                "未找到该构建请求的阶段记录",
                status_code=404,
            )
        return status

    @app.post("/api/v1/authoring/imports:inspect")
    async def inspect_agent_import(file: UploadFile = File(...)):
        content = await file.read(100 * 1024 * 1024 + 1)
        return studio.inspect_agent_import(
            content,
            filename=file.filename or "agent.yaml",
        )

    @app.post(
        "/api/v1/authoring/imports/{inspection_token}:commit",
        status_code=201,
    )
    async def commit_agent_import(
        inspection_token: str,
        payload: AuthoringCommitRequest,
    ):
        return studio.commit_agent_import(
            inspection_token,
            name=payload.name,
            slug=payload.slug,
        )

    @app.post("/api/v1/authoring/projects:inspect")
    async def inspect_agent_project(payload: ProjectInspectRequest):
        return studio.inspect_agent_project(payload.path)

    @app.post(
        "/api/v1/authoring/projects/{inspection_token}:commit",
        status_code=201,
    )
    async def commit_agent_project(
        inspection_token: str,
        payload: AuthoringCommitRequest,
    ):
        return studio.commit_agent_project(
            inspection_token,
            name=payload.name,
            slug=payload.slug,
            model_profile_id=payload.model_profile_id,
        )

    @app.get("/api/v1/agents")
    async def list_agents(
        limit: int = Query(default=50, ge=1, le=200),
        query: str = "",
    ):
        return {
            "items": studio.list_agents(query=query, limit=limit),
            "nextCursor": None,
        }

    @app.get("/api/v1/agents/{agent_id}")
    async def get_agent(agent_id: str):
        return studio.agent_detail(agent_id)

    @app.post("/api/v1/agents/{agent_id}/runtime:prewarm", status_code=202)
    async def prewarm_agent_runtime(agent_id: str, payload: dict[str, Any]):
        """后台准备不可变 Build 的 Host，不提前绑定下一轮 Session 配置。"""
        session_id = str(payload.get("sessionId") or "")
        if not session_id:
            raise StudioError(
                "SESSION_ID_REQUIRED", "缺少 sessionId", status_code=422
            )
        try:
            build = await studio.ensure_current_build(agent_id)
        except StudioError as exc:
            raise StudioError(
                "BUILD_NOT_FOUND", f"Agent 尚无可运行的 Build：{exc.message}",
                status_code=404,
            ) from exc

        from ksadk.studio.runtime_prewarm import prewarm_runtime_build

        task = asyncio.create_task(prewarm_runtime_build(studio, build.id))
        app.state.runtime_prewarms = getattr(app.state, "runtime_prewarms", set())
        app.state.runtime_prewarms.add(task)
        task.add_done_callback(app.state.runtime_prewarms.discard)
        return {"status": "prewarming", "buildId": build.id}

    @app.get("/api/v1/agents/{agent_id}/models")
    async def get_agent_models(agent_id: str):
        model_agent_id = shared_web.resolve_agent_id(agent_id)
        await runtime_model_catalog()
        return shared_web.list_models(model_agent_id)

    @app.put("/api/v1/agents/{agent_id}")
    async def update_agent(
        agent_id: str,
        spec: AgentSpec,
        if_match: str | None = Header(default=None, alias="If-Match"),
        name: str | None = Query(default=None, min_length=1, max_length=128),
    ):
        if not if_match:
            raise StudioError(
                "AGENT_REVISION_REQUIRED",
                "更新 Agent 必须提供 If-Match revision",
                status_code=428,
            )
        try:
            revision = int(if_match.strip().strip('"'))
        except ValueError as exc:
            raise StudioError(
                "AGENT_REVISION_INVALID",
                "If-Match 必须是整数 revision",
                status_code=400,
            ) from exc
        return studio.update_studio_agent(
            agent_id,
            spec,
            expected_revision=revision,
            name=name,
        )

    @app.put("/api/v1/agents/{agent_id}/bindings")
    async def update_agent_bindings(
        agent_id: str,
        bindings: AgentBindings,
        if_match: str | None = Header(default=None, alias="If-Match"),
    ):
        revision = _parse_revision(if_match)
        return studio.update_studio_agent_bindings(
            agent_id,
            bindings,
            expected_revision=revision,
        )

    @app.put("/api/v1/agents/{agent_id}/appearance")
    async def update_agent_appearance(
        agent_id: str,
        appearance: AgentAppearance,
        if_match: str | None = Header(default=None, alias="If-Match"),
    ):
        return studio.update_studio_agent_appearance(
            agent_id,
            appearance,
            expected_revision=_parse_revision(if_match),
        )

    @app.delete("/api/v1/agents/{agent_id}", status_code=204)
    async def delete_agent(agent_id: str, purge: bool = False):
        studio.delete_studio_agent(agent_id, purge=purge)
        return Response(status_code=204)

    @app.post("/api/v1/agents/{agent_id}/validations")
    async def validate_agent(agent_id: str, payload: ValidationRequest):
        return studio.validate_studio_agent(
            agent_id,
            revision=payload.revision,
            level=payload.level,
        )

    @app.post("/api/v1/workspace:import-root", status_code=201)
    async def import_root_project(payload: ImportRootRequest):
        """PR-S6：一键导入根 Framework 项目（方案 §6.1）。"""
        return studio.import_root_project(name=payload.name, slug=payload.slug)

    @app.post("/api/v1/agents/{agent_id}/prompt:compile")
    async def compile_prompt(agent_id: str, payload: PromptCompileRequest):
        """PR-S2：Prompt 编译预览（方案 §6.2）。只读，不写 Session/Trace/Build。"""
        return studio.compile_prompt_preview(
            agent_id,
            request_instructions=payload.request_instructions,
            include_content=payload.include_content,
        )

    @app.post("/api/v1/agents/{agent_id}/context:preview")
    async def preview_context(agent_id: str, payload: ContextPreviewRequest):
        """PR-S2：Context 预览（方案 §6.2）。复用真实 Planner，不调模型。"""
        return await studio.preview_context(
            agent_id,
            user_input=payload.user_input,
            request_instructions=payload.request_instructions,
            simulated_history=[
                {"role": m.role, "content": m.content} for m in payload.simulated_history
            ],
            include_content=payload.include_content,
        )

    @app.post("/api/v1/agents/{agent_id}/builds", status_code=202)
    async def create_build(
        agent_id: str,
        payload: BuildRequest,
        idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    ):
        await runtime_model_catalog()
        return studio.submit_studio_build(
            agent_id,
            revision=payload.revision,
            idempotency_key=_require_idempotency_key(idempotency_key),
        )

    @app.get("/api/v1/builds/{build_id}")
    async def get_build(build_id: str):
        return studio.build_view(build_id)

    @app.get("/api/v1/builds/{build_id}/manifest")
    async def get_build_manifest(build_id: str):
        try:
            record = studio.codex_builds.get(build_id)
        except StudioError as exc:
            if exc.status_code != 404:
                raise
        else:
            return {
                "agentengine": studio.codex_manifests.load(record.agent_name).manifest,
                "runtimeLock": record.runtime_lock,
                "manifestSha256": record.manifest_sha256,
            }
        build = studio.builds.get(build_id)
        if not build.artifact_path:
            raise StudioError("BUILD_NOT_READY", "Build 尚未生成制品", status_code=409)
        archive = studio.workspace.resolve(build.artifact_path)
        manifest = archive.parent / "agent-bundle" / "manifest.json"
        return json.loads(manifest.read_text(encoding="utf-8"))

    @app.post("/api/v1/builds/{build_id}/runs", status_code=202)
    async def create_run(
        build_id: str,
        payload: RunRequest,
        idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    ):
        if payload.environment != "local":
            raise StudioError(
                "RUN_ENVIRONMENT_UNSUPPORTED",
                "一期 Local Run 只支持 environment=local",
                status_code=422,
            )
        return studio.submit_studio_run(
            build_id,
            payload.input.content,
            session_id=payload.session_id,
            model=payload.model,
            idempotency_key=_require_idempotency_key(idempotency_key),
        )

    @app.get("/api/v1/runs/{run_id}")
    async def get_run(run_id: str):
        runtime = studio.runtime_for_run(run_id)
        if runtime is None:
            raise StudioError("RUN_NOT_FOUND", "运行不存在", status_code=404)
        return runtime.event_store.get(run_id)

    @app.post("/api/v1/runs/{run_id}:cancel", status_code=202)
    async def cancel_run(run_id: str):
        runtime = studio.runtime_for_run(run_id)
        if runtime is None:
            raise StudioError("RUN_NOT_FOUND", "运行不存在", status_code=404)
        runtime._require_direct_run(run_id)
        return await runtime.run_service.cancel_run(run_id)

    @app.post("/api/v1/runs/{run_id}:pause", status_code=202)
    async def pause_run(run_id: str):
        runtime = studio.runtime_for_run(run_id)
        if runtime is None:
            raise StudioError("RUN_NOT_FOUND", "运行不存在", status_code=404)
        runtime._require_direct_run(run_id)
        return await runtime.run_service.pause_run(run_id)

    @app.post("/api/v1/runs/{run_id}:steer", status_code=202)
    async def steer_run(run_id: str, payload: SteerRunRequest):
        runtime = studio.runtime_for_run(run_id)
        if runtime is None:
            raise StudioError("RUN_NOT_FOUND", "运行不存在", status_code=404)
        runtime._require_direct_run(run_id)
        return await runtime.run_service.steer_run(run_id, payload.text, delivery=payload.delivery)

    @app.post("/api/v1/runs/{run_id}:resume", status_code=202)
    async def resume_run(run_id: str):
        runtime = studio.runtime_for_run(run_id)
        if runtime is None:
            raise StudioError("RUN_NOT_FOUND", "运行不存在", status_code=404)
        runtime._require_direct_run(run_id)
        return await runtime.run_service.resume_run(run_id)

    @app.get("/api/v1/runs/{run_id}/background-commands/{task_id}/output")
    async def background_command_output(run_id: str, task_id: str):
        from ksadk.studio.background_output import read_background_output

        return JSONResponse(await read_background_output(studio, run_id, task_id), headers={
            "Cache-Control": "private, no-store", "X-Content-Type-Options": "nosniff",
        })

    @app.get("/api/v1/runs/{run_id}/public-output/{artifact_id}")
    async def public_tool_output(run_id: str, artifact_id: str):
        from ksadk.studio.public_output_store import PublicOutputStore

        runtime = studio.runtime_for_run(run_id)
        if runtime is None:
            raise StudioError("RUN_NOT_FOUND", "运行不存在", status_code=404)
        runtime._require_direct_run(run_id)
        data = PublicOutputStore(runtime.workspace).read(run_id, artifact_id)
        return Response(content=data["text"], media_type="text/plain; charset=utf-8", headers={
            "Content-Disposition": 'attachment; filename="tool-output.txt"',
            "X-Content-Type-Options": "nosniff", "Cache-Control": "private, no-store",
            "X-Ksadk-Output-Truncated": str(data["truncated"]).lower(),
        })

    @app.get("/api/v1/runs/{run_id}/children")
    async def child_tasks(run_id: str):
        runtime = studio.runtime_for_run(run_id)
        if runtime is None:
            raise StudioError("RUN_NOT_FOUND", "运行不存在", status_code=404)
        runtime._require_direct_run(run_id)
        return await runtime.run_service.child_tasks(run_id)

    @app.post("/api/v1/runs/{run_id}/children/{child_run_id}:cancel", status_code=202)
    async def cancel_child(run_id: str, child_run_id: str, payload: CancelChildRequest):
        runtime = studio.runtime_for_run(run_id)
        if runtime is None:
            raise StudioError("RUN_NOT_FOUND", "运行不存在", status_code=404)
        runtime._require_direct_run(run_id)
        return await runtime.run_service.cancel_child(run_id, child_run_id,
                                                     command_id=payload.command_id)

    @app.post("/api/v1/runs/{run_id}/children/{child_run_id}:promote", status_code=202)
    async def promote_child(run_id: str, child_run_id: str, payload: PromoteChildRequest):
        runtime = studio.runtime_for_run(run_id)
        if runtime is None:
            raise StudioError("RUN_NOT_FOUND", "运行不存在", status_code=404)
        runtime._require_direct_run(run_id)
        return await runtime.run_service.promote_child(run_id, child_run_id,
                                                     command_id=payload.command_id)

    @app.post("/api/v1/runs/{run_id}/children/{child_run_id}:send", status_code=202)
    async def send_child_input(run_id: str, child_run_id: str, payload: ChildInputRequest):
        runtime = studio.runtime_for_run(run_id)
        if runtime is None:
            raise StudioError("RUN_NOT_FOUND", "运行不存在", status_code=404)
        runtime._require_direct_run(run_id)
        return await runtime.run_service.send_child_input(
            run_id, child_run_id, text=payload.text, command_id=payload.command_id,
            expected_goal_revision=payload.expected_goal_revision,
        )

    @app.post("/api/v1/runs/{run_id}/interactions/{interaction_id}:submit")
    async def submit_run_interaction(
        run_id: str,
        interaction_id: str,
        payload: InteractionSubmitRequest,
    ):
        runtime = studio.runtime_for_run(run_id)
        if runtime is None:
            raise StudioError("RUN_NOT_FOUND", "运行不存在", status_code=404)
        return await runtime.run_service.submit_interaction(
            run_id,
            interaction_id,
            name=payload.name,
            data=payload.data,
            expected_revision=payload.expected_revision,
            idempotency_key=payload.idempotency_key,
        )

    @app.get("/api/v1/runs/{run_id}/context")
    async def get_run_context(run_id: str):
        """Runtime Context Evidence：planned/projected/actual + 精度 + ownership。"""
        runtime = studio.runtime_for_run(run_id)
        if runtime is None:
            raise StudioError("RUN_NOT_FOUND", "运行不存在", status_code=404)
        record = runtime.event_store.get(run_id)
        plan = record.context_plan or {}
        evidence = record.prompt_evidence or {}
        from ksadk.studio.native_context_evidence import native_compaction_evidence

        compaction = native_compaction_evidence(record, runtime.event_store.events(run_id))
        decisions = list(plan.get("decisions", []))
        if compaction and compaction["completed"] and not any(
            decision.get("decision") == "compressed" for decision in decisions
        ):
            decisions.append({"decision": "compressed", "kind": "runtime_history",
                              "reason": "native_context_compaction_completed"})
        return {
            "planId": plan.get("plan_id"),
            "accuracy": evidence.get("accountingAccuracy")
            or plan.get("accounting_accuracy", "opaque"),
            "policyVersion": plan.get("policy_version"),
            "tokensByKind": plan.get("tokens_by_kind", {}),
            "plannedInputTokens": plan.get("planned_input_tokens"),
            "projectedInputTokens": plan.get("projected_input_tokens"),
            "runtimeReportedInputTokens": plan.get("runtime_reported_input_tokens"),
            "selected": plan.get("selected", []),
            "decisions": decisions,
            "runtimeCompaction": compaction,
            "ownership": {
                "promptOwner": evidence.get("promptOwner"),
                "historyOwner": (plan.get("history_owner") if isinstance(plan, dict) else None),
                "integrationMode": evidence.get("integrationMode"),
                "runtimeType": evidence.get("runtimeType"),
                "deploymentMode": evidence.get("deploymentMode"),
                "capabilityHash": evidence.get("capabilityHash"),
            },
            "warnings": [],
        }

    @app.get("/api/v1/runs/{run_id}/prompt")
    async def get_run_prompt(run_id: str, include_content: bool = Query(default=False)):
        """PR-S4：Prompt evidence（方案 §6.3 / §7.3）。section hash/版本，默认不返回正文。"""
        record = studio.event_store.get(run_id)
        evidence = record.prompt_evidence or {}
        result = {
            "contentHash": evidence.get("contentHash"),
            "stablePrefixHash": evidence.get("stablePrefixHash"),
            "sectionHashes": evidence.get("sectionHashes", {}),
            "tokensBySection": evidence.get("tokensBySection", {}),
            "estimatedTokens": evidence.get("estimatedTokens"),
            "sectionCount": evidence.get("sectionCount"),
            "plannedInputTokens": evidence.get("plannedInputTokens"),
            "accountingAccuracy": evidence.get("accountingAccuracy"),
            "runtimeType": evidence.get("runtimeType"),
            "integrationMode": evidence.get("integrationMode"),
        }
        if include_content:
            result["reveal"] = studio.reveal_run_prompt(run_id)
        return result

    @app.get("/api/v1/runs/{run_id}/working-state")
    async def get_run_working_state(run_id: str):
        """PR-S4：Working State evidence（方案 §6.5）。从 checkpoint/read record 读取。"""
        record = studio.event_store.get(run_id)
        return {"workingState": record.working_state}

    @app.delete("/api/v1/sessions/{session_id}", status_code=204)
    async def delete_studio_session(session_id: str):
        runtime = await studio.runtime_for_session(session_id)
        if runtime is None:
            raise StudioError("SESSION_NOT_FOUND", "会话不存在", status_code=404)
        await runtime.delete_session(session_id)
        return Response(status_code=204)

    @app.get("/api/v1/sessions/{session_id}/events")
    async def session_events(
        session_id: str,
        before_seq_id: int | None = Query(default=None, ge=1, alias="beforeSeqId"),
        invocation_id: str | None = Query(default=None, alias="invocationId"),
        limit: int = Query(default=100, ge=1, le=500),
    ):
        runtime = await studio.runtime_for_session(session_id)
        if runtime is None:
            raise StudioError("SESSION_NOT_FOUND", "会话不存在", status_code=404)
        return await runtime.trajectory_page(
            session_id,
            before_seq_id=before_seq_id,
            invocation_id=invocation_id,
            limit=limit,
        )

    @app.get("/api/v1/sessions/{session_id}/events/stream")
    async def session_event_stream(
        session_id: str,
        request: Request,
        after_seq_id: int = Query(default=0, ge=0, alias="afterSeqId"),
        invocation_id: str | None = Query(default=None, alias="invocationId"),
    ):
        runtime = await studio.runtime_for_session(session_id)
        if runtime is None:
            raise StudioError("SESSION_NOT_FOUND", "会话不存在", status_code=404)
        await runtime._require_runtime_session(session_id)
        last = request.headers.get("Last-Event-ID")
        cursor = int(last) if last and last.isdigit() else after_seq_id
        stream = runtime.stream_trajectory(
            session_id,
            cursor,
            invocation_id=invocation_id,
        )

        async def frames():
            try:
                async for frame in stream:
                    if await request.is_disconnected():
                        return
                    yield frame
            finally:
                await stream.aclose()

        return StreamingResponse(
            frames(),
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-store",
                "X-Accel-Buffering": "no",
            },
        )

    @app.post("/api/v1/sessions/{session_id}:export")
    async def export_session(session_id: str, payload: dict[str, Any]):
        filename = payload.get("filename")
        invocation_id = payload.get("invocationId")
        download = payload.get("download", False)
        if not isinstance(filename, str):
            raise StudioError(
                "SESSION_EXPORT_FILENAME_INVALID",
                "filename 必须是字符串",
                status_code=422,
                field="filename",
            )
        if invocation_id is not None and not isinstance(invocation_id, str):
            raise StudioError(
                "SESSION_EXPORT_INVOCATION_INVALID",
                "invocationId 必须是字符串",
                status_code=422,
                field="invocationId",
            )
        if not isinstance(download, bool):
            raise StudioError(
                "SESSION_EXPORT_DOWNLOAD_INVALID",
                "download 必须是布尔值",
                status_code=422,
                field="download",
            )
        result = await studio.export_runtime_session(
            session_id,
            filename=filename,
            invocation_id=invocation_id,
        )
        if not download:
            return result

        path = studio.workspace.resolve(result["path"])
        return FileResponse(
            path,
            filename=filename,
            media_type="application/x-ndjson",
            headers={"X-Session-Event-Count": str(result["eventCount"])},
            background=BackgroundTask(path.unlink, missing_ok=True),
        )

    @app.get("/api/v1/runs")
    async def list_runs(session_id: str | None = Query(default=None, alias="sessionId")):
        return {"items": studio.event_store.list_runs(session_id=session_id)}

    @app.get("/api/v1/workspaces/runs")
    async def list_workspace_runs():
        """后台入口：聚合所有已打开 workspace 的运行，并保留归属。"""
        return {"items": studio.all_runs()}

    @app.get("/api/v1/workspaces/operations")
    async def list_workspace_operations():
        return {"items": studio.all_operations()}

    @app.get("/api/v1/runs/{run_id}/documents/metadata")
    def run_document_metadata(run_id: str, path: str, request: Request):
        return document_metadata(studio, run_id, path, local=is_local_desktop_request(request))

    @app.post("/api/v1/runs/{run_id}/documents/actions")
    def run_document_action(run_id: str, payload: NativeDocumentActionRequest, request: Request):
        return perform_document_action(
            studio, run_id, payload, local=is_local_desktop_request(request)
        )

    @app.get("/api/v1/runs/{run_id}/documents/content")
    def run_document(run_id: str, path: str, preview: bool = False):
        file_path, content = read_document(studio, run_id, path)
        if preview:
            return JSONResponse(
                {"name": file_path.name, "content": content},
                headers={"Cache-Control": "no-store"},
            )
        return Response(
            content,
            media_type="text/markdown",
            headers={
                "Content-Disposition": "attachment; filename*=UTF-8''"
                + quote(file_path.name),
                "X-Content-Type-Options": "nosniff",
                "Cache-Control": "no-store",
            },
        )

    @app.get("/api/v1/runs/{run_id}/events")
    async def run_events(
        run_id: str,
        request: Request,
        after: int = Query(default=0, ge=0),
        presentation_profile: Literal["flat-v1", "agent-block-v1"] | None = Query(
            default=None, alias="presentationProfile"
        ),
    ):
        last = request.headers.get("Last-Event-ID")
        cursor = int(last) if last and last.isdigit() else after
        runtime = studio.runtime_for_run(run_id)
        if runtime is None:
            raise StudioError("RUN_NOT_FOUND", "运行不存在", status_code=404)
        events = await runtime.run_service.events(
            run_id, after=cursor, presentation_profile=presentation_profile
        )
        return _sse(events)

    @app.get("/api/v1/traces/overview")
    async def trace_overview(
        range_name: Literal["24h", "7d"] = Query(default="24h", alias="range"),
        agent_id: str | None = Query(default=None, alias="agentId"),
        status: str | None = Query(default=None),
    ):
        return studio.event_store.trace_overview(
            range_name=range_name,
            agent_id=agent_id,
            status=status,
        )

    @app.get("/api/v1/workspaces/traces")
    async def list_workspace_traces():
        return {"items": studio.all_traces()}

    @app.get("/api/v1/traces")
    async def list_traces(
        agent_id: str | None = Query(default=None, alias="agentId"),
        status: str | None = Query(default=None),
        query: str = Query(default=""),
        limit: int = Query(default=50, ge=1, le=1000),
        cursor: str | None = Query(default=None),
        sort: Literal["startedAt:desc", "startedAt:asc"] = "startedAt:desc",
    ):
        return studio.event_store.list_traces_page(
            agent_id=agent_id,
            status=status,
            query=query,
            limit=limit,
            cursor=cursor,
            sort=sort,
        )

    @app.get("/api/v1/traces/{trace_id}")
    async def get_trace(trace_id: str):
        return studio.event_store.trace(trace_id)

    @app.get("/api/v1/traces/{trace_id}/otlp")
    async def get_trace_otlp(trace_id: str):
        return studio.event_store.trace_otlp(trace_id)

    @app.post("/api/v1/evaluations", status_code=202)
    async def create_public_evaluation(
        payload: StudioEvaluationCreate,
        idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    ):
        return studio.submit_public_evaluation(
            payload.evalset_file,
            payload.target,
            payload.config,
            idempotency_key=_require_idempotency_key(idempotency_key),
        )

    @app.post("/api/v1/evaluation-files", status_code=201)
    async def import_evaluation_file(file: UploadFile = File(...)):
        return studio.import_evaluation_file(
            await file.read(2 * 1024 * 1024 + 1),
            filename=file.filename or "evalset.yaml",
        )

    @app.get("/api/v1/evaluations")
    async def list_public_evaluations():
        return {"items": studio.list_public_evaluations()}

    @app.get("/api/v1/evaluation-runs")
    async def list_public_evaluation_runs():
        return {"items": studio.list_public_evaluation_runs()}

    @app.get("/api/v1/evaluation-runs/{evaluation_id}")
    async def get_public_evaluation_run(evaluation_id: str):
        return studio.get_public_evaluation_run(evaluation_id)

    @app.get("/api/v1/evaluation-targets")
    async def list_evaluation_targets():
        return studio.evaluation_catalog()

    @app.get("/api/v1/evaluation-cloud/catalog")
    async def list_evaluation_cloud_catalog(
        project_id: str | None = Query(default=None, alias="projectId"),
    ):
        items = await studio.evaluation_cloud_catalog(project_id=project_id)
        return {"items": items}

    @app.get("/api/v1/evaluations/{evaluation_id}")
    async def get_evaluation(evaluation_id: str):
        return studio.get_public_evaluation(evaluation_id)

    @app.get("/api/v1/evaluations/{evaluation_id}/cases/{case_id}")
    async def get_public_evaluation_case(evaluation_id: str, case_id: str):
        report = studio.get_public_evaluation(evaluation_id)
        for case_run in report.case_runs:
            if case_run.case_id == case_id:
                return case_run
        raise StudioError(
            "EVALUATION_CASE_NOT_FOUND",
            "Evaluation Case 不存在",
            status_code=404,
            details={"id": case_id, "evaluationId": evaluation_id},
        )

    @app.post("/api/v1/builds/{build_id}/deployments", status_code=202)
    async def create_deployment(
        build_id: str,
        payload: DeploymentRequest,
        idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    ):
        return studio.submit_deployment(
            build_id,
            payload,
            idempotency_key=_require_idempotency_key(idempotency_key),
        )

    @app.get("/api/v1/deployments")
    async def list_deployments():
        """Read local deployment receipts without implicit cloud refreshes."""

        return {"items": studio.cloud.list(), "currentIdentity": studio.cloud.cached_identity()}

    @app.get("/api/v1/cloud-agents")
    async def list_account_cloud_agents(
        page: int = Query(default=1, ge=1),
        size: int = Query(default=100, ge=1, le=100),
    ):
        """List Agents visible to Studio's configured signed cloud account."""

        return await studio.cloud.list_account_agents(page=page, size=size)

    @app.get("/api/v1/cloud-agents/{agent_id}")
    async def get_account_cloud_agent(agent_id: str):
        return await studio.cloud.get_account_agent(agent_id)

    @app.get("/api/v1/cloud-agents/{agent_id}/versions")
    async def list_account_cloud_agent_versions(
        agent_id: str,
        page: int = Query(default=1, ge=1),
        size: int = Query(default=100, ge=1, le=100),
    ):
        """List the Server-owned version history and rollback eligibility."""

        return await studio.cloud.list_account_agent_versions(
            agent_id,
            page=page,
            size=size,
        )

    @app.post(
        "/api/v1/cloud-agents/{agent_id}:rollback-version",
        status_code=202,
    )
    async def rollback_account_cloud_agent_version(
        agent_id: str,
        payload: CloudAgentVersionRollbackRequest,
        idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    ):
        """Submit Server RollbackVersion through Studio's process-only AK/SK."""

        return studio.submit_account_agent_version_rollback(
            agent_id,
            version_id=payload.version_id,
            idempotency_key=_require_idempotency_key(idempotency_key),
        )

    @app.post("/api/v1/cloud-agents/{agent_id}:dashboard")
    async def open_account_cloud_agent_dashboard(agent_id: str):
        return await studio.cloud.account_agent_dashboard_access(agent_id)

    @app.delete("/api/v1/cloud-agents/{agent_id}")
    async def delete_account_cloud_agent(agent_id: str):
        return await studio.cloud.delete_account_agent(agent_id)

    @app.get("/api/v1/deployments/{deployment_id}")
    async def get_deployment(deployment_id: str):
        return await studio.cloud.refresh(deployment_id)

    @app.post("/api/v1/deployments/{deployment_id}:dashboard")
    async def open_deployment_dashboard(deployment_id: str):
        return await studio.deployment_dashboard_access(deployment_id)

    @app.delete("/api/v1/deployments/{deployment_id}")
    async def delete_deployment(deployment_id: str):
        """Delete the receipt-bound cloud Agent and its superseded local receipts."""

        return await studio.cloud.delete(deployment_id)

    @app.get("/api/v1/deployments/{deployment_id}/cloud-chat/sessions")
    async def list_cloud_chat_sessions(
        deployment_id: str,
        page: int = Query(default=1, ge=1),
        size: int = Query(default=50, ge=1, le=100),
    ):
        """List Server-owned sessions for this local deployment receipt only."""

        return await studio.cloud.list_cloud_chat_sessions(deployment_id, page=page, size=size)

    @app.get("/api/v1/deployments/{deployment_id}/cloud-chat/models")
    async def list_cloud_chat_models(deployment_id: str):
        """List models through Studio's signed Server client."""

        return await studio.cloud.list_cloud_chat_models(deployment_id)

    @app.post(
        "/api/v1/deployments/{deployment_id}/cloud-chat/sessions",
        status_code=201,
    )
    async def create_cloud_chat_session(deployment_id: str):
        """Create a cloud session via loopback-held AK/SK; no secret reaches JS."""

        return await studio.cloud.create_cloud_chat_session(deployment_id)

    @app.get("/api/v1/deployments/{deployment_id}/cloud-chat/sessions/{session_id}/messages")
    async def list_cloud_chat_messages(
        deployment_id: str,
        session_id: str,
        after_seq_id: int | None = Query(default=None, alias="afterSeqId", ge=0),
        limit: int = Query(default=100, ge=1, le=200),
    ):
        payload = await studio.cloud.list_cloud_chat_messages(
            deployment_id,
            session_id=session_id,
            after_seq_id=after_seq_id,
            limit=limit,
        )
        return legacy_cloud_history(payload)

    @app.get("/api/v1/deployments/{deployment_id}/cloud-chat/sessions/{session_id}/events")
    async def list_cloud_chat_events(
        deployment_id: str,
        session_id: str,
        after_seq_id: int | None = Query(default=None, alias="afterSeqId", ge=0),
        offset: int | None = Query(default=None, ge=0),
        limit: int = Query(default=200, ge=1, le=1000),
    ):
        payload = await studio.cloud.list_cloud_chat_events(
            deployment_id,
            session_id=session_id,
            after_seq_id=after_seq_id,
            offset=offset,
            limit=limit,
        )
        return legacy_cloud_history(payload)

    @app.get("/api/v1/deployments/{deployment_id}/cloud-chat/sessions/{session_id}/events/stream")
    async def stream_cloud_chat_events(
        request: Request,
        deployment_id: str,
        session_id: str,
        after_seq_id: int = Query(default=0, alias="afterSeqId", ge=0),
    ):
        """Stream canonical cloud events to the loopback browser.

        The public cloud control plane currently exposes cursor reads for this
        surface.  Keep that cursor in the Studio backend and present one SSE
        response to the browser, so assistant deltas arrive before the durable
        terminal message projection without exposing cloud credentials to JS.
        """

        history = ForwardCloudHistory(after_seq_id)
        # Negotiate the public forward contract before committing SSE headers.
        initial_page = await studio.cloud.list_cloud_chat_events(
            deployment_id, session_id=session_id, **history.query(),
        )
        initial_events, initial_has_more = history.accept(initial_page)

        async def event_stream() -> AsyncIterator[str]:
            events, has_more = initial_events, initial_has_more
            idle_polls = 0
            while not await request.is_disconnected():
                for event in events:
                    history.observe(event)
                    seq = cloud_event_sequence(event)
                    projected_event = dict(event)
                    conversation_item = _cloud_event_conversation_item(
                        event, session_id=session_id,
                    )
                    if conversation_item is not None:
                        projected_event["conversationItem"] = conversation_item
                    yield (
                        f"id: {seq}\n"
                        + "event: session.event\n"
                        + f"data: {json.dumps(projected_event, ensure_ascii=False)}\n\n"
                    )
                # Historical terminal events cannot truncate a later page/run.
                if not has_more and (history.terminal or history.deleted):
                    break
                if not has_more:
                    idle_polls = 0 if events else idle_polls + 1
                    if idle_polls and idle_polls % 20 == 0:
                        yield ": keepalive\n\n"
                    await asyncio.sleep(0.25)
                if await request.is_disconnected():
                    break
                page = await studio.cloud.list_cloud_chat_events(
                    deployment_id, session_id=session_id, **history.query(),
                )
                events, has_more = history.accept(page)

        return StreamingResponse(
            event_stream(),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )

    @app.delete(
        "/api/v1/deployments/{deployment_id}/cloud-chat/sessions/{session_id}",
        status_code=204,
    )
    async def delete_cloud_chat_session(deployment_id: str, session_id: str):
        await studio.cloud.delete_cloud_chat_session(deployment_id, session_id=session_id)
        return Response(status_code=204)

    @app.post(
        "/api/v1/deployments/{deployment_id}/cloud-chat/sessions/{session_id}/messages",
        status_code=202,
    )
    async def send_cloud_chat_message(
        deployment_id: str,
        session_id: str,
        payload: CloudChatMessageRequest,
    ):
        """Admit one cloud message through Server; response is a durable receipt."""

        return await studio.cloud.send_cloud_chat_message(
            deployment_id,
            session_id=session_id,
            content=payload.content,
            model=payload.model,
            model_options=payload.model_options,
            tool_approval_mode=payload.tool_approval_mode,
            collaboration_mode=payload.collaboration_mode,
            goal_objective=payload.goal_objective,
        )

    @app.post(
        "/api/v1/deployments/{deployment_id}/cloud-chat/sessions/{session_id}/messages/stream"
    )
    async def stream_cloud_chat_message(
        request: Request,
        deployment_id: str,
        session_id: str,
        payload: CloudChatMessageRequest,
    ):
        """Proxy one signed foreground RunAgent SSE response to loopback UI."""

        upstream = await studio.cloud.stream_cloud_chat_message(
            deployment_id,
            session_id=session_id,
            content=payload.content,
            model=payload.model,
            model_options=payload.model_options,
            tool_approval_mode=payload.tool_approval_mode,
            collaboration_mode=payload.collaboration_mode,
            goal_objective=payload.goal_objective,
        )

        async def proxy_stream() -> AsyncIterator[bytes]:
            try:
                while not await request.is_disconnected():
                    try:
                        chunk = await anext(upstream)
                    except StopAsyncIteration:
                        break
                    if await request.is_disconnected():
                        break
                    yield chunk
            finally:
                close = getattr(upstream, "aclose", None)
                if close is not None:
                    await close()

        return StreamingResponse(
            proxy_stream(),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"},
        )

    @app.post(
        "/api/v1/deployments/{deployment_id}/cloud-chat/sessions/{session_id}/interactions",
        status_code=202,
    )
    async def submit_cloud_chat_interaction(
        deployment_id: str,
        session_id: str,
        payload: CloudChatInteractionSubmitRequest,
    ):
        return await studio.cloud.submit_cloud_chat_interaction(
            deployment_id,
            session_id=session_id,
            run_id=payload.run_id,
            interaction_id=payload.interaction_id,
            expected_revision=payload.expected_revision,
            action=payload.action,
            response=payload.response,
            idempotency_key=payload.idempotency_key,
        )

    @app.post("/api/v1/deployments/{deployment_id}:rollback", status_code=202)
    async def rollback_deployment(
        deployment_id: str,
        payload: RollbackRequest,
        idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    ):
        return studio.submit_rollback(
            deployment_id,
            target_build_id=payload.target_build_id,
            idempotency_key=_require_idempotency_key(idempotency_key),
        )

    @app.get("/api/v1/operations/{operation_id}")
    async def get_operation(operation_id: str):
        runtime = studio.runtime_for_operation(operation_id)
        if runtime is None:
            raise StudioError("OPERATION_NOT_FOUND", "操作不存在", status_code=404)
        return runtime.operations.get(operation_id)

    @app.post("/api/v1/operations/{operation_id}:cancel")
    async def cancel_operation(operation_id: str):
        runtime = studio.runtime_for_operation(operation_id)
        if runtime is None:
            raise StudioError("OPERATION_NOT_FOUND", "操作不存在", status_code=404)
        return runtime.operations.cancel(operation_id)

    @app.get("/api/v1/operations/{operation_id}/events")
    async def operation_events(
        operation_id: str,
        request: Request,
        after: int = Query(default=0, ge=0),
    ):
        last = request.headers.get("Last-Event-ID")
        cursor = int(last) if last and last.isdigit() else after
        runtime = studio.runtime_for_operation(operation_id)
        if runtime is None:
            raise StudioError("OPERATION_NOT_FOUND", "操作不存在", status_code=404)
        events = runtime.operations.events(operation_id, after=cursor)
        if "application/json" in request.headers.get("Accept", ""):
            return {"items": events}
        return _sse(events)

    register_catalog_routes(
        app,
        studio,
        runtime_model_catalog=runtime_model_catalog,
    )
    register_a2a_routes(app, studio)
    register_memory_routes(app, studio)
    register_resource_connection_routes(app, studio)
    register_plugin_routes(app, studio)
    async def workspace_plugin_api(scope, receive, send):
        # The plugin registry belongs to the active workspace. Mounting the
        # initial service registry directly would keep lifecycle/routes pinned
        # to the first folder after a workspace switch.
        await studio.active.workspace_plugins.api(scope, receive, send)

    app.mount("/api/v1", workspace_plugin_api, name="workspace-plugin-api")

    from ksadk.studio.dsh_application import register_dsh_application

    register_dsh_application(
        app,
        studio,
        session_secret=session_secret,
        security_enabled=security_enabled,
        fallback_url="/studio-shell/",
    )

    return app
