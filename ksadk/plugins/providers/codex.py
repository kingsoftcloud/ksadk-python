"""Runtime-native Codex AgentProvider for the controlled PluginHost.

The provider only projects an immutable AgentBundle into the existing Codex
RuntimeAdapter/RuntimeExecutor conversation path.  Canonical SessionEvents and
native thread continuation remain owned by that path; no provider-local event
stream or transcript is created here.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from pathlib import Path, PurePosixPath
from typing import Any
from urllib.parse import urlparse

from ksadk.plugins.bundle import ResolvedPluginBundle
from ksadk.plugins.contracts import CompositionProfile, PluginManifest
from ksadk.plugins.host import PluginExecutionContext, PluginHostError
from ksadk.plugins.providers.codex_native import codex_runtime_registry
from ksadk.plugins.providers.mcp_projection import (
    MCPProjectionLease,
    project_mcp_capabilities,
)
from ksadk.runtime import (
    RuntimeExecutor,
    RuntimeLaunchContext,
    RuntimeServices,
)
from ksadk.runtime.conversation_execution import invoke_runtime_conversation_once
from ksadk.sessions import create_session_service
from ksadk.sessions.base import BaseSessionService


@dataclass(frozen=True)
class CodexProviderInventory:
    provider: str
    model: str
    mcp_servers: tuple[str, ...]
    skills: tuple[str, ...]


@dataclass(frozen=True)
class CodexTurnRequest:
    user_id: str
    session_id: str | None
    messages: tuple[Mapping[str, Any], ...]
    request_metadata: Mapping[str, Any] | None = None
    invocation_id: str | None = None
    model: str | None = None
    collaboration_mode: str | None = None
    goal_objective: str | None = None

    @classmethod
    def parse(cls, value: Any) -> "CodexTurnRequest":
        if isinstance(value, cls):
            return value
        if not isinstance(value, Mapping):
            raise PluginHostError("codex_input_invalid", "Codex input must be an object")
        allowed_fields = {
            "user_id",
            "userId",
            "session_id",
            "sessionId",
            "messages",
            "input",
            "request_metadata",
            "requestMetadata",
            "invocation_id",
            "invocationId",
            "model",
            "collaboration_mode",
            "collaborationMode",
            "goal_objective",
            "goalObjective",
        }
        unsupported = sorted(str(field) for field in value if field not in allowed_fields)
        if unsupported:
            raise PluginHostError(
                "codex_input_unsupported",
                "Codex input contains undeclared fields: " + ", ".join(unsupported),
            )
        _reject_aliased_duplicates(
            value,
            ("user_id", "userId"),
            ("session_id", "sessionId"),
            ("request_metadata", "requestMetadata"),
            ("invocation_id", "invocationId"),
            ("collaboration_mode", "collaborationMode"),
            ("goal_objective", "goalObjective"),
        )
        if "messages" in value and "input" in value:
            raise PluginHostError(
                "codex_input_invalid",
                "Codex input must use exactly one of messages or input",
            )
        user_id = str(value.get("user_id") or value.get("userId") or "").strip()
        if not user_id:
            raise PluginHostError("codex_input_invalid", "Codex input requires user_id")
        raw_messages = value.get("messages")
        if raw_messages is None and value.get("input") is not None:
            raw_messages = ({"role": "user", "content": value.get("input")},)
        if not isinstance(raw_messages, Sequence) or isinstance(raw_messages, (str, bytes)):
            raise PluginHostError("codex_input_invalid", "Codex input requires messages")
        messages: list[Mapping[str, Any]] = []
        for index, message in enumerate(raw_messages):
            if not isinstance(message, Mapping):
                raise PluginHostError(
                    "codex_input_invalid", f"Codex messages[{index}] must be an object"
                )
            role = str(message.get("role") or "").strip()
            if role not in {"system", "user", "assistant", "tool"}:
                raise PluginHostError(
                    "codex_input_invalid",
                    f"Codex messages[{index}] has unsupported role {role!r}",
                )
            messages.append(dict(message))
        if not messages or messages[-1].get("role") != "user":
            raise PluginHostError("codex_input_invalid", "Codex turn must end with a user message")
        metadata = value.get("request_metadata") or value.get("requestMetadata")
        if metadata is not None and not isinstance(metadata, Mapping):
            raise PluginHostError("codex_input_invalid", "request_metadata must be an object")
        session_id = str(value.get("session_id") or value.get("sessionId") or "").strip()
        invocation_id = str(value.get("invocation_id") or value.get("invocationId") or "").strip()
        if len(invocation_id) > 256:
            raise PluginHostError(
                "codex_input_invalid", "Codex invocation_id exceeds 256 characters"
            )
        model = str(value.get("model") or "").strip()
        if len(model) > 256:
            raise PluginHostError("codex_input_invalid", "Codex model exceeds 256 characters")
        collaboration_mode = (
            str(value.get("collaboration_mode") or value.get("collaborationMode") or "")
            .strip()
            .lower()
        )
        if collaboration_mode and collaboration_mode not in {"default", "plan"}:
            raise PluginHostError(
                "codex_input_unsupported",
                "Codex collaboration_mode must be default or plan",
            )
        goal_objective = str(
            value.get("goal_objective") or value.get("goalObjective") or ""
        ).strip()
        if len(goal_objective) > 4096:
            raise PluginHostError(
                "codex_input_invalid", "Codex goal_objective exceeds 4096 characters"
            )
        return cls(
            user_id=user_id,
            session_id=session_id or None,
            messages=tuple(messages),
            request_metadata=dict(metadata) if metadata is not None else None,
            invocation_id=invocation_id or None,
            model=model or None,
            collaboration_mode=collaboration_mode or None,
            goal_objective=goal_objective or None,
        )


@dataclass(frozen=True)
class CodexTurnResult:
    session_id: str
    output_text: str
    usage: Mapping[str, Any]
    metadata: Mapping[str, Any]
    inventory: CodexProviderInventory


@dataclass(frozen=True)
class _CodexBundleConfig:
    model: str
    allowed_models: tuple[str, ...]
    prompt: str
    project_dir: Path
    launch_config: Mapping[str, Any]
    inventory: CodexProviderInventory


class CodexAgentProviderRuntime:
    """ExecutableAgentProvider that preserves Codex native loop ownership."""

    def __init__(
        self,
        *,
        plugin_id: str,
        session_service: BaseSessionService,
        codex_client_factory: Callable[..., Any] | None,
        credential_resolver: Any = None,
        runtime_state_root: Path | None = None,
        local_launch_resolver: Callable[..., RuntimeLaunchContext | None] | None = None,
        runtime_executor: RuntimeExecutor | None = None,
        managed_a2a_bootstrap: Any = None,
    ) -> None:
        self._plugin_id = plugin_id
        self._session_service = session_service
        self._client_factory = codex_client_factory
        self._credentials = credential_resolver
        self._runtime_state_root = runtime_state_root
        self._local_launch_resolver = local_launch_resolver
        self._runtime_executor = runtime_executor
        self._managed_a2a_bootstrap = managed_a2a_bootstrap
        self._ready = False
        self._disposed = False
        self._last_activation: CodexAgentActivation | None = None

    @property
    def disposed(self) -> bool:
        return self._disposed

    @property
    def last_activation(self) -> "CodexAgentActivation | None":
        return self._last_activation

    async def start(self) -> None:
        if self._disposed:
            raise RuntimeError("Codex provider is disposed")
        self._ready = True

    async def health(self) -> bool:
        return self._ready and not self._disposed

    async def drain(self) -> None:
        self._ready = False

    async def dispose(self) -> None:
        self._ready = False
        self._disposed = True

    async def prepare(
        self,
        bundle: ResolvedPluginBundle,
        *,
        capabilities: PluginExecutionContext,
    ) -> "CodexAgentActivation":
        if not self._ready or self._disposed:
            raise PluginHostError("codex_provider_unavailable", "Codex provider is not ready")
        _reject_external_execution(bundle, capabilities)
        projection = await project_mcp_capabilities(
            capabilities,
            bundle,
            activation_only=True,
        )
        marker = bundle.composition.profile.agent_provider.config.get("studioManifestDigest")
        launch = self._local_launch_resolver(bundle) if self._local_launch_resolver else None
        if marker is not None and launch is None:
            await projection.aclose()
            raise PluginHostError("codex_local_build_required", "Local Codex Build is unavailable")
        try:
            config = _with_projected_mcp(
                _resolve_bundle_config(
                    bundle,
                    plugin_id=self._plugin_id,
                    credential_resolver=self._credentials,
                    runtime_state_root=self._runtime_state_root,
                    local_launch=launch,
                ),
                projection,
            )
            activation = CodexAgentActivation(
                bundle=bundle,
                config=config,
                session_service=self._session_service,
                codex_client_factory=self._client_factory,
                mcp_projection=projection,
                runtime_executor=self._runtime_executor,
                managed_a2a_bootstrap=self._managed_a2a_bootstrap,
            )
        except BaseException:
            await projection.aclose()
            raise
        self._last_activation = activation
        return activation


class CodexAgentProviderFactory:
    def __init__(
        self,
        *,
        session_service: BaseSessionService | None = None,
        codex_client_factory: Callable[..., Any] | None = None,
        credential_resolver: Any = None,
    ) -> None:
        self._session_service = session_service
        self._client_factory = codex_client_factory
        self._credentials = credential_resolver
        self.runtime: CodexAgentProviderRuntime | None = None

    async def stage(
        self,
        manifest: PluginManifest,
        *,
        profile: CompositionProfile,
        services: Mapping[str, Any],
    ) -> CodexAgentProviderRuntime:
        del profile
        service = self._session_service or services.get("session_service")
        if service is None:
            service = create_session_service(backend="memory")
        if not isinstance(service, BaseSessionService):
            raise PluginHostError(
                "codex_session_service_invalid",
                "Codex provider requires a BaseSessionService",
            )
        client_factory = self._client_factory or services.get("codex_client_factory")
        credentials = self._credentials or services.get("credential_resolver")
        raw_state_root = services.get("runtime_state_root")
        runtime_state_root = (
            Path(str(raw_state_root)).expanduser().resolve() if raw_state_root is not None else None
        )
        runtime_executor = services.get("runtime_executor")
        if runtime_executor is not None and not isinstance(runtime_executor, RuntimeExecutor):
            raise PluginHostError(
                "codex_runtime_executor_invalid",
                "Codex provider requires a RuntimeExecutor",
            )
        self.runtime = CodexAgentProviderRuntime(
            plugin_id=manifest.metadata.id,
            session_service=service,
            codex_client_factory=client_factory,
            credential_resolver=credentials,
            runtime_state_root=runtime_state_root,
            local_launch_resolver=services.get("codex_local_launch_resolver"),
            runtime_executor=runtime_executor,
            managed_a2a_bootstrap=services.get("managed_a2a_bootstrap"),
        )
        return self.runtime


class CodexAgentActivation:
    def __init__(
        self,
        *,
        bundle: ResolvedPluginBundle,
        config: _CodexBundleConfig,
        session_service: BaseSessionService,
        codex_client_factory: Callable[..., Any] | None,
        mcp_projection: MCPProjectionLease,
        runtime_executor: RuntimeExecutor | None = None,
        managed_a2a_bootstrap: Any = None,
    ) -> None:
        self._bundle = bundle
        self._config = config
        self._session_service = session_service
        self._mcp_projection = mcp_projection
        self._executor = runtime_executor or RuntimeExecutor(codex_runtime_registry())
        self._launch_context = RuntimeLaunchContext(
            runtime_type="codex",
            project_dir=config.project_dir,
            config=config.launch_config,
            services=RuntimeServices(codex_client_factory=codex_client_factory,
                                     managed_a2a_bootstrap=managed_a2a_bootstrap),
        )
        self._ready = False
        self._disposed = False
        self._kernel_adapters: list[Any] = []

    @property
    def disposed(self) -> bool:
        return self._disposed

    async def start(self) -> None:
        if self._disposed:
            raise RuntimeError("Codex activation is disposed")
        self._ready = True

    async def health(self) -> bool:
        return self._ready and not self._disposed

    async def execute(self, request: Any) -> CodexTurnResult:
        if not self._ready or self._disposed:
            raise PluginHostError("codex_activation_unavailable", "Codex activation is not ready")
        turn = CodexTurnRequest.parse(request)
        selected_model = turn.model or self._config.model
        if selected_model not in self._config.allowed_models:
            raise PluginHostError(
                "codex_model_unsupported",
                f"Codex model {selected_model!r} is not declared by the immutable Bundle",
            )
        launch_context = self._turn_launch_context(turn)
        preparation = await self._executor.prepare_start(launch_context)
        session_id, result = await invoke_runtime_conversation_once(
            executor=self._executor,
            launch_context=launch_context,
            agent_id=self._bundle.manifest.agent_id,
            user_id=turn.user_id,
            messages=[dict(item) for item in turn.messages],
            session_id=turn.session_id,
            model=selected_model,
            instructions=self._config.prompt,
            request_metadata=turn.request_metadata,
            invocation_id=turn.invocation_id,
            session_service_provider=lambda: self._session_service,
            runtime_preparation=preparation,
        )
        return CodexTurnResult(
            session_id=session_id,
            output_text=str(result.get("output_text") or ""),
            usage=dict(result.get("usage") or {}),
            metadata=dict(result.get("metadata") or {}),
            inventory=CodexProviderInventory(
                provider=self._config.inventory.provider,
                model=selected_model,
                mcp_servers=self._config.inventory.mcp_servers,
                skills=self._config.inventory.skills,
            ),
        )

    def runtime_adapter(self) -> Any:
        """Create one activation-owned native adapter for AgentKernel.

        Each Kernel command receives a fresh App Server transport. Durable
        SessionEvent metadata reconnects the next command to the same Codex
        Thread, while retaining adapters here lets activation disposal close a
        command that is still active during Profile drain.
        """

        if not self._ready or self._disposed:
            raise PluginHostError("codex_activation_unavailable", "Codex activation is not ready")
        adapter = self._executor.create_adapter(self._launch_context)
        self._kernel_adapters.append(adapter)
        return adapter

    def _turn_launch_context(self, turn: CodexTurnRequest) -> RuntimeLaunchContext:
        config = dict(self._config.launch_config)
        if turn.model:
            config["model"] = turn.model
        if turn.collaboration_mode:
            config["collaboration_mode"] = turn.collaboration_mode
        if turn.goal_objective:
            config["goal_objective"] = turn.goal_objective
        return RuntimeLaunchContext(
            runtime_type=self._launch_context.runtime_type,
            project_dir=self._launch_context.project_dir,
            config=config,
            services=self._launch_context.services,
            deployment_mode=self._launch_context.deployment_mode,
        )

    async def drain(self) -> None:
        self._ready = False

    async def abort(self) -> None:
        await self._mcp_projection.aclose()

    async def dispose(self) -> None:
        self._ready = False
        first_error: BaseException | None = None
        for adapter in reversed(self._kernel_adapters):
            close_all = getattr(adapter, "close_all", None)
            if not callable(close_all):
                continue
            try:
                await close_all()
            except BaseException as error:  # cleanup must continue
                if first_error is None:
                    first_error = error
        self._kernel_adapters.clear()
        try:
            await self._executor.close_all()
        except BaseException as error:  # cleanup must continue
            if first_error is None:
                first_error = error
        try:
            await self._mcp_projection.aclose()
        except BaseException as error:  # security cleanup must still finish
            if first_error is None:
                first_error = error
        self._disposed = True
        if first_error is not None:
            raise first_error


def _reject_aliased_duplicates(
    value: Mapping[str, Any],
    *aliases: tuple[str, str],
) -> None:
    for snake_case, camel_case in aliases:
        if snake_case in value and camel_case in value:
            raise PluginHostError(
                "codex_input_invalid",
                f"Codex input cannot contain both {snake_case} and {camel_case}",
            )


def _with_projected_mcp(
    config: _CodexBundleConfig,
    projection: MCPProjectionLease,
) -> _CodexBundleConfig:
    """Add activation-scoped connectors to Codex's generic launch config."""

    launch = dict(config.launch_config)
    servers = [dict(item) for item in launch.get("mcp_servers") or []]
    environment = dict(launch.get("env") or {})
    names = {str(item.get("name") or "") for item in servers}
    for spec in projection.specs:
        parsed = urlparse(spec.url)
        if (
            parsed.scheme not in {"http", "https"}
            or not parsed.hostname
            or parsed.username is not None
            or parsed.password is not None
            or parsed.fragment
        ):
            raise PluginHostError(
                "codex_mcp_projection_invalid",
                f"projected MCP connector {spec.name!r} has an invalid endpoint",
            )
        if spec.name in names:
            raise PluginHostError(
                "codex_mcp_projection_ambiguous",
                f"projected MCP connector {spec.name!r} conflicts with the Bundle",
            )
        server: dict[str, Any] = {
            "name": spec.name,
            "transport": "http",
            "url": spec.url,
        }
        if spec.api_key is not None:
            suffix = hashlib.sha256(spec.name.encode()).hexdigest()[:16].upper()
            env_key = f"KSADK_ACTIVATION_MCP_TOKEN_{suffix}"
            if env_key in environment:
                raise PluginHostError(
                    "codex_mcp_projection_ambiguous",
                    f"projected MCP connector {spec.name!r} has an environment collision",
                )
            environment[env_key] = spec.api_key
            server["env_key"] = env_key
        servers.append(server)
        names.add(spec.name)
    launch["mcp_servers"] = servers
    launch["env"] = environment
    inventory = replace(
        config.inventory,
        mcp_servers=tuple(item["name"] for item in servers),
    )
    return replace(config, launch_config=launch, inventory=inventory)


def _reject_external_execution(
    bundle: ResolvedPluginBundle,
    capabilities: PluginExecutionContext,
) -> None:
    del capabilities
    profile_config = bundle.composition.profile.agent_provider.config
    allowed_config = {
        "runtimeType", "runtimeVersion", "studioManifestDigest", "studioBuildFingerprint",
    }
    unsupported_config = sorted(set(profile_config) - allowed_config)
    execution = bundle.resolved_agent_spec.get("execution")
    strategy = (
        str(execution.get("strategy") or "direct").strip()
        if isinstance(execution, Mapping)
        else "direct"
    )
    if unsupported_config:
        raise PluginHostError(
            "codex_provider_config_unsupported",
            "Codex AgentProvider received unsupported configuration: "
            + ", ".join(unsupported_config),
        )
    if strategy != "direct":
        raise PluginHostError(
            "codex_external_execution_unsupported",
            f"Codex AgentProvider owns its execution semantics and does not support {strategy!r}",
        )


def _bundle_a2a_experts(spec):
    """Only frozen Bundle bindings may declare fixed experts."""
    if "remoteAgents" in spec and "remote_agents" in spec:
        raise PluginHostError("a2a_binding_invalid", "Duplicate A2A binding fields")
    raw = spec.get("remoteAgents", spec.get("remote_agents", []))
    # ResolvedPluginBundle freezes JSON arrays into tuples.
    if not isinstance(raw, (list, tuple)):
        raise PluginHostError("a2a_binding_invalid", "A2A bindings must be a list")
    if not raw:
        return []
    from ksadk.project.contracts import RemoteAgentBinding
    from ksadk.a2a.invocation_types import RemoteAgentSpec
    from ksadk.a2a.codex import compile_codex_experts

    bindings = [RemoteAgentBinding.model_validate(value) for value in raw]
    specs = [RemoteAgentSpec(
        local_name=b.local_name, binding_id=b.binding_id, space_id=b.space_id,
        target_agent_id=b.target_agent_id, expected_version_id=b.expected_version_id,
        exposure=b.exposure, policy_ref=b.policy_ref,
    ) for b in bindings]
    compile_codex_experts(specs)
    return [value.model_dump(mode="json") for value in specs]


def _resolve_bundle_config(
    bundle: ResolvedPluginBundle,
    *,
    plugin_id: str,
    credential_resolver: Any,
    runtime_state_root: Path | None,
    local_launch: RuntimeLaunchContext | None = None,
) -> _CodexBundleConfig:
    spec = bundle.resolved_agent_spec
    a2a_experts = _bundle_a2a_experts(spec)
    if local_launch is not None and "a2a_experts" in local_launch.config:
        if local_launch.config["a2a_experts"] != a2a_experts:
            raise PluginHostError("a2a_binding_drift", "Local experts differ from immutable Bundle")
    raw_model = spec.get("model")
    if not isinstance(raw_model, Mapping):
        raise PluginHostError(
            "codex_bundle_model_invalid", "Bundle resolved model must be an object"
        )
    model = str(raw_model.get("model") or "").strip()
    if not model:
        raise PluginHostError(
            "codex_bundle_model_missing", "Bundle resolved Agent spec has no model"
        )
    allowed_models = _resolve_allowed_models(bundle, default_model=model)
    if local_launch is not None:
        # The trusted host verified the original Codex manifest referenced by
        # this Bundle. YAML-only model names may have no Catalog profile IDs.
        model = str(local_launch.config["model"])
        allowed_models = tuple(local_launch.config["models"])
        if not allowed_models or model not in allowed_models:
            raise PluginHostError("codex_bundle_model_inventory_invalid", "Invalid local models")
    instructions = spec.get("instructions")
    if not isinstance(instructions, Mapping):
        raise PluginHostError(
            "codex_bundle_prompt_invalid", "Bundle instructions must be an object"
        )
    prompt = "\n\n".join(
        part
        for part in (
            str(instructions.get("system") or "").strip(),
            str(instructions.get("task") or "").strip(),
        )
        if part
    )
    if not prompt:
        raise PluginHostError(
            "codex_bundle_prompt_missing", "Bundle resolved Agent spec has no instructions"
        )
    capabilities = spec.get("capabilities")
    if not isinstance(capabilities, Mapping):
        raise PluginHostError(
            "codex_bundle_capabilities_invalid", "Bundle capabilities must be an object"
        )
    if capabilities.get("tools"):
        raise PluginHostError(
            "codex_tools_unsupported", "Codex only accepts its native tools, MCP, and Skills"
        )
    skills = _resolve_skills(bundle.root, capabilities.get("skills"))
    mcp_servers, mcp_env = _resolve_mcp(
        capabilities.get("mcpServers") or capabilities.get("mcp_servers"),
        credential_resolver=credential_resolver,
    )
    # Local Studio has already resolved its original Codex credential policy.
    # A second, stricter generic Bundle lookup would reject native-auth builds
    # before their approved launch environment can be applied below.
    model_env = {} if local_launch is not None else _resolve_model_env(
        raw_model,
        model=model,
        credential_resolver=credential_resolver,
    )
    execution = spec.get("execution")
    execution = execution if isinstance(execution, Mapping) else {}
    project_dir = (
        local_launch.project_dir if local_launch is not None
        else _resolve_runtime_workspace(bundle, runtime_state_root=runtime_state_root)
    )
    launch_config: dict[str, Any] = {
        "model": model,
        "models": list(allowed_models),
        "prompt": str(instructions.get("system") or "").strip(),
        "task_prompt": str(instructions.get("task") or "").strip(),
        # Match Studio's workspace default.  A missing execution stanza should
        # still allow ordinary project work while auto-reviewing risky actions;
        # read-only remains available when the Bundle declares it explicitly.
        "sandbox": str(execution.get("sandbox") or "workspace_write_auto"),
        "approval_mode": str(execution.get("approvalMode") or execution.get("approval_mode") or ""),
        "turn_timeout_seconds": int(
            execution.get("timeoutSeconds") or execution.get("timeout_seconds") or 300
        ),
        "mcp_servers": mcp_servers,
        "skills": skills,
        "env": {**mcp_env, **model_env},
    }
    if local_launch is not None:
        # local_launch.config 自带 env（桌面 runtime 变量等），整体 update 会
        # 把上面组装的 mcp_env（MCP bearer 凭证，如 Authorization）覆盖丢失，
        # 导致 codex 子进程读不到 bearer_token_env_var 指向的变量，MCP server
        # 401 被静默丢弃。env 必须合并且 mcp/model 凭证优先。
        local_config = dict(local_launch.config)
        local_env = dict(local_config.get("env") or {})
        merged_env = {**local_env, **mcp_env, **model_env}
        launch_config.update(local_config)
        launch_config["env"] = merged_env
    # Local launch compatibility never replaces immutable Bundle Skill bytes.
    launch_config["skills"] = skills
    launch_config["enforce_bound_skills"] = True
    # Local launch configuration cannot add, remove, or retarget experts.
    if a2a_experts:
        launch_config["a2a_experts"] = a2a_experts
    else:
        launch_config.pop("a2a_experts", None)
    return _CodexBundleConfig(
        model=model,
        allowed_models=allowed_models,
        prompt=prompt,
        project_dir=project_dir,
        launch_config=launch_config,
        inventory=CodexProviderInventory(
            provider=plugin_id,
            model=model,
            mcp_servers=tuple(item["name"] for item in mcp_servers),
            skills=tuple(item["name"] for item in skills),
        ),
    )


def _resolve_runtime_workspace(
    bundle: ResolvedPluginBundle,
    *,
    runtime_state_root: Path | None,
) -> Path:
    """Keep Codex state and generated files outside the immutable Bundle.

    A Bundle is integrity-checked again whenever a session opens. Using it as
    Codex's working directory lets CODEX_HOME and ordinary workspace writes add
    undeclared files, which makes the next open look like bundle corruption.
    """

    state_root = (
        runtime_state_root
        if runtime_state_root is not None
        else bundle.root.parent / ".runtime-state"
    ).resolve()
    safe_agent_id = (
        "".join(
            character if character.isalnum() or character in {"-", "_", "."} else "-"
            for character in bundle.manifest.agent_id
        ).strip("-.")
        or "agent"
    )
    workspace = (state_root / "codex-workspaces" / safe_agent_id).resolve()
    try:
        workspace.relative_to(bundle.root)
    except ValueError:
        pass
    else:
        raise PluginHostError(
            "codex_runtime_state_invalid",
            "Codex runtime state must be outside the immutable Bundle",
        )
    try:
        workspace.mkdir(parents=True, exist_ok=True)
    except OSError as error:
        raise PluginHostError(
            "codex_runtime_state_unavailable",
            "Codex runtime workspace could not be initialized",
        ) from error
    return workspace


def _resolve_model_env(
    value: Mapping[str, Any],
    *,
    model: str,
    credential_resolver: Any,
) -> dict[str, str]:
    """Resolve the Bundle-pinned model connection for the Codex subprocess."""

    endpoint = str(
        value.get("endpointUrl")
        or value.get("endpoint_url")
        or value.get("baseUrl")
        or value.get("base_url")
        or ""
    ).strip()
    for suffix in ("/chat/completions", "/responses"):
        if endpoint.endswith(suffix):
            endpoint = endpoint[: -len(suffix)]
            break

    env = {"OPENAI_MODEL_NAME": model}
    if endpoint:
        env["OPENAI_BASE_URL"] = endpoint.rstrip("/")
        env["OPENAI_API_BASE"] = endpoint.rstrip("/")

    wire_api = str(value.get("wireApi") or value.get("wire_api") or "").strip().lower()
    host = (urlparse(endpoint).hostname or "").lower() if endpoint else ""
    if "KSADK_CODEX_USE_PROXY" not in os.environ and (
        wire_api == "chat" or host == "kspmas.ksyun.com" or host.endswith(".kspmas.ksyun.com")
    ):
        # Codex speaks Responses natively.  Known chat-only gateways need the
        # local protocol bridge and must not spend the first turn probing an
        # endpoint whose protocol is already declared by the immutable Bundle.
        env["KSADK_CODEX_USE_PROXY"] = "1"

    reference = str(value.get("credentialRef") or value.get("credential_ref") or "").strip()
    if not reference:
        return env
    if credential_resolver is None:
        raise PluginHostError(
            "codex_model_credential_unavailable",
            "Codex Bundle model requires a credential resolver",
        )
    try:
        credential = (
            credential_resolver.resolve(reference)
            if hasattr(credential_resolver, "resolve")
            else credential_resolver(reference)
        )
    except Exception as error:
        raise PluginHostError(
            "codex_model_credential_unavailable",
            "Codex Bundle model credential could not be resolved",
        ) from error
    if not str(credential):
        raise PluginHostError(
            "codex_model_credential_unavailable",
            "Codex Bundle model credential is empty",
        )
    # Model connection keys are reserved for the model. An MCP binding may use
    # arbitrary environment names, but it must not replace the model gateway's
    # credential or endpoint in the child process.
    env["OPENAI_API_KEY"] = str(credential)
    return env


def _resolve_allowed_models(
    bundle: ResolvedPluginBundle,
    *,
    default_model: str,
) -> tuple[str, ...]:
    """Read the immutable model allowlist produced by the Bundle compiler.

    Older Bundle fixtures without ``runtime-lock.json`` remain pinned to their
    resolved default.  A declared lock is already digest-verified by
    ``PluginBundleResolver``; malformed model inventory must fail activation
    instead of silently widening run-level model selection.
    """

    if not any(entry.path == "runtime-lock.json" for entry in bundle.manifest.files):
        return (default_model,)
    try:
        payload = json.loads((bundle.root / "runtime-lock.json").read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as error:
        raise PluginHostError(
            "codex_bundle_model_inventory_invalid",
            "Bundle runtime-lock.json is not a valid model inventory",
        ) from error
    if not isinstance(payload, Mapping):
        raise PluginHostError(
            "codex_bundle_model_inventory_invalid",
            "Bundle runtime-lock.json must be an object",
        )
    raw_models = payload.get("models")
    if not isinstance(raw_models, Sequence) or isinstance(raw_models, (str, bytes)):
        raise PluginHostError(
            "codex_bundle_model_inventory_invalid",
            "Bundle runtime-lock.json must declare models as a list",
        )
    models = tuple(dict.fromkeys(str(item).strip() for item in raw_models if str(item).strip()))
    if not models or default_model not in models:
        raise PluginHostError(
            "codex_bundle_model_inventory_invalid",
            "Bundle model inventory must include its resolved default model",
        )
    return models


def _resolve_skills(root: Path, value: Any) -> list[dict[str, str]]:
    if value is None:
        return []
    if not isinstance(value, Sequence) or isinstance(value, (str, bytes)):
        raise PluginHostError("codex_skill_invalid", "Bundle Skills must be a list")
    resolved: list[dict[str, str]] = []
    seen: set[str] = set()
    for index, item in enumerate(value):
        if not isinstance(item, Mapping):
            raise PluginHostError(
                "codex_skill_invalid", f"Bundle Skills[{index}] must be an object"
            )
        name = str(item.get("name") or "").strip()
        relative = PurePosixPath(str(item.get("bundlePath") or item.get("bundle_path") or ""))
        if not name or not relative.parts or relative.is_absolute() or ".." in relative.parts:
            raise PluginHostError(
                "codex_skill_invalid", f"Bundle Skills[{index}] has an invalid native path"
            )
        path = (root / Path(*relative.parts)).resolve()
        try:
            path.relative_to(root)
        except ValueError as error:
            raise PluginHostError(
                "codex_skill_invalid", f"Bundle Skill {name!r} escapes the Bundle root"
            ) from error
        if not (path / "SKILL.md").is_file():
            raise PluginHostError("codex_skill_missing", f"Bundle Skill {name!r} has no SKILL.md")
        if name in seen:
            raise PluginHostError("codex_skill_invalid", f"duplicate Bundle Skill {name!r}")
        seen.add(name)
        # Codex's native SkillInput expects the concrete SKILL.md source, not
        # its containing directory.  A directory is accepted by the Python
        # model but silently omitted by the real App Server turn projection.
        resolved.append({"name": name, "path": str(path / "SKILL.md")})
    return resolved


def _resolve_mcp(
    value: Any,
    *,
    credential_resolver: Any,
) -> tuple[list[dict[str, Any]], dict[str, str]]:
    if value is None:
        return [], {}
    if not isinstance(value, Sequence) or isinstance(value, (str, bytes)):
        raise PluginHostError("codex_mcp_invalid", "Bundle MCP servers must be a list")
    servers: list[dict[str, Any]] = []
    env: dict[str, str] = {}
    seen: set[str] = set()
    for index, item in enumerate(value):
        if not isinstance(item, Mapping):
            raise PluginHostError(
                "codex_mcp_invalid", f"Bundle MCP servers[{index}] must be an object"
            )
        name = str(item.get("name") or "").strip()
        transport = str(item.get("transport") or "").strip().lower()
        url = str(item.get("endpointUrl") or item.get("endpoint_url") or "").strip()
        if not name or name in seen:
            raise PluginHostError("codex_mcp_invalid", "Bundle MCP names must be unique")
        env_refs = item.get("envRefs") or item.get("env_refs") or {}
        if not isinstance(env_refs, Mapping):
            raise PluginHostError(
                "codex_mcp_invalid", f"Bundle MCP {name!r} envRefs must be an object"
            )
        if transport in {"http", "sse"} and len(env_refs) > 1:
            raise PluginHostError(
                "codex_mcp_credentials_unsupported",
                f"Codex HTTP MCP {name!r} accepts at most one bearer credential",
            )
        if transport == "stdio":
            command = str(item.get("command") or "").strip()
            raw_args = item.get("args") or []
            if (
                not command or url or item.get("url")
                or not isinstance(raw_args, Sequence)
                or isinstance(raw_args, (str, bytes))
                or len(raw_args) > 128
                or any(
                    not isinstance(argument, str) or len(argument) > 4096 or "\x00" in argument
                    for argument in raw_args
                )
            ):
                raise PluginHostError(
                    "codex_mcp_invalid",
                    f"Codex Bundle stdio MCP {name!r} has an invalid command, args or url",
                )
            executable = Path(command).name.casefold()
            if executable in {"sh", "bash", "zsh", "cmd", "cmd.exe", "powershell", "pwsh"}:
                raise PluginHostError(
                    "codex_mcp_command_denied",
                    f"Codex Bundle stdio MCP {name!r} cannot launch a shell",
                )
            if any(argument in {"-c", "-e", "--eval"} for argument in raw_args):
                raise PluginHostError(
                    "codex_mcp_command_denied",
                    f"Codex Bundle stdio MCP {name!r} cannot use inline evaluation",
                )
            server: dict[str, Any] = {
                "name": name,
                "transport": "stdio",
                "command": command,
                "args": list(raw_args),
            }
        elif transport in {"http", "sse"} and url:
            server = {"name": name, "transport": transport, "url": url}
        else:
            raise PluginHostError(
                "codex_mcp_transport_unsupported",
                f"Codex Bundle MCP {name!r} requires stdio or an http/sse endpoint",
            )
        forwarded_env: dict[str, str] = {}
        for env_name, reference in env_refs.items():
            env_key = str(env_name).strip()
            ref = str(reference).strip()
            if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", env_key) or not ref.startswith(
                ("env://", "secret://", "credential://", "vault://")
            ):
                raise PluginHostError(
                    "codex_mcp_credential_invalid",
                    f"Bundle MCP {name!r} contains an invalid credential reference",
                )
            if credential_resolver is None:
                raise PluginHostError(
                    "codex_mcp_credential_unavailable",
                    f"Bundle MCP {name!r} requires a credential resolver",
                )
            try:
                value = (
                    credential_resolver.resolve(ref)
                    if hasattr(credential_resolver, "resolve")
                    else credential_resolver(ref)
                )
            except Exception as error:
                raise PluginHostError(
                    "codex_mcp_credential_unavailable",
                    f"Bundle MCP {name!r} credential could not be resolved",
                ) from error
            if not str(value):
                raise PluginHostError(
                    "codex_mcp_credential_unavailable",
                    f"Bundle MCP {name!r} credential is empty",
                )
            env[env_key] = str(value)
            if transport == "stdio":
                forwarded_env[env_key] = ref
            else:
                server["env_key"] = env_key
        if forwarded_env:
            server["env_refs"] = forwarded_env
        servers.append(server)
        seen.add(name)
    return servers, env


__all__ = [
    "CodexAgentProviderFactory",
    "CodexAgentProviderRuntime",
    "CodexProviderInventory",
    "CodexTurnRequest",
    "CodexTurnResult",
]
