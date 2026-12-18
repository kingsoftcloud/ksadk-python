"""Cold-install smoke for the native runtime, file tools and replay without Studio."""

from __future__ import annotations

import argparse
import asyncio
import importlib.abc
import importlib.metadata
import importlib.util
import json
import os
import sys
import tempfile
from pathlib import Path

DENIED = {
    "langgraph",
    "langchain",
    "langchain_core",
    "langchain_openai",
    "deepagents",
    "sqlalchemy",
}


class NoFrameworks(importlib.abc.MetaPathFinder):
    def find_spec(self, fullname, path=None, target=None):  # noqa: ANN001
        if fullname.split(".")[0] in DENIED:
            raise ModuleNotFoundError("framework forbidden in Native smoke", name=fullname)


async def exercise(directory: Path, *, streaming: bool, durable: bool | None) -> dict:
    from ksadk.events.canonical import ItemCompleted, RunCompleted
    from ksadk.harness.native.completion import CompletionCandidate, TaskContract
    from ksadk.harness.native.context_runtime import ContextPlanner
    from ksadk.harness.native.model import (
        ModelProfile,
        ModelStreamEvent,
        ModelToolCall,
        normalize_response,
    )
    from ksadk.harness.native.ports import (
        RunConfiguration,
        ToolDefinition,
        ToolResult,
        VerificationBundle,
    )
    from ksadk.harness.native.state import RunScope
    from ksadk.harness.native_facade import NativeHarnessEngine
    from ksadk.harness.native_runtime import NativeRuntimeAdapter
    from ksadk.harness.spec import HarnessSpec, ModelBinding, PromptSpec
    from ksadk.harness.stores.native_memory import MemoryRunStore
    from ksadk.harness.stores.native_sqlite import SQLiteRunStore
    from ksadk.runtime import StartRequest

    os.environ["AGENTENGINE_UI_DIR"] = str(directory)
    from ksadk.toolsets.workspace import read_workspace_file, workspace_root

    root = workspace_root()
    assert root.is_relative_to(directory.resolve())
    root.mkdir(parents=True, exist_ok=True)
    (root / "proof.txt").write_text("NATIVE_INSTALL_FILE")
    calls = []

    class FixtureModel:
        async def complete(self, req):
            args = dict(request_id=req.request_id, attempt_id=req.attempt_id)
            if not calls:
                return normalize_response(
                    **args,
                    tool_calls=(
                        ModelToolCall(
                            call_id="read-1",
                            name="read_workspace_file",
                            arguments={"path": "proof.txt"},
                        ),
                    ),
                )
            assert "NATIVE_INSTALL_FILE" in str(req)
            return normalize_response(**args, text="read completed")

        async def stream(self, req):
            yield ModelStreamEvent(
                kind="final",
                request_id=req.request_id,
                attempt_id=req.attempt_id,
                seq=1,
                result=await self.complete(req),
            )

    class Tools:
        async def execute(self, req):
            assert req.call.name == "read_workspace_file"
            result = read_workspace_file(**req.call.arguments)
            assert "NATIVE_INSTALL_FILE" in str(result)
            calls.append(req.call.call_id)
            return ToolResult(status="ok", content=result)

    class Verifier:
        async def verify(self, req):
            return VerificationBundle(
                candidate=CompletionCandidate(
                    candidate_id=req.candidate_id,
                    final_text=req.final_text,
                    subject_digest="fixture",
                    subject_context_digest=req.subject_context_digest,
                    environment_digest="fixture",
                ),
                report=None,
            )

    scope = RunScope(tenant_id="tenant", workspace_id="workspace", user_id="user", agent_id="agent")
    config = RunConfiguration(
        profile=ModelProfile(
            profile_id="fixture", profile_version="1", provider_family="test", streaming=streaming
        ),
        contract=TaskContract(revision="1", items=()),
        tools=(
            ToolDefinition(
                name="read_workspace_file", description="Read file", parameters={"type": "object"}
            ),
        ),
        instructions="Read the file.",
    )
    spec = HarnessSpec(
        agent_revision_ref="agent-revision://agent@1",
        model=ModelBinding(profile_ref="model-profile://fixture@1"),
        prompt=PromptSpec(instructions="Read the file."),
    )

    def runtime(store):
        engine = NativeHarnessEngine(
            scope=scope,
            configuration=config,
            model=FixtureModel(),
            tools=Tools(),
            verifier=Verifier(),
            store=store,
            context_planner=ContextPlanner(count_tokens=len, tokenizer_id="fixture"),
        )
        return NativeRuntimeAdapter(
            spec,
            engine=engine,
            scope=scope,
            configuration=config,
            store=store,
            durable=durable is not False,
        )

    path = directory / "run.sqlite"
    adapter = runtime(MemoryRunStore() if durable is False else SQLiteRunStore(path))
    handle = await adapter.start(
        StartRequest(input="Read proof.txt", user_id="user", session_id="session", agent_id="agent")
    )
    events = tuple([event async for event in adapter.stream(handle)])
    assert any(isinstance(e, RunCompleted) for e in events), [type(e).__name__ for e in events]
    assert sum(isinstance(e, ItemCompleted) and e.item_kind == "tool_call" for e in events) == 1
    if durable is not False:
        adapter = runtime(SQLiteRunStore(path))
    assert adapter.replay(handle) == events and calls == ["read-1"]
    assert not any(name.startswith("ksadk.studio") for name in sys.modules)
    return {
        "engine": "native",
        "durable": durable is not False,
        "streaming": streaming,
        "storage_selection": "sqlite" if durable is not False else "memory",
        "tool_calls": len(calls),
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--streaming", action="store_true")
    storage = parser.add_mutually_exclusive_group()
    storage.add_argument("--durable", action="store_const", const=True, dest="durable")
    storage.add_argument("--memory", action="store_const", const=False, dest="durable")
    parser.set_defaults(durable=None)
    parser.add_argument("--require-clean-install", action="store_true")
    args = parser.parse_args()
    sys.meta_path.insert(0, NoFrameworks())
    distributions = sorted(d.metadata["Name"] for d in importlib.metadata.distributions())
    framework_packages = [
        name
        for name in distributions
        if name.lower().replace("_", "-").startswith(("langgraph", "langchain", "deepagents"))
    ]
    if args.require_clean_install:
        assert importlib.util.find_spec("ksadk.studio") is None
        assert Path(sys.prefix) in Path(importlib.util.find_spec("ksadk").origin).parents
    with tempfile.TemporaryDirectory(prefix="ksadk-native-install-") as temporary:
        result = asyncio.run(
            exercise(Path(temporary), streaming=args.streaming, durable=args.durable)
        )
    result["installed_frameworks"] = framework_packages
    print(json.dumps(result, sort_keys=True))


if __name__ == "__main__":
    main()
