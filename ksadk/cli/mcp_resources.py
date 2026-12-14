"""Management commands shared by CLI-created and console-created MCPs."""

import os
import re
from contextlib import AsyncExitStack
from pathlib import Path
from typing import Any
from uuid import UUID

import click

from ksadk.api.client import DryRunExit
from ksadk.cli.agent_ref import resolve_mcp_ref
from ksadk.cli.dry_run import (
    dry_run_option,
    effective_dry_run,
    run_async_with_dry_run,
    sanitize_dry_run_request,
)
from ksadk.cli.error_utils import abort_with_cli_error, remote_error, resolution_error
from ksadk.cli.resource_common import (
    CONTEXT_SETTINGS,
    ResourceActionSet,
    ResourceDescriptor,
    ResourceListSchema,
    ResourceStatusSchema,
    build_dry_run_envelope,
    confirm_destructive,
    confirm_options,
    pagination_options,
    region_option,
    render_descriptor_list,
    render_descriptor_status,
)
from ksadk.cli.ui import (
    emit_json,
    is_json_output,
    print_info,
    print_success,
    print_warn,
    status_rich_style,
)
from ksadk.cli.ui import output_option as cli_output_option
from ksadk.deployment.state import clear_state, load_state

CONSOLE_SOURCE = "console"
ENGINE_SOURCE = "engine"
_ENGINE_ID = re.compile(r"mcp-\d{14}-[a-z0-9]{6}")


MCP_RESOURCE = ResourceDescriptor(
    name="MCP",
    summary="MCP 资源管理。",
    resource_key="mcp",
    actions=ResourceActionSet(
        list="agentengine mcp list",
        status="agentengine mcp status [mcp_ref]",
        delete="agentengine mcp delete [mcp_ref...]",
        deploy="agentengine mcp deploy",
        extra=("agentengine mcp build",),
    ),
    list_schema=ResourceListSchema(
        title="MCP 列表",
        noun="MCP",
        columns=(
            {"header": "ID", "key": "id", "style": "#58a6ff", "no_wrap": True},
            {"header": "名称", "key": "name", "style": "white"},
            {"header": "状态", "key": "status", "no_wrap": True, "justify": "center"},
            {"header": "MCP URL", "key": "mcp_url", "style": "#8b949e", "overflow": "ellipsis"},
        ),
        empty_message="没有找到已部署的 MCP",
        summary_lines=("使用 `agentengine mcp status <mcp_ref>` 查看详情。",),
    ),
    status_schema=ResourceStatusSchema(
        title="MCP 状态",
        next_steps=("agentengine mcp list",),
    ),
    examples=(
        "agentengine mcp deploy .",
        "agentengine mcp list",
        "KSYUN_REGION=cn-beijing-6 agentengine mcp status <id>",
    ),
    missing_ref_message="请指定 MCP ID/名称，或在 MCP 项目目录下运行",
    resolution_commands=("agentengine mcp list",),
    list_action_help="列出控制台代码 MCP",
    status_action_help="查看单个 MCP 状态",
    delete_action_help="删除一个或多个 MCP",
    deploy_action_help="部署 MCP 到云端",
    extra_action_help=(("build", "构建 MCP 制品"),),
)


def _abort_mcp_error(
    err: Exception,
    *,
    context: str | None = None,
    argv: list[str] | None = None,
    show_help: bool = False,
) -> None:
    abort_with_cli_error(err, context=context, argv=argv, show_help=show_help)


def _validate_management_route(source: str, management_endpoint: str | None) -> None:
    if source != CONSOLE_SOURCE and management_endpoint and management_endpoint.strip():
        raise ValueError("--management-endpoint 仅支持控制台代码 MCP。")


def mcp_client(
    source: str,
    *,
    region: str,
    dry_run: bool,
    management_endpoint: str | None = None,
):
    _validate_management_route(source, management_endpoint)
    if source == CONSOLE_SOURCE:
        from ksadk.api.mcp_console import ConsoleMCPClient

        return ConsoleMCPClient(
            region=region, dry_run=dry_run, management_endpoint=management_endpoint
        )

    from ksadk.api import AgentEngineClient

    return AgentEngineClient(region=region, dry_run=dry_run)


def mcp_source_option(func):
    return click.option(
        "--source",
        type=click.Choice([CONSOLE_SOURCE, ENGINE_SOURCE]),
        help="管理来源。list 默认查控制台，详情和删除按本地状态或 ID 选择。",
    )(func)


def mcp_management_endpoint_option(func):
    return click.option(
        "--management-endpoint",
        metavar="URL",
        help="控制台代码 MCP 的管理 API 地址，支持 HTTP(S) 和路径前缀。",
    )(func)


def _is_console_id(ref: str) -> bool:
    try:
        return str(UUID(ref)) == ref.lower()
    except ValueError:
        return False


def _target_route(
    ref: str, source: str | None, region: str | None, state: dict, *, allow_name: bool = False
) -> tuple[str, str, str]:
    """Resolve the remote identifier, source and region. Only status accepts names."""
    state_id = state.get("mcp_id")
    state_source = state.get("mcp_source") or ENGINE_SOURCE
    engine_id = _ENGINE_ID.fullmatch(ref)
    console_id = _is_console_id(ref)
    matches_id = state_id == ref or (
        state_source == CONSOLE_SOURCE and console_id and str(state_id).lower() == ref.lower()
    )
    matches_name = allow_name and not (engine_id or console_id) and state.get("name") == ref
    same_project = state.get("type") == "mcp" and (matches_id or matches_name)
    if same_project and (source is None or source == state_source):
        source = state_source
        state_region = state.get("region")
        region = region or state_region
        if not state_region or region == state_region:
            ref = state_id or ref
    source = source or (ENGINE_SOURCE if engine_id else CONSOLE_SOURCE)
    return ref, source, region or os.getenv("KSYUN_REGION") or "cn-beijing-6"


@click.command("list", context_settings=CONTEXT_SETTINGS, short_help="列出控制台代码 MCP")
@region_option()
@mcp_source_option
@mcp_management_endpoint_option
@pagination_options(default_page=1, default_size=20)
@dry_run_option()
@cli_output_option()
def list_mcps(
    region: str,
    source: str | None,
    page: int,
    size: int,
    dry_run: bool,
    output_mode: str | None,
    management_endpoint: str | None = None,
):
    """列出控制台中的代码 MCP。使用 --source engine 查询旧部署。"""
    _ = output_mode
    dry_run = effective_dry_run(dry_run)

    async def _list():
        async with mcp_client(
            source or CONSOLE_SOURCE,
            region=region,
            dry_run=dry_run,
            management_endpoint=management_endpoint,
        ) as client:
            resp = await client.list_mcps(region=region, page=page, page_size=size)
            mcps = resp.get("mcps", [])
            total = int(resp.get("total", len(mcps)) or 0)

            rows = []
            items = []
            for m in mcps:
                status = (m.get("status") or "UNKNOWN").upper()
                rows.append(
                    (
                        str(m.get("mcp_id", "-")),
                        str(m.get("name", "-")),
                        f"[{status_rich_style(status)}]{status}[/]",
                        str(m.get("mcp_endpoint") or "N/A"),
                    )
                )
                items.append(
                    {
                        "id": str(m.get("mcp_id", "-")),
                        "name": str(m.get("name", "-")),
                        "status": status,
                        "mcp_url": str(m.get("mcp_endpoint") or "N/A"),
                    }
                )

            if not render_descriptor_list(
                MCP_RESOURCE,
                rows=rows,
                total=total,
                page=page,
                size=size,
                items=items,
            ):
                return

    try:
        run_async_with_dry_run(
            _list(),
            dry_run=dry_run,
            dry_run_resource="mcp",
            dry_run_action="list",
        )
    except Exception as e:
        _abort_mcp_error(e, context="获取列表失败", argv=["mcp", "list"])


@click.command("status", context_settings=CONTEXT_SETTINGS, short_help="查看 MCP 状态")
@click.argument("mcp_ref", required=False)
@region_option(default=None, envvar=None, help_text="区域 (默认优先读取 .agentengine.state)")
@mcp_source_option
@mcp_management_endpoint_option
@dry_run_option()
@cli_output_option()
def status(
    mcp_ref: str | None,
    region: str | None,
    source: str | None,
    dry_run: bool,
    output_mode: str | None,
    management_endpoint: str | None = None,
):
    """查看 MCP 状态

    MCP_REF: MCP 的 ID 或名称。旧部署可用 --source engine 查询。
    """
    _ = output_mode
    dry_run = effective_dry_run(dry_run)

    cwd = Path(".").resolve()
    state = load_state(cwd)
    resolved = resolve_mcp_ref(mcp_ref, cwd=cwd, include_state=True)
    if not resolved:
        _abort_mcp_error(
            resolution_error(
                MCP_RESOURCE.missing_ref_message or "请指定 MCP。",
                hints=list(MCP_RESOURCE.resolution_commands),
            ),
            argv=["mcp", "status"],
        )
        return
    target_ref, source, region = _target_route(
        resolved.value, source, region, state, allow_name=True
    )
    if resolved.source != "cli":
        print_info(f"未显式指定 MCP，使用 {resolved.source_text}: {target_ref}")

    async def _get():
        async with mcp_client(
            source,
            region=region,
            dry_run=dry_run,
            management_endpoint=management_endpoint,
        ) as client:
            if (
                target_ref == state.get("mcp_id")
                or (source == CONSOLE_SOURCE and _is_console_id(target_ref))
                or (source == ENGINE_SOURCE and _ENGINE_ID.fullmatch(target_ref))
            ):
                mcp = await client.get_mcp(target_ref)
            elif source == CONSOLE_SOURCE:
                mcp = await client.get_mcp_by_name(target_ref, region=region)
            else:
                try:
                    mcp = await client.get_mcp(target_ref)
                except DryRunExit:
                    raise
                except Exception:
                    mcp = await client.get_mcp_by_name(target_ref, region=region)
            if not mcp:
                raise resolution_error(f"未找到 MCP: {target_ref}", hints=["agentengine mcp list"])

            status_text = (mcp.get("status") or "UNKNOWN").upper()
            auth_enabled = mcp.get("enable_auth")
            if source == ENGINE_SOURCE:
                auth_enabled = bool(auth_enabled)
            auth_label = {True: "已开启", False: "未开启"}.get(auth_enabled, "未知")
            status_message = mcp.get("status_message")
            fields = [
                ("ID", str(mcp.get("mcp_id", "-")), None),
                ("状态", status_text, status_rich_style(status_text)),
                ("区域", str(mcp.get("region", region)), None),
                ("Endpoint", str(mcp.get("endpoint") or "N/A"), "#58a6ff"),
                ("MCP URL", str(mcp.get("mcp_endpoint") or "N/A"), "#58a6ff"),
                ("认证", auth_label, None),
            ]
            if status_message:
                fields.append(("状态说明", str(status_message), None))
            if mcp.get("tools"):
                fields.append(("工具", ", ".join(mcp["tools"]), None))
            fields.extend(
                [
                    ("创建时间", str(mcp.get("created_at")), None),
                    ("更新时间", str(mcp.get("updated_at")), None),
                ]
            )
            render_descriptor_status(
                MCP_RESOURCE,
                subtitle=str(mcp.get("name", target_ref)),
                fields=fields,
                item={
                    "id": str(mcp.get("mcp_id", "-")),
                    "name": str(mcp.get("name", target_ref)),
                    "status": status_text,
                    "region": str(mcp.get("region", region)),
                    "endpoint": str(mcp.get("endpoint") or "N/A"),
                    "mcp_url": str(mcp.get("mcp_endpoint") or "N/A"),
                    "auth_enabled": auth_enabled,
                    **({"status_message": status_message} if status_message else {}),
                    "tools": list(mcp.get("tools") or []),
                    "created_at": str(mcp.get("created_at")),
                    "updated_at": str(mcp.get("updated_at")),
                },
            )

    try:
        run_async_with_dry_run(
            _get(),
            dry_run=dry_run,
            dry_run_resource="mcp",
            dry_run_action="status",
        )
    except Exception as e:
        _abort_mcp_error(e, context="获取状态失败", argv=["mcp", "status"])


def _render_batch_preview(requests: list[dict[str, Any]]) -> None:
    if is_json_output():
        # Preserve the single-request field for existing clients.
        envelope = build_dry_run_envelope(resource="mcp", action="delete", request=requests[0])
        emit_json({**envelope, "requests": requests})
    else:
        for request in requests:
            click.echo(request["curl"])
        click.echo(f"Dry Run 已预览 {len(requests)} 个请求，未执行删除。")


def _delete_impl(
    mcp_ids: tuple[str, ...],
    region: str | None,
    source: str | None,
    assume_yes: bool,
    dry_run: bool,
    management_endpoint: str | None = None,
):
    """删除 MCP。

    MCP_ID: 要删除的 MCP ID
    """
    from ksadk.api.mcp_console import normalize_management_endpoint

    dry_run = effective_dry_run(dry_run)
    cwd = Path.cwd()
    state = load_state(cwd)
    try:
        management_endpoint = normalize_management_endpoint(management_endpoint)
        targets = [_target_route(ref, source, region, state) for ref in mcp_ids]
        for _, target_source, _ in targets:
            _validate_management_route(target_source, management_endpoint)
    except ValueError as exc:
        _abort_mcp_error(exc, context="删除失败", argv=["mcp", "delete"])
        return
    if not confirm_destructive(
        assume_yes=assume_yes,
        dry_run=dry_run,
        prompt=f"确定要删除这 {len(mcp_ids)} 个 MCP 吗?",
    ):
        return

    async def _delete():
        clients = {}
        async with AsyncExitStack() as stack:
            failed_ids: list[str] = []
            deleted_ids: list[str] = []
            failure_reasons: dict[str, str] = {}
            previews = []
            for mcp_id, (target_id, target_source, target_region) in zip(
                mcp_ids, targets, strict=True
            ):
                try:
                    route = (target_source, target_region)
                    if route not in clients:
                        clients[route] = await stack.enter_async_context(
                            mcp_client(
                                target_source,
                                region=target_region,
                                dry_run=dry_run,
                                management_endpoint=management_endpoint,
                            )
                        )
                    success = await clients[route].delete_mcp(target_id)
                    if dry_run:
                        raise ValueError("未收到 MCP 删除请求预览。")
                except DryRunExit as exc:
                    if not dry_run or len(mcp_ids) == 1:
                        raise
                    previews.append(sanitize_dry_run_request(exc.payload))
                    continue
                except Exception as exc:
                    failed_ids.append(mcp_id)
                    reason = str(exc)
                    request_id = str(getattr(exc, "details", {}).get("request_id") or "")
                    if request_id:
                        reason = f"{reason} (RequestId: {request_id})"
                    failure_reasons[mcp_id] = reason
                    continue
                if success:
                    deleted_ids.append(mcp_id)
                    print_success(f"MCP 已删除: {mcp_id}")

                    try:
                        current = load_state(cwd)
                        if (
                            current.get("type") == "mcp"
                            and current.get("mcp_id") == target_id
                            and (current.get("mcp_source") or ENGINE_SOURCE) == target_source
                            and current.get("region", target_region) == target_region
                            and clear_state(cwd, key=target_id)
                        ):
                            print_info("本地状态文件已清理")
                    except OSError as exc:
                        print_warn(f"本地状态文件清理失败: {exc}")
                else:
                    failed_ids.append(mcp_id)
                    failure_reasons[mcp_id] = "服务端未确认删除"

            if failed_ids:
                reason_text = "; ".join(
                    f"{mcp_id}: {failure_reasons[mcp_id]}" for mcp_id in failed_ids
                )
                raise remote_error(
                    f"以下 MCP 删除失败: {', '.join(failed_ids)}。原因: {reason_text}",
                    details={
                        "deleted": deleted_ids,
                        "failed": failed_ids,
                        "errors": failure_reasons,
                    },
                )
            if previews:
                _render_batch_preview(previews)
                return None
            return {
                "targets": list(mcp_ids),
                "deleted": deleted_ids,
                "failed": failed_ids,
            }

    dry_run_kwargs: dict[str, Any] = {"dry_run": dry_run}
    if is_json_output():
        dry_run_kwargs.update(
            dry_run_resource="mcp",
            dry_run_action="delete",
        )
    try:
        result = run_async_with_dry_run(_delete(), **dry_run_kwargs)
    except Exception as e:
        _abort_mcp_error(e, context="删除失败", argv=["mcp", "delete"])
        return
    if result is not None:
        deleted_text = ", ".join(result["deleted"]) or "-"
        failed_text = ", ".join(result["failed"]) or "-"
        render_descriptor_status(
            MCP_RESOURCE,
            title="MCP 删除结果",
            subtitle=", ".join(result["targets"]) if result["targets"] else "-",
            fields=[
                ("目标数量", str(len(result["targets"])), None),
                ("已删除", deleted_text, "ok" if result["deleted"] else "muted"),
                ("失败", failed_text, "err" if result["failed"] else "muted"),
            ],
            next_steps=(
                "agentengine mcp list",
                "agentengine mcp deploy",
            ),
            action="delete",
            item=result,
        )


@click.command("delete", context_settings=CONTEXT_SETTINGS)
@click.argument("mcp_ids", nargs=-1, required=True)
@region_option(default=None, envvar=None)
@mcp_source_option
@mcp_management_endpoint_option
@confirm_options()
@dry_run_option()
@cli_output_option()
def delete(
    mcp_ids: tuple[str, ...],
    region: str | None,
    source: str | None,
    assume_yes: bool,
    dry_run: bool,
    output_mode: str | None,
    management_endpoint: str | None = None,
):
    """删除 MCP。"""
    _ = output_mode
    _delete_impl(
        mcp_ids=mcp_ids,
        region=region,
        source=source,
        assume_yes=assume_yes,
        dry_run=dry_run,
        management_endpoint=management_endpoint,
    )


@click.command("destroy", context_settings=CONTEXT_SETTINGS, hidden=True)
@click.argument("mcp_ids", nargs=-1, required=True)
@region_option(default=None, envvar=None)
@mcp_source_option
@mcp_management_endpoint_option
@confirm_options()
@dry_run_option()
@cli_output_option()
def destroy(
    mcp_ids: tuple[str, ...],
    region: str | None,
    source: str | None,
    assume_yes: bool,
    dry_run: bool,
    output_mode: str | None,
    management_endpoint: str | None = None,
):
    """删除 MCP。"""
    _ = output_mode
    _delete_impl(
        mcp_ids=mcp_ids,
        region=region,
        source=source,
        assume_yes=assume_yes,
        dry_run=dry_run,
        management_endpoint=management_endpoint,
    )
