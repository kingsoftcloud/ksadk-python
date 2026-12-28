"""Serve one explicitly trusted local LangGraph project over ACP v1 stdio."""

from __future__ import annotations

import argparse
import asyncio
import os
import sys
from contextlib import ExitStack, redirect_stdout
from pathlib import Path
from tempfile import TemporaryDirectory


async def _serve(
    project: Path, workspace: Path, protocol_out, state_dir: Path | None, save_history: bool
) -> None:
    from acp import run_agent
    from acp.stdio import stdio_streams

    # The ACP SDK binds its POSIX write pipe at setup. Never run project
    # imports or concurrent tasks with stdout pointing at the protocol pipe.
    with redirect_stdout(protocol_out):
        reader, writer = await stdio_streams()
    from ksadk.acp.agent import LocalAgent
    from ksadk.acp.state import NativeSessions, prepare_directory
    from ksadk.cli.runtime_bootstrap import create_local_runtime_composition
    from ksadk.detection import FrameworkDetector, FrameworkType
    from ksadk.kernel import ingress
    from ksadk.kernel.local_interactions import LocalInteractionRuntime
    from ksadk.sessions.local_service import LocalSessionService

    if (
        ingress.authority_mode() != "local"
        or any(
            os.getenv(name, "").strip()
            for name in (
                "AGENT_CONTROL_JWKS_URL",
                "AGENT_RUNTIME_ID",
                "KSADK_A2A_RUNTIME_ID",
                "AGENT_KERNEL_ENABLED",
                "KSADK_AGENT_KERNEL",
            )
        )
        or os.getenv("AGENTENGINE_MANAGED_RUNTIME") == "1"
    ):
        raise SystemExit("ACP stdio requires a standalone local runtime")

    with TemporaryDirectory(prefix="ksadk-acp-") as directory, ExitStack() as cleanup:
        db = Path(directory) / "sessions.sqlite"
        sessions = None
        if state_dir is not None:
            try:
                database = prepare_directory(
                    state_dir, project, workspace, save_history=save_history
                )
                sessions = NativeSessions(database, save_history=save_history)
                cleanup.callback(sessions.close)
            except (OSError, ValueError):
                raise SystemExit(
                    "ACP requires a private absolute --state-dir for this project, workspace "
                    "and history setting"
                ) from None
        # Framework DSNs take precedence over the local checkpoint backend.
        # This process owns its SDK storage; never select an inherited DB.
        for key in (
            "KSADK_LANGGRAPH_CHECKPOINT_DSN",
            "KSADK_CHECKPOINT_DSN",
            "KSADK_SESSION_DSN",
            "KSADK_STM_URL",
            "KSADK_STM_DB_URL",
        ):
            os.environ.pop(key, None)
        os.environ.update(
            KSADK_STM_BACKEND="sqlite",
            KSADK_STM_PATH=str(db),
            KSADK_SESSION_BACKEND="sqlite",
            KSADK_SESSION_PATH=str(db),
            KSADK_LANGGRAPH_AUTO_CHECKPOINT="1",
            KSADK_CHECKPOINT_BACKEND="sqlite",
            KSADK_CHECKPOINT_PATH=str(
                sessions.database if sessions else Path(directory) / "checkpoints.sqlite"
            ),
        )
        # Project selection happens once, from argv, never from session/new.
        os.chdir(project)
        detection = FrameworkDetector(str(project)).detect()
        if detection.type != FrameworkType.LANGGRAPH:
            raise SystemExit("ACP stdio requires a local LangGraph project")
        composition = create_local_runtime_composition(detection, project)
        context = composition.launch_context
        service = LocalSessionService(db)
        local = LocalInteractionRuntime(
            provider=lambda: composition.executor.create_adapter(context),
            launch_context=context,
            session_service=lambda: service,
            agent_name=detection.name,
        )
        try:
            runtime = await local.ensure()
            if runtime is None:
                raise SystemExit("ACP stdio requires native LangGraph checkpoint support")
            if sessions:
                try:
                    await sessions.bind(local.adapter.runtime.runner)
                except Exception:
                    raise SystemExit(
                        "ACP --state-dir requires the SDK-managed local SQLite checkpointer"
                    ) from None
            agent = LocalAgent(workspace, context, runtime.kernel_store, sessions)
            await run_agent(agent, input_stream=writer, output_stream=reader)
        finally:
            await local.close()


def main() -> None:
    parser = argparse.ArgumentParser(prog="python -m ksadk.acp", description=__doc__)
    parser.add_argument("project", type=Path, help="trusted project to import and execute locally")
    parser.add_argument(
        "--workspace", type=Path, help="only accepted client cwd (defaults to the project)"
    )
    parser.add_argument(
        "--state-dir",
        type=Path,
        help="resume settled sessions using a private absolute directory (default: temporary)",
    )
    parser.add_argument(
        "--save-history",
        action="store_true",
        help="store plaintext ACP updates for session/load (requires --state-dir)",
    )
    args = parser.parse_args()
    if args.save_history and args.state_dir is None:
        parser.error("--save-history requires --state-dir")
    if os.name != "posix":
        parser.error("ACP stdio currently requires POSIX pipes")
    if not args.project.is_dir() or (args.workspace and not args.workspace.is_dir()):
        parser.error("project and workspace must be existing directories")
    project = args.project.resolve()
    workspace = (args.workspace or project).resolve()

    # Capture fd 1 before importing the adapter or the graph. This covers
    # print(), native libraries and inherited child descriptors alike.
    sys.stdout.flush()
    with os.fdopen(os.dup(1), "wb", buffering=0) as protocol_out:
        os.dup2(2, 1)
        try:
            asyncio.run(_serve(project, workspace, protocol_out, args.state_dir, args.save_history))
        except ModuleNotFoundError as exc:
            if exc.name != "acp":
                raise
            parser.error("install ksadk[acp] to enable Agent Client Protocol stdio")


if __name__ == "__main__":
    main()
