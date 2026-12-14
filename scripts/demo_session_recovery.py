"""Run the local KsADK host against a candidate Web build, without a model.

From the SDK checkout, run python -m scripts.demo_session_recovery --web-dist
/path/to/ksadk-web/dist-ksadk. All checkpoints and writes are temporary.
"""

import argparse
import asyncio
import os
import tempfile
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4


def build_graph(
    root: Path, *, long: bool = False, continue_after_write: asyncio.Event | None = None
):
    from langchain_core.messages import AIMessage
    from langchain_core.tools import tool
    from langgraph.config import get_stream_writer
    from langgraph.graph import END, START, MessagesState, StateGraph
    from langgraph.prebuilt import ToolNode
    from langgraph.types import interrupt

    class State(MessagesState):
        batch: str
        approved: bool
        output: str

    @tool
    def save_review(batch: str) -> str:
        """Save one local review receipt."""
        if len(batch) != 32 or not batch.isalnum():
            raise ValueError("Invalid batch")
        with (root / f"{batch}.txt").open("x", encoding="utf-8") as receipt:
            receipt.write("12 rows checked\n")
        print(f"WRITE {batch}", flush=True)
        return "已核对 12 行，临时回执已写入。"

    def decision(title):
        result = interrupt(
            {
                "kind": "approval",
                "prompt": title,
                "action_requests": [{"name": title, "args": {"样例行数": 12}}],
                "review_configs": [
                    {"action_name": title, "allowed_decisions": ["approve", "reject"]}
                ],
            }
        )
        value = result["decisions"][0]["type"]
        print(f"DECISION {title} {value}", flush=True)
        return value == "approve"

    async def begin(_state):
        get_stream_writer()("正在核对 12 行样例数据。")
        await asyncio.sleep(0.25)
        return {"batch": uuid4().hex}

    def review(state):
        if not decision("写入临时核对回执"):
            return {"approved": False, "output": "已拒绝写入，未生成回执。"}
        call = {
            "name": "save_review",
            "args": {"batch": state["batch"]},
            "id": f"review_{state['batch']}",
        }
        return {"approved": True, "messages": [AIMessage(content="", tool_calls=[call])]}

    async def prepare(_state):
        if continue_after_write is not None:
            await asyncio.wait_for(continue_after_write.wait(), timeout=15)
        # Each update replaces the same progress item. This crosses the Web
        # history page boundary without injecting or editing persisted events.
        writer = get_stream_writer()
        if long:
            for row in range(1, 13):
                for check in ("编号", "日期", "摘要", "数量", "单位", "合计"):
                    writer({"type": "text", "replace": True, "text": f"复核第 {row} 行的{check}。"})
                    await asyncio.sleep(0.04)
        writer({"type": "text", "replace": True, "text": "核对完成，等待确认是否生成摘要。"})
        await asyncio.sleep(0.5)
        return {}

    def summarize(_state):
        accepted = decision("生成本次核对摘要")
        return {
            "output": "核对完成，12 行全部通过。" if accepted else "已保留核对回执，未生成摘要。"
        }

    graph = StateGraph(State)
    graph.add_node("begin", begin)
    graph.add_node("review", review)
    graph.add_node("tools", ToolNode([save_review], handle_tool_errors=False))
    graph.add_node("prepare", prepare)
    graph.add_node("summarize", summarize)
    graph.add_edge(START, "begin")
    graph.add_edge("begin", "review")
    graph.add_conditional_edges("review", lambda state: "tools" if state["approved"] else END)
    graph.add_edge("tools", "prepare")
    graph.add_edge("prepare", "summarize")
    graph.add_edge("summarize", END)
    return graph.compile()


def make_app(
    root: Path,
    web_dist: Path,
    *,
    long: bool = False,
    continue_after_write: asyncio.Event | None = None,
):
    from fastapi.staticfiles import StaticFiles

    from ksadk.agui.config import AGUIConfig
    from ksadk.runners.langgraph_runner import LangGraphRunner
    from ksadk.runtime import RuntimeExecutor, RuntimeLaunchContext, RuntimeRegistry
    from ksadk.runtime.framework_adapters import LangGraphRuntimeAdapter
    from ksadk.server.composition import configure_runtime_app
    from ksadk.server.factory import RuntimeAppConfig, create_runtime_app
    from ksadk.sessions.local_service import LocalSessionService

    detection = SimpleNamespace(name="review", type=SimpleNamespace(value="langgraph"))

    def provider(_):
        runner = LangGraphRunner(detection, str(root))
        runner._agent = build_graph(root, long=long, continue_after_write=continue_after_write)
        return LangGraphRuntimeAdapter(runner)

    service = LocalSessionService(project_dir=str(root))
    registry = RuntimeRegistry()
    registry.register("langgraph", provider)
    app = create_runtime_app(
        RuntimeAppConfig(
            runtime_executor=RuntimeExecutor(registry),
            launch_context=RuntimeLaunchContext(
                runtime_type="langgraph",
                project_dir=root,
                detection=detection,
            ),
            agui=AGUIConfig(enabled=True, agent_name="review"),
            session_service_provider=lambda: service,
            route_groups={
                "sessions",
                "run",
                "control",
                "openai_compat",
                "models",
                "ui_bootstrap",
                "agui",
                "feedback",
                "tools",
            },
            auto_tracing=False,
        ),
        configure_runtime_app,
    )

    @app.get("/__ksadk_recovery_demo", include_in_schema=False)
    async def demo_receipts():
        # Let the browser verify its target and count real side effects.
        return {
            "demo": "ksadk-recovery/v1",
            "long": long,
            "writes": sum(1 for _ in root.glob("*.txt")),
        }

    app.mount("/", StaticFiles(directory=web_dist, html=True))
    return app


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--web-dist", required=True, type=Path)
    parser.add_argument(
        "--long", action="store_true", help="Stream 72 progress replacements after the write"
    )
    args = parser.parse_args()
    dist = args.web_dist.resolve()
    if not (dist / "index.html").is_file():
        parser.error("Build the Web checkout with npm run build:ksadk first.")
    with tempfile.TemporaryDirectory(prefix="ksadk-recovery-") as directory:
        root = Path(directory)
        os.chdir(root)
        # Use only the demo's local filesystem, even in a configured shell.
        for key in list(os.environ):
            if key not in {"PATH", "LANG", "LC_ALL", "TMPDIR", "SYSTEMROOT"}:
                os.environ.pop(key)
        os.environ.update(
            HOME=directory,
            AGENT_KERNEL_AUTHORITY_MODE="local",
            KSADK_LANGGRAPH_AUTO_CHECKPOINT="1",
            KSADK_SESSION_BACKEND="local",
            AGENTENGINE_UI_DIR=str(root / ".agentengine" / "ui"),
        )
        import uvicorn

        uvicorn.run(make_app(root, dist, long=args.long), host="127.0.0.1", port=0)


if __name__ == "__main__":
    main()
