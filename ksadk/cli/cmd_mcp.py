"""agentengine mcp - MCP 资源管理。"""

import os
from dataclasses import replace
from pathlib import Path
from typing import Any

import click

from ksadk.api.client import AgentEngineAPIError, DryRunExit
from ksadk.builders.container_builder import (
    registry_kind_label,
    resolve_registry_credentials,
)
from ksadk.cli.dry_run import dry_run_option, effective_dry_run, run_async_with_dry_run
from ksadk.cli.error_utils import (
    cli_error_from_exception,
    ensure_dry_run_supported,
    remote_error,
    validation_error,
)
from ksadk.cli.mcp_artifacts import (
    _build_code_artifact,
    _normalize_upload_region,
    _persist_mcp_build_metadata,
    cached_mcp_code,
    mcp_object_prefix,
)
from ksadk.cli.mcp_resources import (
    CONSOLE_SOURCE,
    ENGINE_SOURCE,
    MCP_RESOURCE,
    _abort_mcp_error,
    delete,
    destroy,
    list_mcps,
    mcp_client,
    mcp_management_endpoint_option,
    status,
)
from ksadk.cli.network_options import build_network_payload, network_cli_kwargs, network_options
from ksadk.cli.resource_common import CONTEXT_SETTINGS, build_resource_group_help
from ksadk.cli.ui import (
    capture_standard_output,
    get_console,
    is_json_output,
    print_info,
    print_kv,
    print_rule,
    print_success,
    print_warn,
)
from ksadk.cli.ui import (
    output_option as cli_output_option,
)
from ksadk.cli.workflow_common import (
    build_workflow_local_plan,
    clear_build_metadata,
    emit_no_cache_hint,
    load_cached_artifact_reference,
    plan_artifact_build,
    print_workflow_header,
    render_workflow_dry_run,
    render_workflow_result,
    resolve_artifact_build_plan,
)

console = get_console()


@click.group("mcp", context_settings=CONTEXT_SETTINGS, help=build_resource_group_help(MCP_RESOURCE))
def mcp():
    pass


@mcp.command("build", context_settings=CONTEXT_SETTINGS)
@click.argument("mcp_dir", default=".", type=click.Path(exists=True))
@click.option(
    "--artifact-type",
    type=click.Choice(["Code", "Container"], case_sensitive=True),
    default="Code",
    help="构建模式: Code-代码包 (默认) 或 Container-镜像模式",
)
@click.option("--push", is_flag=True, help="构建后上传/推送制品")
@click.option("--tag", help="镜像标签 (Container 模式)")
@click.option("--registry", help="镜像仓库地址 (Container 模式)")
@click.option(
    "--region",
    "-r",
    default="cn-beijing-6",
    envvar="KSYUN_REGION",
    help="构建使用的区域 (Code 模式用于 KS3，Container 模式用于默认镜像仓库推断)",
)
@click.option(
    "--ks3-bucket", help="KS3 存储桶名称 (Code 模式，默认: agentengine-{account_id}-{region})"
)
@click.option(
    "--no-cache",
    is_flag=True,
    default=False,
    help="强制重新构建，不使用缓存 (Code/Container 模式均适用)",
)
@cli_output_option()
def build(
    mcp_dir: str,
    artifact_type: str,
    push: bool,
    tag: str | None,
    registry: str | None,
    region: str,
    ks3_bucket: str | None,
    no_cache: bool,
    output_mode: str | None,
):
    """构建 MCP Server 制品。"""
    _ = output_mode
    ensure_dry_run_supported("mcp build", suggestion="使用 ksadk mcp deploy --dry-run 预览。")
    try:
        result = run_async_with_dry_run(
            _build_mcp_async(
                mcp_dir=mcp_dir,
                artifact_type=artifact_type,
                push=push,
                region=region,
                ks3_bucket=ks3_bucket,
                tag=tag,
                registry=registry,
                no_cache=no_cache,
            ),
            dry_run=False,
        )
    except Exception as e:
        _abort_mcp_error(e, context="构建失败", argv=["mcp", "build"])
        return
    if result is not None and is_json_output():
        render_workflow_result(action="build", result=result)


@mcp.command("deploy", context_settings=CONTEXT_SETTINGS, short_help="部署 MCP Server 到云端")
@click.argument("mcp_dir", default=".", type=click.Path(exists=True))
@click.option("--name", "-n", help="MCP Server 名称 (默认: 目录名)")
@click.option(
    "--region",
    "-r",
    default="cn-beijing-6",
    envvar="KSYUN_REGION",
    help="部署区域 (default: cn-beijing-6)",
)
@click.option("--ks3-bucket", help="代码包的 KS3 存储桶，默认使用 KS3_BUCKET 或按主账号和地域推断")
@click.option(
    "--enable-auth", is_flag=True, default=False, help="仅 Engine 部署可启用 API Key 保护"
)
@mcp_management_endpoint_option
@dry_run_option("仅显示请求内容，不实际部署")
@click.option(
    "--artifact-type",
    type=click.Choice(["Code", "Container"], case_sensitive=True),
    default="Code",
    help="部署模式: Code-代码包 (默认) 或 Container-镜像模式",
)
@click.option(
    "--no-cache",
    is_flag=True,
    default=False,
    help="强制重新构建，不使用缓存 (Code/Container 模式均适用)",
)
@network_options
@cli_output_option()
def deploy(
    mcp_dir: str,
    name: str,
    region: str,
    ks3_bucket: str,
    enable_auth: bool,
    dry_run: bool,
    artifact_type: str,
    no_cache: bool,
    enable_public_access: bool | None,
    enable_vpc_access: bool,
    vpc_id: str | None,
    subnet_id: str | None,
    security_group_id: str | None,
    availability_zone: str | None,
    output_mode: str | None,
    management_endpoint: str | None = None,
):
    """部署 MCP Server 到云端

    \b
    MCP_DIR: MCP 项目目录 (默认: 当前目录)

    \b
    示例:
        # 1) 默认部署 (Code 模式)
        agentengine mcp deploy .
        # 2) 显式指定部署参数
        agentengine mcp deploy ./my-mcp --name my-tools --artifact-type Container
        # 3) 显式指定区域
        KSYUN_REGION=cn-beijing-6 agentengine mcp deploy . --dry-run

    \b
    部署后的 endpoint 兼容标准 MCP 协议，可以被:
        - LangGraph/LangChain (via 原生 mcp ClientSession)
        - Google ADK (via MCPToolset)
        - Cursor / Claude Code
        - Dify 等外部平台
    """
    _ = output_mode
    dry_run = effective_dry_run(dry_run)
    dry_run_context: dict[str, object] = {}

    def render_mcp_deploy_dry_run(exc: DryRunExit) -> None:
        plan_value = dry_run_context.get("plan")
        render_workflow_dry_run(
            action="deploy",
            request=dict(exc.payload) if isinstance(exc.payload, dict) else {},
            plan=dict(plan_value) if isinstance(plan_value, dict) else None,
        )

    try:
        result = run_async_with_dry_run(
            _deploy_mcp_async(
                mcp_dir=mcp_dir,
                name=name,
                region=region,
                ks3_bucket=ks3_bucket,
                enable_auth=enable_auth,
                dry_run=dry_run,
                artifact_type=artifact_type,
                no_cache=no_cache,
                management_endpoint=management_endpoint,
                **network_cli_kwargs(
                    enable_public_access=enable_public_access,
                    enable_vpc_access=enable_vpc_access,
                    vpc_id=vpc_id,
                    subnet_id=subnet_id,
                    security_group_id=security_group_id,
                    availability_zone=availability_zone,
                ),
                dry_run_context=dry_run_context,
            ),
            dry_run=dry_run,
            on_dry_run=render_mcp_deploy_dry_run,
        )
    except Exception as e:
        _abort_mcp_error(e, context="部署失败", argv=["mcp", "deploy"])
        return
    if result is not None and is_json_output():
        render_workflow_result(action="deploy", result=result)


def _load_mcp_config(mcp_path: Path) -> dict:
    """加载 MCP 项目配置文件。"""
    import yaml

    config_path = mcp_path / "agentengine.yaml"
    if not config_path.exists():
        config_path = mcp_path / "ksadk.yaml"

    if not config_path.exists():
        return {}

    try:
        with open(config_path, encoding="utf-8-sig") as f:
            config = yaml.safe_load(f)
    except yaml.YAMLError as exc:
        raise validation_error(f"{config_path.name} 的 YAML 格式有误。") from exc
    if config is None:
        return {}
    if not isinstance(config, dict):
        raise validation_error(f"{config_path.name} 的顶层必须为键值映射。")
    if config.get("name") is not None and not isinstance(config["name"], str):
        raise validation_error(f"{config_path.name} 的 name 必须是字符串。")
    return config


def _normalize_mcp_name(name: str | None, mcp_path: Path, config: dict | None = None) -> str:
    raw_name = (name or (config or {}).get("name") or mcp_path.name).strip()
    return raw_name.replace("-", "_").replace(".", "_")


def _normalize_artifact_type(artifact_type: str | None) -> str:
    return "Container" if str(artifact_type or "").strip().lower() == "container" else "Code"


def _default_container_tag(config: dict, tag: str | None) -> str:
    return (
        str(tag or "").strip()
        or str(config.get("version") or "").strip()
        or str((config.get("image") or {}).get("tag") or "").strip()
        or "latest"
    )


def _default_container_registry(config: dict, registry: str | None) -> str:
    return (
        str(registry or "").strip().rstrip("/")
        or str(os.getenv("KCR_REGISTRY") or "").strip().rstrip("/")
        or str((config.get("image") or {}).get("registry") or "").strip().rstrip("/")
        or "hub.kce.ksyun.com/agentengine"
    )


def _parse_ks3_bucket(artifact_path: str | None) -> str | None:
    normalized = str(artifact_path or "").strip()
    if not normalized.startswith("ks3://"):
        return None
    bucket_and_key = normalized[6:]
    if "/" not in bucket_and_key:
        return bucket_and_key or None
    bucket, _ = bucket_and_key.split("/", 1)
    return bucket or None


def _predict_mcp_artifact_reference(
    *,
    artifact_type: str,
    mcp_name: str,
    region: str,
    ks3_bucket: str | None,
    registry: str | None,
    account_id: str | None,
) -> str:
    if artifact_type == "Code":
        bucket = str(ks3_bucket or os.getenv("KS3_BUCKET") or "").strip()
        if not bucket:
            normalized_region = _normalize_upload_region(region)
            if account_id and normalized_region:
                bucket = f"agentengine-{account_id}-{normalized_region}"
        if not bucket:
            bucket = "<ks3-bucket>"
        return f"ks3://{bucket}/{mcp_object_prefix(mcp_name)}/code_<dry-run>.zip"

    normalized_registry = str(registry or "").strip().rstrip("/") or "<registry>"
    return f"{normalized_registry}/{mcp_name}:dry-run"


def _print_mcp_detection(detection_result) -> None:
    print_success("检测到 FastMCP 项目")
    print_kv("入口", detection_result.entry_point)
    print_kv("MCP 变量", detection_result.mcp_variable)
    if detection_result.tools:
        print_kv("工具", ", ".join(detection_result.tools))


def _print_mcp_build_summary(
    *,
    artifact_type: str,
    build_result,
    artifact_reference: str,
    push: bool,
) -> None:
    print_rule(f"构建摘要 ({artifact_type} 模式)")
    if build_result.artifact_path:
        print_kv("zip 文件", str(build_result.artifact_path))
        print_kv("大小", f"{build_result.artifact_size_mb:.2f} MB")
    if build_result.metadata.get("image"):
        print_kv("镜像", str(build_result.metadata["image"]))
    if artifact_type == "Code" and push and artifact_reference:
        print_kv("KS3 路径", artifact_reference, value_style="#58a6ff")
    if artifact_type == "Container" and push and artifact_reference:
        print_kv("镜像仓库", artifact_reference, value_style="#58a6ff")
    if build_result.metadata.get("mcp_variable"):
        print_kv("MCP 变量", str(build_result.metadata["mcp_variable"]))
    if build_result.metadata.get("tools"):
        print_kv("工具", ", ".join(build_result.metadata["tools"]))


def _build_container_artifact(
    *,
    mcp_path: Path,
    tag: str | None,
    registry: str | None,
    no_cache: bool,
    push: bool,
):
    from ksadk.builders.mcp_builder import MCPContainerBuilder

    print_rule("构建 Docker 镜像")
    builder = MCPContainerBuilder(
        project_dir=mcp_path,
        tag=tag,
        registry=registry,
        no_cache=no_cache,
    )
    with capture_standard_output():
        build_result = builder.build()

    if not build_result.success:
        raise validation_error(f"Docker 镜像构建失败: {build_result.error_message}")

    image_name = str(build_result.metadata.get("image") or "")
    if not image_name:
        raise validation_error("Docker 镜像构建成功，但未返回镜像地址")

    if push:
        print_rule("推送镜像到仓库")
        with capture_standard_output():
            pushed = builder.push(image_name)
        if not pushed:
            raise remote_error("镜像推送失败")
        print_success(f"推送成功: {image_name}")
    else:
        print_info("跳过推送 (使用 --push 推送镜像)")

    return build_result, image_name


def _build_mcp_request_data(
    *,
    mcp_name: str,
    config: dict,
    artifact_type: str,
    artifact_reference: str,
    region: str,
    enable_auth: bool,
    detection_result,
) -> dict:
    resources = config.get("resources") or {}
    scaling = config.get("scaling") or {}
    request_data: dict[str, Any] = {
        "name": mcp_name,
        "type": "mcp",
        "artifact_type": artifact_type,
        "artifact_path": artifact_reference,
        "region": region,
        "enable_auth": enable_auth,
        "resources": {
            "cpu": str(resources.get("cpu", "1")),
            "memory": str(resources.get("memory", "2Gi")),
        },
        "scaling": {
            "min_replicas": int(scaling.get("min_replicas", 1)),
            "max_replicas": int(scaling.get("max_replicas", 5)),
            "concurrency": int(scaling.get("concurrency", 20)),
        },
        "metadata": {
            "mcp_variable": detection_result.mcp_variable,
            "tools": list(detection_result.tools or []),
        },
    }

    if artifact_type == "Code":
        from ksadk.common.auth import AWSV4Auth

        auth = AWSV4Auth()
        bucket = _parse_ks3_bucket(artifact_reference)
        request_data["ks3"] = {
            "access_key": auth.access_key_id or None,
            "secret_key": auth.secret_access_key or None,
            "region": _normalize_upload_region(region),
            "bucket": bucket,
        }
    else:
        kcr_username, kcr_password, registry_kind = resolve_registry_credentials(artifact_reference)
        if kcr_username and kcr_password:
            image_credential = {
                "endpoint": artifact_reference.split("/", 1)[0],
                "username": kcr_username,
                "password": kcr_password,
            }
            request_data["image_credential"] = image_credential
            print_kv("镜像凭证", f"{kcr_username}@{image_credential['endpoint']}")
        else:
            if registry_kind == "personal_kcr":
                print_warn(
                    "未配置个人版 KCR 镜像凭证 "
                    "(KSYUN_ACCOUNT_ID/KCR_PASSWORD)，私有镜像可能无法拉取"
                )
            else:
                print_warn(
                    f"未配置{registry_kind_label(registry_kind)} 镜像凭证 "
                    "(KCR_USERNAME/KCR_PASSWORD)，私有镜像可能无法拉取"
                )

    return request_data


async def _build_mcp_async(
    *,
    mcp_dir: str,
    artifact_type: str,
    push: bool,
    region: str,
    ks3_bucket: str | None,
    tag: str | None,
    registry: str | None,
    no_cache: bool,
):
    """异步 MCP 构建流程。"""
    from ksadk.detection.mcp_detector import MCPDetector

    mcp_path = Path(mcp_dir).resolve()
    config = _load_mcp_config(mcp_path)
    normalized_artifact_type = _normalize_artifact_type(artifact_type)
    mcp_name = _normalize_mcp_name(None, mcp_path, config)

    print_workflow_header(
        title="MCP 构建",
        subtitle=f"mode: {normalized_artifact_type}",
        project_dir=mcp_path,
        target="build",
        region=region,
        mode_label="构建模式",
        mode_value=normalized_artifact_type,
    )

    detector = MCPDetector(str(mcp_path))
    detection_result = detector.detect()
    if not detection_result.is_valid:
        raise validation_error(
            "未检测到 FastMCP 项目。",
            hints=["请确保项目包含 `from fastmcp import FastMCP`。"],
        )
    _print_mcp_detection(detection_result)
    print_kv("构建名称", mcp_name)

    if not push:
        try:
            if clear_build_metadata(mcp_path):
                print_info("当前构建未发布远端制品，已清理旧的可复用部署引用")
        except Exception as e:
            print_warn(f"清理旧构建元数据失败: {e}")

    tag = _default_container_tag(config, tag)
    registry = _default_container_registry(config, registry)

    if normalized_artifact_type == "Code":
        build_result, artifact_reference = await _build_code_artifact(
            mcp_path=mcp_path,
            mcp_name=mcp_name,
            region=region,
            ks3_bucket=ks3_bucket,
            no_cache=no_cache,
            push=push,
        )
    else:
        build_result, artifact_reference = _build_container_artifact(
            mcp_path=mcp_path,
            tag=tag,
            registry=registry,
            no_cache=no_cache,
            push=push,
        )

    if push:
        _persist_mcp_build_metadata(
            mcp_path,
            build_result,
            artifact_type=normalized_artifact_type,
            artifact_reference=artifact_reference,
        )

    _print_mcp_build_summary(
        artifact_type=normalized_artifact_type,
        build_result=build_result,
        artifact_reference=artifact_reference,
        push=push,
    )

    return {
        "framework": "mcp",
        "artifact_type": normalized_artifact_type.lower(),
        "artifact_source": (
            "built_and_uploaded"
            if normalized_artifact_type == "Code" and push
            else "built_and_pushed"
            if normalized_artifact_type == "Container" and push
            else "built"
        ),
        "artifact_reused": bool(build_result.metadata.get("reused", False)),
        "artifact_built": True,
        "artifact_reference": str(artifact_reference or ""),
        "artifact_path": str(build_result.artifact_path or ""),
        "image": str(build_result.metadata.get("image") or ""),
        "push": bool(push),
        "region": region,
        "mcp_name": mcp_name,
        "tools": list(build_result.metadata.get("tools", detection_result.tools) or []),
    }


def _console_create_data(
    *, name: str, config: dict, enable_auth: bool, network: dict | None, region: str
) -> dict:
    from ksadk.api.mcp_console import validate_console_mcp_create

    if enable_auth:
        raise validation_error("控制台代码 MCP 暂不支持 --enable-auth。")
    if config.get("scaling"):
        raise validation_error("控制台代码 MCP 暂不支持项目配置中的 scaling。")
    data = {
        "name": name,
        "name_en": config.get("name_en"),
        "description": config.get("description"),
        "artifact_type": "Code",
        "region": region,
        "resources": config.get("resources") or {},
        "environment_variables": config.get("env_vars"),
        "network": {"enable_public_access": True, **(network or {})},
    }
    try:
        validate_console_mcp_create(data, require_artifact=False)
    except ValueError as exc:
        raise validation_error(str(exc)) from exc
    return data


async def _deploy_mcp_async(
    mcp_dir: str,
    name: str | None,
    region: str,
    ks3_bucket: str | None,
    enable_auth: bool,
    dry_run: bool,
    artifact_type: str,
    no_cache: bool = False,
    enable_public_access: bool | None = None,
    enable_vpc_access: bool = False,
    vpc_id: str | None = None,
    subnet_id: str | None = None,
    security_group_id: str | None = None,
    availability_zone: str | None = None,
    dry_run_context: dict[str, object] | None = None,
    management_endpoint: str | None = None,
):
    """异步 MCP 部署流程。"""
    from ksadk.deployment.state import load_state, save_state
    from ksadk.detection.mcp_detector import MCPDetector

    mcp_path = Path(mcp_dir).resolve()
    config = _load_mcp_config(mcp_path)
    normalized_artifact_type = _normalize_artifact_type(artifact_type)
    state = load_state(mcp_path)
    existing_mcp_id = state.get("mcp_id") if state.get("type") == "mcp" else None
    management_option = (
        " --management-endpoint <URL>" if (management_endpoint or "").strip() else ""
    )
    if existing_mcp_id and state.get("mcp_source") == CONSOLE_SOURCE:
        raise validation_error(
            "控制台代码 MCP 暂不支持更新。",
            hints=[
                f"ksadk mcp status {existing_mcp_id} --region {state.get('region') or region}"
                f"{management_option}"
            ],
        )
    use_console = not existing_mcp_id and normalized_artifact_type == "Code"
    source = CONSOLE_SOURCE if use_console else ENGINE_SOURCE
    explicit_client = (
        mcp_client(
            source,
            region=region,
            dry_run=dry_run,
            management_endpoint=management_endpoint,
        )
        if management_endpoint and management_endpoint.strip()
        else None
    )
    mcp_name = (
        (name or config.get("name") or mcp_path.name).strip()
        if use_console
        else _normalize_mcp_name(name, mcp_path, config)
    )
    network_payload = build_network_payload(
        enable_public_access=enable_public_access,
        enable_vpc_access=enable_vpc_access,
        vpc_id=vpc_id,
        subnet_id=subnet_id,
        security_group_id=security_group_id,
        availability_zone=availability_zone,
        region=region,
        dry_run=dry_run,
    )
    console_data = (
        _console_create_data(
            name=mcp_name,
            config=config,
            enable_auth=enable_auth,
            network=network_payload,
            region=region,
        )
        if use_console
        else None
    )
    account_id = os.getenv("KSYUN_ACCOUNT_ID", "")
    predicted_registry = _default_container_registry(config, None)

    print_workflow_header(
        title="MCP 部署",
        subtitle="target: serverless",
        project_dir=mcp_path,
        target="serverless",
        region=region,
        mode_label="部署模式",
        mode_value=normalized_artifact_type,
        account_id=account_id or None,
    )

    detector = MCPDetector(str(mcp_path))
    detection_result = detector.detect()
    if not detection_result.is_valid:
        raise validation_error(
            "未检测到 FastMCP 项目。",
            hints=["请确保项目包含 `from fastmcp import FastMCP`。"],
        )

    _print_mcp_detection(detection_result)
    print_kv("部署名称", mcp_name)

    artifact_plan = plan_artifact_build(
        target="serverless",
        artifact_type=normalized_artifact_type,
        ks3_path=None,
        image=None,
        no_cache=no_cache,
    )
    if artifact_plan.should_clear_metadata and not dry_run:
        try:
            if clear_build_metadata(mcp_path):
                print_warn("已清除旧构建元数据 (--no-cache)")
        except Exception as e:
            print_warn(f"清理旧构建元数据失败: {e}")
    emit_no_cache_hint(plan=artifact_plan, no_cache=no_cache)

    cached_artifact_reference = None
    if not artifact_plan.should_clear_metadata:
        if normalized_artifact_type == "Code":
            cached_artifact_reference = cached_mcp_code(
                mcp_path, detection_result, region=region, bucket=ks3_bucket
            )
        else:
            cached_artifact_reference = load_cached_artifact_reference(
                mcp_path, normalized_artifact_type
            )

    resolved_artifact_plan = resolve_artifact_build_plan(
        plan=artifact_plan,
        target="serverless",
        artifact_type=normalized_artifact_type,
        dry_run=dry_run,
        deploy_name=mcp_name,
        region=region,
        account_id=account_id,
        ks3_bucket=ks3_bucket,
        registry=predicted_registry,
        explicit_reference=None,
        cached_reference=cached_artifact_reference,
    )
    if resolved_artifact_plan.reference_is_predicted:
        resolved_artifact_plan = replace(
            resolved_artifact_plan,
            reference=_predict_mcp_artifact_reference(
                artifact_type=normalized_artifact_type,
                mcp_name=mcp_name,
                region=region,
                ks3_bucket=ks3_bucket,
                registry=predicted_registry,
                account_id=account_id,
            ),
        )

    print_rule("Step 1/2 准备制品")
    artifact_reference = str(resolved_artifact_plan.reference or "")

    if not resolved_artifact_plan.will_build and artifact_reference:
        source_label = {
            "cached": "缓存制品",
            "planned_build": "预测制品",
        }.get(resolved_artifact_plan.source or "", "制品引用")
        print_kv(source_label, artifact_reference)
        if resolved_artifact_plan.source == "cached":
            print_info("检测到缓存制品，跳过重新构建")
        elif resolved_artifact_plan.source == "planned_build":
            print_info("Dry Run: 仅生成本地构建计划，不执行真实构建/上传")

    tool_names = list(detection_result.tools or [])
    if resolved_artifact_plan.will_build:
        print_rule("Step 1/2 构建与发布")
        if normalized_artifact_type == "Code":
            build_result, artifact_reference = await _build_code_artifact(
                mcp_path=mcp_path,
                mcp_name=mcp_name,
                region=region,
                ks3_bucket=ks3_bucket,
                no_cache=no_cache,
                push=True,
            )
        else:
            build_result, artifact_reference = _build_container_artifact(
                mcp_path=mcp_path,
                tag=_default_container_tag(config, None),
                registry=predicted_registry,
                no_cache=no_cache,
                push=True,
            )
        _persist_mcp_build_metadata(
            mcp_path,
            build_result,
            artifact_type=normalized_artifact_type,
            artifact_reference=artifact_reference,
        )

        if use_console:
            metadata = getattr(build_result, "metadata", None) or {}
            tool_names = list(metadata.get("tools", tool_names) or [])

    local_plan = build_workflow_local_plan(
        project_dir=mcp_path,
        framework="mcp",
        target="serverless",
        region=region,
        deploy_name=mcp_name,
        artifact_type=normalized_artifact_type,
        artifact_plan=resolved_artifact_plan,
        build_dir=str(mcp_path / ".agentengine"),
        artifact_reference=str(artifact_reference),
        no_cache=no_cache,
    )
    if dry_run_context is not None:
        dry_run_context["plan"] = local_plan

    print_rule("Step 2/2 部署 MCP Server")
    request_data = (
        {**console_data, "artifact_path": artifact_reference}
        if console_data is not None
        else _build_mcp_request_data(
            mcp_name=mcp_name,
            config=config,
            artifact_type=normalized_artifact_type,
            artifact_reference=artifact_reference,
            region=region,
            enable_auth=enable_auth,
            detection_result=detection_result,
        )
    )
    if network_payload and not use_console:
        request_data["network"] = network_payload

    list_command = f"ksadk mcp list --region {region}{management_option}"
    client = explicit_client or mcp_client(source, region=region, dry_run=dry_run)
    async with client:
        if existing_mcp_id:
            print_info(f"检测到本地状态: {existing_mcp_id}")
            print_info("执行热更新...")
            res = await client.update_mcp(existing_mcp_id, request_data)
            mcp_id = existing_mcp_id
        else:
            # create 默认开公网；update 缺省 network 时保留服务端配置。
            create_network = dict(request_data.get("network") or {})
            if "enable_public_access" not in create_network:
                create_network["enable_public_access"] = True
            create_request = {**request_data, "network": create_network}
            try:
                res = await client.create_mcp(create_request)
            except AgentEngineAPIError as exc:
                if use_console and (
                    exc.raw_code in ("TransportError", "InvalidResponse")
                    or (exc.code or 0) >= 500
                    or exc.details.get("http_status", 0) >= 500
                ):
                    err = cli_error_from_exception(exc, argv=["mcp", "deploy"])
                    err.hints.append(f"请先运行 `{list_command}` 核对服务记录。")
                    raise err from exc
                raise
            mcp_id = res.get("mcp_id") if res else None
            if not mcp_id:
                raise remote_error(
                    "创建响应缺少 MCP ID，请先查询列表核对服务记录。",
                    hints=[list_command],
                )

        endpoint = res.get("endpoint")
        mcp_url = res.get("mcp_endpoint") if use_console else None
        if not use_console and endpoint:
            mcp_url = f"{endpoint}/mcp"
        state_data = {
            "type": "mcp",
            "mcp_id": mcp_id,
            "name": mcp_name,
            "region": region,
            "artifact_type": normalized_artifact_type,
            "endpoint": endpoint,
            "mcp_endpoint": mcp_url,
            "tools": tool_names,
        }
        if use_console:
            state_data["mcp_source"] = source
        elif res.get("api_key"):
            state_data["api_key"] = res["api_key"]

        status_command = f"ksadk mcp status {mcp_id} --region {region}{management_option}"
        try:
            save_state(mcp_path, state_data)
        except OSError as exc:
            raise remote_error(
                f"服务端已返回 MCP ID {mcp_id}，本地状态保存失败。",
                hints=[f"请先运行 `{status_command}` 核对服务，避免重复部署。"],
                details={"mcp_id": mcp_id, "region": region, "source": source},
            ) from exc
        print_info("已保存状态到 .agentengine.state")
        deployment_status = "DEPLOYED"
        if use_console:
            deployment_status = res.get("status") or "UNKNOWN"
            try:
                detail = await client.get_mcp(mcp_id)
            except Exception as exc:
                print_warn(f"暂时无法查询 MCP 部署状态: {exc}")
            else:
                if detail:
                    if detail.get("status") and detail["status"] != "UNKNOWN":
                        deployment_status = detail["status"]
                    if detail.get("status_message"):
                        res["status_message"] = detail["status_message"]
                    updates = {}
                    if detail.get("tools") and detail["tools"] != tool_names:
                        updates["tools"] = detail["tools"]
                    if detail.get("mcp_endpoint") and detail["mcp_endpoint"] != mcp_url:
                        endpoint = detail.get("endpoint") or endpoint
                        mcp_url = detail["mcp_endpoint"]
                        updates.update(endpoint=endpoint, mcp_endpoint=mcp_url)
                    if updates:
                        state_data.update(updates)
                        try:
                            save_state(mcp_path, state_data)
                        except OSError:
                            print_warn(f"本地服务详情更新失败，请运行 `{status_command}` 查询。")

    print_kv("MCP ID", mcp_id)
    if use_console and "FAIL" in deployment_status.upper():
        raise remote_error(
            res.get("status_message") or "代码 MCP 部署失败。",
            hints=[status_command],
            details={"mcp_id": mcp_id, "status": deployment_status},
        )
    if use_console and deployment_status != "CREATE_SUCCESS":
        print_info(f"已提交 MCP 部署，当前状态: {deployment_status}")
        print_info(status_command)
    else:
        print_success("MCP 部署成功")
    if endpoint:
        print_kv("Endpoint", endpoint, value_style="#58a6ff")
    if mcp_url:
        print_kv("MCP URL", mcp_url, value_style="#58a6ff")
    if mcp_url:
        print_rule("调用方式")
        print_info('# Cursor/Claude: {"url": "<endpoint>/mcp"}')
        print_info('LangChain/LangGraph: MCPClientToolkit(url="<endpoint>/mcp")')
        print_info('ADK: MCPToolset.from_server(connection_params={"url": "<endpoint>/mcp"})')

    return {
        "framework": "mcp",
        "artifact_type": normalized_artifact_type.lower(),
        "artifact_source": str(resolved_artifact_plan.source or ""),
        "artifact_reused": bool((resolved_artifact_plan.source or "") == "cached"),
        "artifact_built": bool(resolved_artifact_plan.will_build),
        "artifact_reference": str(artifact_reference or ""),
        "mcp_id": str(mcp_id or ""),
        "mcp_name": str(mcp_name),
        "endpoint": str(endpoint or ""),
        "mcp_url": str(mcp_url or ""),
        "api_key_present": bool(res.get("api_key")),
        "status": deployment_status,
        "region": region,
        "tools": state_data["tools"],
    }


for command in (list_mcps, status, delete, destroy):
    mcp.add_command(command)
