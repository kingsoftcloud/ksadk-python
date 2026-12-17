"""内置 RuntimeAdapter 的唯一默认 Factory Registry。"""

from __future__ import annotations

import os
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:  # pragma: no cover - typing only
    from ksadk.harness.spec import MemoryPolicy

from ksadk.plugins.providers.codex_native import (
    _apply_codex_overrides as _apply_codex_overrides,
)
from ksadk.plugins.providers.codex_native import (
    _codex_home_key as _codex_home_key,
)
from ksadk.plugins.providers.codex_native import (
    _codex_plugin_bootstrap as _codex_plugin_bootstrap,
)
from ksadk.plugins.providers.codex_native import (
    _isolated_codex_home as _isolated_codex_home,
)
from ksadk.plugins.providers.codex_native import (
    _manifest_has_network_mcp as _manifest_has_network_mcp,
)
from ksadk.plugins.providers.codex_native import (
    _manifest_mcp_overrides as _manifest_mcp_overrides,
)
from ksadk.plugins.providers.codex_native import (
    _materialize_bound_codex_skills as _materialize_bound_codex_skills,
)
from ksadk.plugins.providers.codex_native import (
    codex_request_config,
)
from ksadk.plugins.providers.codex_native import (
    create_codex_adapter as _create_codex,
)
from ksadk.runners.base_runner import BaseRunner
from ksadk.runtime.adapter import (
    RuntimeAdapter,
    RuntimeAdapterFactory,
    RuntimeRegistry,
    StartRequest,
)
from ksadk.runtime.framework_adapters import ADKRuntimeAdapter, LangGraphRuntimeAdapter
from ksadk.runtime.launch import RuntimeLaunchContext


def _create_harness(context: RuntimeLaunchContext) -> RuntimeAdapter:
    """Create the managed KsADK Harness adapter from an immutable launch manifest."""

    from ksadk.harness.service_runtime import harness_service_from_env

    config = dict(context.config)
    prompt = str(config.get("prompt") or config.get("base_instructions") or "").strip()
    model = str(config.get("model") or "").strip()
    service = harness_service_from_env(instructions=prompt, model=model or None)
    if service is not None:
        return service

    import re

    from ksadk.harness.managed_runtime import ManagedHarnessRuntimeAdapter
    from ksadk.harness.reasoner import ModelGatewayHarnessReasoner
    from ksadk.harness.spec import HarnessSpec, MemoryPolicy, ModelBinding, PromptSpec

    if not prompt:
        raise ValueError("harness runtime requires prompt/base_instructions")
    if not model:
        raise ValueError("harness runtime requires model")
    model_ref_name = re.sub(r"[^A-Za-z0-9._-]+", "-", model).strip("-") or "studio-model"
    agent_ref_name = re.sub(
        r"[^A-Za-z0-9._-]+", "-", str(config.get("agent_id") or "studio-agent")
    ).strip("-") or "studio-agent"
    spec = HarnessSpec(
        agent_revision_ref=f"agent-revision://{agent_ref_name}@1",
        model=ModelBinding(profile_ref=f"model-profile://{model_ref_name}@1"),
        prompt=PromptSpec(instructions=prompt),
        memory_policy=_harness_memory_policy() or MemoryPolicy(),
    )
    return ManagedHarnessRuntimeAdapter(
        spec,
        reasoner=ModelGatewayHarnessReasoner(
            base_url=str(config.get("base_url") or ""),
        ),
        workspace_root=context.project_dir,
    )


def _harness_memory_policy() -> "MemoryPolicy | None":
    """Project the runtime's configured LTM backend onto ``HarnessSpec.memory_policy``.

    Backend selection defers to :func:`ksadk.memory.service.resolve_ltm_backend` so the
    adapter and the long-term memory service cannot disagree about which backend a
    deployment actually uses: the server injects ``KSADK_LTM_BACKEND`` for component
    bindings and only ``MEM0_*``/``KSMEM_*`` credentials for ``Advanced.MemoryConfig``.
    """

    from ksadk.harness.spec import MemoryPolicy
    from ksadk.memory.service import LongTermMemoryService, resolve_ltm_backend

    if not LongTermMemoryService.is_configured():
        return None
    backend = resolve_ltm_backend()
    provider_ref = "local-sqlite" if backend == "local" else backend
    return MemoryPolicy(enabled=True, scopes=("user",), provider_ref=provider_ref)


def kernel_start_request_defaults(context: RuntimeLaunchContext) -> dict[str, Any]:
    """Project an admitted launch manifest into immutable Kernel turn defaults.

    The durable Kernel owns enqueue ordering, while the deployment manifest
    owns model, instructions, sandbox and approval policy.  Keeping this
    projection beside the RuntimeAdapter factory prevents the Kernel ingress
    from trusting caller-supplied execution policy.
    """

    config = dict(context.config)
    defaults: dict[str, Any] = {}
    project_name = str(getattr(context.detection, "name", "") or "").strip()
    agent_id = os.getenv("AGENT_RUNTIME_ID", "").strip() or project_name
    if agent_id:
        defaults["agent_id"] = agent_id
    if project_name and project_name != agent_id:
        defaults["legacy_project_name"] = project_name
    model = str(config.get("model") or "").strip()
    if model:
        defaults["model"] = model
    raw_allowed_models = (
        config.get("models") or config.get("allowed_models") or config.get("allowedModels") or []
    )
    allowed_models = (
        {str(item).strip() for item in raw_allowed_models if str(item).strip()}
        if isinstance(raw_allowed_models, (list, tuple, set))
        else set()
    )
    # 不把默认 model 自动加进白名单:白名单只在显式声明 models/allowedModels
    # 时才存在(显式声明 = 收紧;只配默认 = 不限制 run 级覆盖)。
    if allowed_models:
        defaults["allowed_models"] = sorted(allowed_models)
    if context.runtime_type != "codex":
        return defaults

    defaults["config"] = codex_request_config(context)
    return defaults


def apply_runtime_start_request_defaults(
    context: RuntimeLaunchContext,
    request: StartRequest,
) -> StartRequest:
    """Apply deployment-owned launch policy to a direct runtime start.

    AgentKernelWorker already projects these defaults before ``adapter.start``.
    Foreground RunAgent, ``/run_sse`` and OpenAI-compatible routes also create
    ``StartRequest`` objects directly, so they must use the same projection or
    a deployed Codex agent silently falls back to the generic Codex role.

    Request-local config is internal runtime state, not caller-owned policy;
    retain it for local Studio builds while using the manifest model as the
    fallback (and as the fail-closed fallback for an explicit allow-list).
    """

    defaults = kernel_start_request_defaults(context)
    default_model = str(defaults.get("model") or "").strip() or None
    requested_model = str(request.model or "").strip()
    allowed_models = {
        str(item).strip() for item in (defaults.get("allowed_models") or []) if str(item).strip()
    }
    selected_model = (
        requested_model
        if requested_model and (not allowed_models or requested_model in allowed_models)
        else default_model
    )
    config = {
        **dict(defaults.get("config") or {}),
        **dict(request.config or {}),
    }
    return request.model_copy(
        update={
            "agent_id": request.agent_id or defaults.get("agent_id"),
            "model": selected_model,
            "config": config,
        }
    )


def _create_framework_runner(context: RuntimeLaunchContext, runtime_type: str) -> BaseRunner:
    try:
        from ksadk.runners.patch_langchain import apply_patch

        apply_patch()
    except ImportError:
        pass
    detection = context.detection
    if detection is None:
        raise ValueError(f"{runtime_type} runtime requires framework detection")
    if context.services.runner_factory is not None:
        runner = context.services.runner_factory(detection, str(context.project_dir))
    else:
        # 复用 runners.factory.create_runner:它优先读 detection.runner_class
        # (agentengine.yaml 的 runner_class 字段),否则按 detection.type 分发到
        # ADKRunner/LangGraphRunner 等。直接硬编码 LangGraphRunner 会绕过自定义
        # runner,导致 root_agent=None 的项目在 preflight 阶段误报"不是有效 CompiledGraph"。
        from ksadk.runners.factory import create_runner

        runner = create_runner(detection, str(context.project_dir))
    if not isinstance(runner, BaseRunner):
        raise TypeError(
            f"{runtime_type} runner factory must return BaseRunner, got {type(runner).__name__}"
        )
    return runner


def _create_adk(context: RuntimeLaunchContext) -> RuntimeAdapter:
    adapter = ADKRuntimeAdapter(_create_framework_runner(context, "adk"))
    if context.services.tunnel_binding is not None:
        adapter.configure_tunnel(context.services.tunnel_binding)
    return adapter


def _create_langgraph(context: RuntimeLaunchContext) -> RuntimeAdapter:
    adapter = LangGraphRuntimeAdapter(_create_framework_runner(context, "langgraph"))
    if context.services.tunnel_binding is not None:
        adapter.configure_tunnel(context.services.tunnel_binding)
    return adapter


def build_default_runtime_registry(
    *, harness_factory: RuntimeAdapterFactory | None = None
) -> RuntimeRegistry:
    """注册内置 Runtime；宿主可为 Harness 注入已授权的 opt-in factory。"""

    registry = RuntimeRegistry()
    registry.register("codex", _create_codex)
    registry.register("harness", harness_factory or _create_harness)
    registry.register("adk", _create_adk)
    registry.register("langgraph", _create_langgraph)
    return registry


def create_runtime_adapter(context: RuntimeLaunchContext) -> RuntimeAdapter:
    """通过唯一默认 Registry 创建 RuntimeAdapter。"""

    return build_default_runtime_registry().create(context)


__all__ = [
    "apply_runtime_start_request_defaults",
    "build_default_runtime_registry",
    "create_runtime_adapter",
    "kernel_start_request_defaults",
]
