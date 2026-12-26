"""Link to the standalone Studio download without loading a project."""

import os
import sys
import webbrowser

import click

from ksadk.cli.dry_run import is_global_dry_run_enabled

SITE = "https://kingsoftcloud.github.io/agentkit-studio/"


@click.command(
    help=f"打开 AgentKit Studio 官网，手动下载安装。\n\n\b\n{SITE}",
    context_settings={"allow_extra_args": True, "ignore_unknown_options": True},
)
@click.pass_context
def studio(ctx: click.Context):
    # Avoid echoing legacy workspace paths or option values in usage errors.
    if ctx.args:
        raise click.UsageError("studio 仅提供官网下载地址，无需参数。调试项目请用 ksadk web .")
    click.echo(f"AgentKit Studio 官网\n{SITE}")
    if is_global_dry_run_enabled():
        click.echo("Dry run · studio")
        return
    if not sys.stdin.isatty() or not sys.stdout.isatty():
        return
    if any(os.getenv(key) for key in ("CI", "SSH_CONNECTION", "SSH_TTY", "SSH_CLIENT")):
        return
    if sys.platform.startswith("linux") and not (
        os.getenv("DISPLAY") or os.getenv("WAYLAND_DISPLAY")
    ):
        return
    try:
        webbrowser.open(SITE)
    except (OSError, webbrowser.Error):
        pass  # The printed URL also works without a default browser.
