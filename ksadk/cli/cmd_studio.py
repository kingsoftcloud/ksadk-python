"""Desktop entry point shared by agentengine and ksadk. No project imports."""

from __future__ import annotations

import os
import platform
import subprocess
import sys
from pathlib import Path

import click

from ksadk.cli import studio_desktop as desktop
from ksadk.cli.dry_run import is_global_dry_run_enabled
from ksadk.version import VERSION


class DesktopCommand(click.Command):
    def parse_args(self, ctx, args):
        retired = {
            "-p",
            "--port",
            "--no-open",
            "--env-file",
            "--codex-proxy",
            "--background-connection-ref",
            "--background-e2b-domain",
        }
        if any(arg.partition("=")[0] in retired or arg.startswith("-p") for arg in args):
            raise click.UsageError(
                "独立 Studio 不接受旧服务参数。请在应用中设置连接和代理。"
                "调试单个项目请用 ksadk web，旧工作台请在独立环境保留 ksadk==0.8.10。"
            )
        return super().parse_args(ctx, args)


@click.command(cls=DesktopCommand)
@click.argument("workspace", required=False, type=click.Path(path_type=Path))
@click.option("--doctor", is_flag=True, help="离线诊断，不读取项目设置。")
@click.option("--version", "show_version", is_flag=True, help="查看 SDK 和已安装桌面版本。")
@click.option("--install", is_flag=True, help="校验并安装官方稳定版。")
def studio(workspace, doctor, show_version, install):
    """打开独立 AgentKit Studio，可选指定已有工作区。"""
    if is_global_dry_run_enabled():
        click.echo("Dry run · studio")
        return
    if sum([doctor, show_version, install]) > 1 or (
        workspace and (doctor or show_version or install)
    ):
        raise click.UsageError("请分别执行诊断、安装或打开工作区。")
    try:
        target = desktop.target_platform()
        if doctor or show_version:
            app = desktop.detect(target)
            click.echo(
                f"KsADK {VERSION} · {platform.system()} {platform.machine()} · "
                f"AgentKit Studio {app.version if app else '未安装或未通过验证'}"
            )
            if doctor:
                click.echo(
                    f"平台 {target or '不支持'} · 工作区协议 "
                    f"{desktop.protocol_status() if app else '不可用'}"
                )
                click.echo(f"安装或升级请访问 {desktop.SITE}")
            return
        if (
            not target
            or not sys.stdin.isatty()
            or any(os.getenv(k) for k in ("CI", "SSH_CONNECTION", "SSH_TTY"))
        ):
            raise click.ClickException(
                f"需要受支持的本地图形终端。无桌面调试请用 ksadk web。{desktop.SITE}"
            )
        if workspace:
            if not workspace.is_dir():
                raise click.UsageError("工作区不存在，请先确认路径并自行创建目录。")
            workspace = workspace.resolve(strict=True)
        app = desktop.detect(target)
        if not app:
            if not install and not click.confirm(
                "未检测到可信应用，查看官方稳定版安装信息？", default=False
            ):
                return
            from ksadk.cli.studio_install import install_stable

            if not install_stable(target):
                return
            app = desktop.detect(target)
            if not app:
                raise click.ClickException(
                    f"尚未发现通过校验的安装。请检查系统安装结果。{desktop.SITE}"
                )
        if install:
            click.echo(f"已安装 AgentKit Studio {app.version}")
            return
        desktop.launch(app, workspace)
        click.echo(
            "工作区已打开。" if workspace else "已请求激活 AgentKit Studio，可在应用中选择项目。"
        )
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        raise click.ClickException(
            f"无法验证或启动 Studio，请运行 studio --doctor。{desktop.SITE}"
        ) from error
