"""Replay-safe authorization boundary for explicitly integrated LangGraph nodes."""

import logging
import os
from contextlib import asynccontextmanager, contextmanager
from contextvars import ContextVar

from .._callbacks import ResponseAttempt
from .._diagnostics import (
    declared_failure,
    remember_bearer,
    remember_business_result,
    safe_log,
    tool_diagnostic,
)
from .._errors import failure_details, failure_phase
from .._metadata import check_headers, outbound, preflight
from .._request import (
    capture_receipt,
    current_mcp_request_id,
    diagnostic_request_id,
    logged_call,
)
from .._wire import Exchange, invoke_tool, session_exchange
from ._concurrency import timed
from .client import BrokerError, MCPToolOutcomeUnknown

logger = logging.getLogger(__name__)

SCHEMA = "mcp.authorization/v1"
MARKER = "x-ksadk-mcp-authorization"

from ksadk._mcp_compat import tool_input_schema  # noqa: E402
_declaration = ContextVar("mcp_oauth_declaration", default=None)
_extension = ContextVar("mcp_oauth_extension", default=None)


def create_mcp_agent(
    model,
    *,
    mcp_servers=None,
    system_prompt="",
    read_only_tools=None,
    execution_policies=None,
    tools=(),
    max_tool_calls=12,
    checkpointer=None,
    include_env_mcp=None,
    request_metadata=None,
    on_mcp_response=None,
    on_mcp_body_chunk=None,
):
    """Build an opt-in LangGraph agent using named or platform-injected MCP connections.

    mcp_servers is a list of connection names, a name/description/options mapping,
    or None to automatically load platform-injected ``KSADK_MCP_SERVERS`` (both
    API Key HTTP/SSE and OAuth servers). Set ``include_env_mcp=True`` to merge
    platform-injected servers with explicit ``mcp_servers``.
    Tools are discovered only when the model needs a connection. No execution
    approval is added by default. execution_policies optionally maps connection
    and tool names to developer-supplied ToolPolicy values. YAML tool_policies
    remain optional additional argument constraints, enforced by call_mcp_tool.

    The returned graph uses the injected Kernel extension in either local Web
    or hosted mode. Construction performs no discovery, starts no callback
    server and does not configure storage, credentials or environment variables.
    Existing LangChain tools and an Agent-owned checkpointer can be supplied.
    """
    from ._agent import build_agent

    return build_agent(
        model,
        mcp_servers=mcp_servers,
        system_prompt=system_prompt,
        read_only_tools=read_only_tools,
        execution_policies=execution_policies,
        tools=tools,
        max_tool_calls=max_tool_calls,
        checkpointer=checkpointer,
        request_metadata=request_metadata,
        on_mcp_response=on_mcp_response,
        on_mcp_body_chunk=on_mcp_body_chunk,
        include_env_mcp=(mcp_servers is None) if include_env_mcp is None else bool(include_env_mcp),
    )


@contextmanager
def bind_declaration(declaration):
    token = _declaration.set(declaration)
    try:
        yield
    finally:
        _declaration.reset(token)


def current_declaration(name):
    declaration = _declaration.get()
    if not declaration or declaration["name"] != name:
        return None
    from copy import deepcopy

    # Resolve a confidential client's environment reference only at the private
    # Broker boundary. The object and ToolMessage artifacts contain no secret.
    value = deepcopy(declaration)
    secret_env = value["oauth"].pop("client_secret_env", None)
    if secret_env:
        secret = os.getenv(secret_env)
        if not secret:
            raise BrokerError("MCP_CLIENT_SECRET_MISSING")
        value["oauth"]["client_secret"] = secret
    return value


@contextmanager
def bind_oauth_extension(extension):
    token = _extension.set(extension)
    try:
        yield
    finally:
        _extension.reset(token)


def classify_mcp_error(error):
    if isinstance(error, BrokerError):
        return error.code
    import httpx
    from ksadk._mcp_compat import httpx_module

    children = getattr(error, "exceptions", ())
    for child in children:
        code = classify_mcp_error(child)
        if code != "CONNECTION_FAILED":
            return code
    if isinstance(error, (httpx.HTTPStatusError, httpx_module().HTTPStatusError)):
        challenge = error.response.headers.get("WWW-Authenticate", "")
        if error.response.status_code == 403:
            return (
                "INSUFFICIENT_SCOPE"
                if "insufficient_scope" in challenge
                else "BUSINESS_PERMISSION_DENIED"
            )
        if error.response.status_code == 401:
            return "REAUTHORIZATION_REQUIRED"
    return "CONNECTION_FAILED"


@asynccontextmanager
async def connect(credential):
    from mcp import ClientSession

    from ksadk._mcp_compat import streamable_http
    from .transport import http_client_factory

    from .resource_headers import resolve_resource_headers

    static = resolve_resource_headers(credential)
    for value in static.values():
        remember_bearer(value)
    remember_bearer(credential.get("access_token"))
    exchange = Exchange()
    async with http_client_factory(credential)(
        headers={**static, "Authorization": "Bearer " + credential["access_token"]},
        timeout=30,
    ) as http_client:
        http_client.event_hooks["request"].append(exchange.request)
        http_client.event_hooks["response"].append(exchange.response)
        try:
            async with streamable_http(
                credential["resource"], http_client=http_client,
            ) as (read, write):
                async with ClientSession(read, write) as session:
                    session._ksadk_exchange = exchange
                    exchange.resource_headers = static
                    with timed("initialize"):
                        hello = await session.initialize()
                    exchange.phase = "catalog"
                    exchange.status = None
                    # Only stateless servers with fixed listings can share
                    # concurrent discovery. Preserve per-session MCP validation.
                    tools = getattr(getattr(hello, "capabilities", None), "tools", None)
                    if (
                        not static
                        and not exchange.stateful
                        and tools is not None
                        and not getattr(tools, "list_changed", getattr(tools, "listChanged", False))
                        and callable(getattr(session, "_absorb_tool_listing", None))
                    ):
                        session._ksadk_catalog_protocol = getattr(
                            hello, "protocol_version", None
                        ) or getattr(hello, "protocolVersion", None)
                    yield session
        except Exception as exc:
            exchange.check_failure(exc)
            if exchange.phase in {"initialize", "catalog"}:
                if exchange.denial:
                    raise BrokerError(
                        exchange.denial,
                        phase=exchange.phase,
                        reason="HTTP_STATUS",
                        http_status=exchange.status,
                    ) from None
                if exchange.phase == "initialize" and not isinstance(exc, BrokerError):
                    details = failure_details(exc, exchange.status)
                    code = "MCP_TOOL_FAILED" if "rpc_code" in details else classify_mcp_error(exc)
                    raise BrokerError(code, phase=exchange.phase, **details) from None
            raise


async def prepare_connection(client, wait_id):
    credential = await client.credential(wait_id)
    try:
        async with connect(credential) as session:
            tools = await _catalog(session, credential)
            if not tools:
                raise BrokerError("TOOLS_EMPTY")
    except Exception as exc:
        code = classify_mcp_error(exc)
        if code in {"REAUTHORIZATION_REQUIRED", "INSUFFICIENT_SCOPE"}:
            if isinstance(exc, BrokerError):
                exc.rejected_grant_version = credential["grant_version"]
                raise
            raise BrokerError(
                code,
                rejected_grant_version=credential["grant_version"],
                phase="prepare_connection",
                **failure_details(exc),
            ) from None
        if isinstance(exc, BrokerError):
            raise
        raise BrokerError(code, phase="prepare_connection", **failure_details(exc)) from None


def require_wait_checkpoint(*, hosted: bool):
    from langgraph.config import get_config
    from ksadk.runners.langgraph_runner import LangGraphRunner

    saver = get_config()["configurable"].get("__pregel_checkpointer")
    capability = LangGraphRunner.checkpoint_capability_for_saver(saver)
    if not capability["Durable"] or (hosted and not capability["SharedAcrossPods"]):
        raise BrokerError(
            "MCP_OAUTH_CHECKPOINT_REQUIRED: configure a durable LangGraph checkpointer "
            "or enable KSADK_LANGGRAPH_AUTO_CHECKPOINT=1. Hosted Agents can reuse "
            "their PostgreSQL session database."
        )


async def _authorized_credential(
    config_id, request_key, *, rejected_grant_version=None, force_wait=False
):
    from langgraph.types import interrupt

    from ksadk.events.run_authority import current_run_event_authority

    extension = _extension.get()
    authority = current_run_event_authority()
    if extension is None or authority is None:
        if os.getenv("AGENT_RUNTIME_ID"):
            if os.getenv("KSADK_ENABLE_KERNEL", "").strip().lower() not in {"1", "true", "on", "yes"}:
                raise BrokerError("MCP_OAUTH_KERNEL_REQUIRED: 请在发布环境变量中设置 KSADK_ENABLE_KERNEL=1。")
            if not os.getenv("KSADK_MCP_OAUTH_PROJECTION"):
                raise BrokerError("MCP_OAUTH_BROKER_UNAVAILABLE: 请联系平台启用此版本的 OAuth Broker。")
        raise BrokerError("MCP_OAUTH_RUNTIME_UNSUPPORTED: use an SDK Runtime with the MCP OAuth extension")
    lookup = getattr(extension, "lookup_credential", None)
    if lookup is not None and not force_wait:
        with failure_phase("lookup_credential"):
            status = await lookup(
                authority.run_id,
                config_id,
                request_key,
                rejected_grant_version=rejected_grant_version,
            )
        if status.get("status") == "authorized":
            return {**status["credential"], "_direct": True}
    with failure_phase("ensure_authorization"):
        wait = await extension.ensure_authorization(authority.run_id, config_id, request_key)
    if wait["status"] in {"cancelled", "expired", "failed"}:
        raise BrokerError(wait.get("error") or "WAIT_NOT_ACTIONABLE", phase="ensure_authorization")
    answer = interrupt(
        {
            "kind": "external_authorization",
            "schema": SCHEMA,
            "wait_id": wait["wait_id"],
            "prompt": "需要授权 MCP 服务",
        }
    )
    # Only the extension's durable completion reservation can authorize
    # this value. A public resume(True) is not proof of user consent.
    if not isinstance(answer, dict) or answer.get("wait_id") != wait["wait_id"]:
        raise BrokerError("AUTHORIZATION_COMPLETION_REQUIRED")
    await extension.require_completion(wait["wait_id"], authority.run_id, answer.get("revision"))
    return await extension.client.credential(wait["wait_id"])


async def _shared_page(reads, scope, session, cursor):
    from copy import deepcopy

    from ksadk._mcp_compat import list_tools_page

    async def fetch():
        return session, await list_tools_page(session, cursor)

    owner, listing = await reads.read(("catalog", scope, cursor), fetch)
    if owner is session:
        return listing
    # MCP 2.x derives output validators and parameter headers from each page.
    # Older clients without this hook use normal discovery. Never hand a
    # follower another session's mutable tool objects.
    try:
        return session._absorb_tool_listing(
            deepcopy(listing), complete=cursor is None and not listing.next_cursor
        )
    except (AttributeError, TypeError):
        return await list_tools_page(session, cursor)


async def _catalog(session, credential):
    """Read all catalog pages and apply the immutable connection filter."""
    from ksadk._mcp_compat import list_tools_page
    from ksadk.events.run_authority import current_run_event_authority

    from .security import digest

    allowed = credential.get("allowed_tools", [])
    reads = getattr(_extension.get(), "_reads", None)
    protocol = getattr(session, "_ksadk_catalog_protocol", None)
    scope = None
    if (
        reads is not None
        and isinstance(protocol, str)
        and not credential.get("resource_headers")
        and not credential.get("resource_headers_env")
        and credential.get("_direct")
        and credential.get("access_token")
        and credential.get("grant_version") is not None
    ):
        # A digest keeps credentials out of the key. Different grants, runs,
        # scopes, policies and protocols must never borrow each other's tools.
        run = current_run_event_authority()
        if run is not None:
            scope = digest([run.run_id, protocol, credential])
    tools, cursors = {}, set()
    cursor = None
    while True:
        # mcp 2.x 的 `list_tools` 不接受 `cursor` 关键字（改成
        # `params=PaginatedRequestParams(cursor=...)`），用兼容层统一。
        with timed("list_tools"):
            if scope is None:
                page = await list_tools_page(session, cursor)
            else:
                page = await _shared_page(reads, scope, session, cursor)
        for tool in page.tools:
            if not allowed or tool.name in allowed:
                if tool.name in tools:
                    raise BrokerError("MCP_TOOL_CATALOG_INVALID")
                tools[tool.name] = tool
        cursor = getattr(page, 'next_cursor', None) or getattr(page, 'nextCursor', None)
        if not cursor:
            return tools
        if cursor in cursors or len(cursors) >= 100:
            raise BrokerError("MCP_TOOL_CATALOG_INVALID")
        cursors.add(cursor)


@asynccontextmanager
async def _tool_session(config_id, request_key, credential):
    """Retry access checks only before handing a live session to a business tool."""
    from langgraph.errors import GraphInterrupt

    while True:
        handed_off = False
        completed = False
        exchange = None
        try:
            async with connect(credential) as session:
                exchange = session_exchange(session)
                catalog = await _catalog(session, credential)
                if not catalog:
                    raise BrokerError("TOOLS_EMPTY")
                if exchange:
                    exchange.ready()
                handed_off = True
                yield session, catalog, credential
                completed = True
            return
        except (GraphInterrupt, MCPToolOutcomeUnknown):
            raise
        except Exception as exc:
            if isinstance(exc, BaseExceptionGroup) and exc.subgroup(
                (GraphInterrupt, MCPToolOutcomeUnknown)
            ):
                # MCP task groups can wrap a replayed dispatch claim on exit.
                # Keep its typed outcome without dropping concurrent failures.
                cause = exc
                while isinstance(cause, BaseExceptionGroup) and len(cause.exceptions) == 1:
                    cause = cause.exceptions[0]
                if isinstance(cause, MCPToolOutcomeUnknown):
                    raise cause from None
                raise
            if completed:
                # Session teardown cannot invalidate an already recorded reply.
                safe_log(
                    logger,
                    logging.WARNING,
                    "MCP phase=teardown request_id=%s",
                    diagnostic_request_id(current_mcp_request_id()),
                )
                return
            while isinstance(exc, BaseExceptionGroup) and len(exc.exceptions) == 1:
                exc = exc.exceptions[0]
            if isinstance(exc, BrokerError):
                failure = exc
            else:
                details = failure_details(
                    exc,
                    exchange.status if exchange else None,
                    exchange.evidence if exchange else None,
                )
                code = "MCP_TOOL_FAILED" if "rpc_code" in details else classify_mcp_error(exc)
                failure = BrokerError(code, **details)
            reason = failure.code
            if not handed_off and failure.phase is None:
                failure.phase = "catalog" if exchange else "connect"
            if handed_off or not credential.get("_direct") or failure.rpc_code is not None:
                raise failure from None
        if reason in {"REAUTHORIZATION_REQUIRED", "INSUFFICIENT_SCOPE"}:
            credential = await _authorized_credential(
                config_id, request_key, rejected_grant_version=credential["grant_version"]
            )
        elif reason in {"CONNECTION_FAILED", "TOOLS_EMPTY"}:
            # Keep the grant. Retry connection on the original task.
            credential = await _authorized_credential(config_id, request_key, force_wait=True)
        else:
            raise failure from None


async def list_mcp_tools(config_id: str, *, request_key: str, request_id: str | None = None):
    """Authorize on demand and return MCP tool names, descriptions and schemas.

    Call from a separate graph node before invoking the model. The returned
    JSON contains no credential/connection handles and can be checkpointed.
    Convert each inputSchema to a model tool's parameters when binding tools.
    request_key must remain stable when this node resumes after authorization.
    """
    with logged_call(config_id, "tools.list", request_id=request_id, request_key=request_key):
        credential = await _authorized_credential(config_id, request_key)
        async with _tool_session(config_id, request_key, credential) as (_, tools, _):
            return [
                {
                    "name": tool.name,
                    "description": tool.description or "",
                    "inputSchema": tool_input_schema(tool),
                }
                for tool in tools.values()
            ]


async def call_mcp_tool(
    config_id: str,
    tool: str,
    arguments: dict,
    *,
    request_key: str,
    policy=None,
    raise_on_error: bool = True,
    request_id: str | None = None,
    request_headers: dict[str, str] | None = None,
    request_meta: dict | None = None,
    on_mcp_response=None,
    on_mcp_body_chunk=None,
):
    """Execute a model-selected call in its own checkpointed graph node.

    Use the persisted model tool-call ID as request_key, not a new random UUID
    on replay. Execution approval is added only by an explicit policy. Optional
    Broker tool_policies constrain arguments; input validation also uses the
    provider's current inputSchema. raise_on_error=False lets an agent feed
    MCP tool errors back to the model for correction. request_id is optional
    HTTP/log correlation only. It never replaces the durable request_key.
    """
    with logged_call(
        config_id, tool, request_id=request_id, request_key=request_key, arguments=arguments
    ) as call:
        fields = outbound(config_id, tool, request_headers, request_meta, call.request_id)
        opts = {}
        if fields or on_mcp_response is not None or on_mcp_body_chunk is not None:
            opts = {"fields": fields, "on_mcp_response": on_mcp_response,
                    "on_mcp_body_chunk": on_mcp_body_chunk}
        result = await _call_mcp_tool(config_id, tool, arguments, request_key, policy, call, **opts)
        if result.get("isError"):
            if call.replayed:
                # Old/custom ledgers may only have the original, unfiltered body.
                # Never reconstruct a public error from it after credential rotation.
                call.tool_error = call.replay_message or "MCP_TOOL_FAILED"
            else:
                call.diagnostic = call.diagnostic or tool_diagnostic(result)
                call.tool_error = call.diagnostic["message"]
            if raise_on_error:
                raise BrokerError(
                    "MCP_TOOL_FAILED",
                    request_id=call.original_request_id,
                    phase="call_tool",
                    reason="TOOL_ERROR",
                    tool_message=call.tool_error,
                    diagnostic=call.diagnostic,
                )
        elif not call.replayed and (call.reason == "BUSINESS_ERROR" or declared_failure(result)):
            remember_business_result(result)
            call.diagnostic = call.diagnostic or tool_diagnostic(result, is_error=False)
            call.tool_error = call.diagnostic["message"]
            call.reason = "BUSINESS_ERROR"
        return result


async def _call_mcp_tool(
    config_id, tool, arguments, request_key, policy, call, *,
    fields=None, on_mcp_response=None, on_mcp_body_chunk=None,
):
    from ksadk.events.run_authority import current_run_event_authority

    from .security import digest

    credential = await _authorized_credential(config_id, request_key)
    run_id = current_run_event_authority().run_id
    extension = _extension.get()
    with failure_phase("validate"):
        validate_tool_arguments(credential, tool, arguments)
        require_tool_approval(tool, arguments, policy)
    # A resumed node obtains a fresh credential above; no open MCP connection
    # survives the approval interrupt.
    while True:
        if fields and (
            credential.get("resource_headers") or credential.get("resource_headers_env")
        ):
            from .resource_headers import resolve_resource_headers

            check_headers(fields, resolve_resource_headers(credential))
        dispatched = False
        seen = None
        exchange = None
        phase = "connect"
        result = None
        try:
            async with _tool_session(config_id, request_key, credential) as (
                session, catalog, credential,
            ):
                phase = "validate"
                if tool not in catalog:
                    raise BrokerError("MCP_TOOL_UNAVAILABLE")
                validate_input_schema(tool_input_schema(catalog[tool]), arguments)
                exchange = session_exchange(session)
                if fields is not None and exchange is None:
                    raise BrokerError("MCP_REQUEST_METADATA_UNSUPPORTED")
                preflight(session, fields, getattr(exchange, "resource_headers", {}))
                call_digest = digest([credential["config_ref"], tool, arguments])
                phase = "claim_dispatch"
                with timed("claim_dispatch"), capture_receipt(call):
                    result = await extension.claim_dispatch(run_id, request_key, call_digest)
                call.replayed = result is not None
                if result is None:
                    dispatched = True
                    call.attempt += 1
                    phase = "call_tool"
                    if exchange:
                        exchange.begin(tool, fields=fields)
                    if on_mcp_response is not None or on_mcp_body_chunk is not None:
                        seen = ResponseAttempt(
                            exchange, request_id=call.request_id, attempt=call.attempt,
                            on_mcp_response=on_mcp_response, on_mcp_body_chunk=on_mcp_body_chunk,
                        )
                    try:
                        with timed("call_tool"):
                            reply = await invoke_tool(session, tool, arguments)
                            call.http_status = exchange.status if exchange else None
                        phase = "serialize_reply"
                        result = reply.model_dump(mode="json", by_alias=True)
                        phase = "save_receipt"
                        with timed("finish_dispatch"):
                            await extension.finish_dispatch(
                                run_id, request_key, call_digest, result
                            )
                    except Exception as error:
                        # Leave the sanitized provider message to the outer call log.
                        status = exchange.status if exchange else None
                        if status and exchange.evidence is not None:
                            code = failure_details(error, status, exchange.evidence).get("rpc_code")
                        else:
                            code = getattr(getattr(error, "error", None), "code", None)
                        safe_log(
                            logger,
                            logging.WARNING,
                            "OAuth MCP dispatch failed phase=%s rpc=%s request_id=%s",
                            phase,
                            code if type(code) is int and -32768 <= code <= -32000 else "unknown",
                            diagnostic_request_id(current_mcp_request_id()),
                        )
                        raise
        except MCPToolOutcomeUnknown:
            # A concurrent ledger transition may remove the slot before the
            # final UPDATE. This attempt still received a real response.
            if seen:
                await seen.deliver(result)
            raise
        except BrokerError as exc:
            if not dispatched:
                exc.phase = exc.phase or phase
                raise
            # Streamable HTTP can report a lost reply when exiting its task group.
            # Cover both the call and teardown, including a failed durable receipt.
            # Never release on a code from a previous POST, teardown or local exception.
            rejection = exchange.rejected_call if exchange and phase == "call_tool" else None
            if not rejection or result is not None:
                failure = MCPToolOutcomeUnknown(
                    request_id=current_mcp_request_id(),
                    phase=phase,
                    reason={
                        "save_receipt": "RECEIPT_UNCONFIRMED",
                        "serialize_reply": "SERIALIZATION_FAILED",
                    }.get(phase, exc.reason or "UNKNOWN"),
                    http_status=exc.http_status,
                    rpc_code=exc.rpc_code,
                    rpc_message=exc.rpc_message,
                    rpc_data=exc.rpc_data,
                    diagnostic=exc.diagnostic,
                )
                record = getattr(extension, "record_dispatch_error", None)
                if phase == "call_tool" and callable(record):
                    try:
                        await record(run_id, request_key, call_digest, failure)
                    except Exception as storage_error:
                        # Never mask the provider failure or release its claim.
                        safe_log(
                            logger,
                            logging.WARNING,
                            "MCP error summary unavailable request_id=%s error=%s",
                            diagnostic_request_id(failure.request_id),
                            type(storage_error).__name__,
                        )
                if seen:
                    await seen.deliver(result)
                raise failure from None
            try:
                await extension.release_declined_dispatch(run_id, request_key, call_digest)
            except Exception:
                raise MCPToolOutcomeUnknown(
                    phase="release_declined_dispatch", reason="RELEASE_UNCONFIRMED"
                ) from None
            finally:
                if seen:
                    await seen.deliver()
            if rejection == "BUSINESS_PERMISSION_DENIED" or not credential.get("_direct"):
                raise BrokerError(
                    rejection,
                    phase="call_tool",
                    reason="HTTP_STATUS",
                    http_status=exchange.status,
                    **(exchange.evidence or {}),
                ) from None
            if exchange.evidence:
                call.report_rejection(config_id, tool, rejection, exchange)
            # The provider explicitly declined this grant. No business call ran.
            credential = await _authorized_credential(
                config_id, request_key, rejected_grant_version=credential["grant_version"]
            )
            continue
        bound = exchange.take_bound_result() if exchange else None
        marked = seen and await seen.deliver(result)
        if not call.replayed:
            protocol_error = result.get("isError") is True
            if not protocol_error and (marked or declared_failure(bound)):
                call.reason = "BUSINESS_ERROR"
            if bound and (protocol_error or call.reason == "BUSINESS_ERROR"):
                call.diagnostic = tool_diagnostic(bound, is_error=protocol_error)
        return result


def require_tool_approval(tool, arguments, policy=None):
    # OAuth controls service access. Only an explicit application policy may
    # add execution approval; do not infer risk from the authentication mode.
    if policy is None:
        return
    from langgraph.types import interrupt

    from ksadk.tools.gateway import ToolGateway

    gateway = ToolGateway({tool: policy})
    decision = gateway.invoke(tool, lambda: True)
    if isinstance(decision, dict) and decision.get("approval_required"):
        approval = interrupt(
            {
                "kind": "approval",
                "tool_name": tool,
                "name": tool,
                "args": arguments,
                "action_requests": [{"name": tool, "args": arguments}],
                "review_configs": [
                    {"action_name": tool, "allowed_decisions": ["approve", "reject"]}
                ],
            }
        )
        if not isinstance(approval, dict) or approval.get("decisions") != [{"type": "approve"}]:
            raise BrokerError("TOOL_APPROVAL_DENIED")


def validate_tool_arguments(credential, tool, arguments):
    """Rules come from the Broker's immutable Agent version, not the model."""
    from jsonschema import Draft202012Validator

    allowed = credential.get("allowed_tools", [])
    if allowed and tool not in allowed:
        raise BrokerError("MCP_TOOL_NOT_ALLOWED")
    schema = credential.get("tool_policies", {}).get(tool)
    if schema is not None and not Draft202012Validator(schema).is_valid(arguments):
        # Never include arguments or validation details in a public error.
        raise BrokerError("MCP_TOOL_ARGUMENTS_NOT_ALLOWED")


def validate_input_schema(schema, arguments):
    """Validate the MCP schema without fetching external JSON Schema refs."""
    from jsonschema import Draft202012Validator
    from referencing import Registry

    try:
        Draft202012Validator.check_schema(schema)
        valid = Draft202012Validator(schema, registry=Registry()).is_valid(arguments)
    except Exception:
        raise BrokerError("MCP_TOOL_SCHEMA_INVALID") from None
    if not valid:
        raise BrokerError("MCP_TOOL_INPUT_INVALID")
