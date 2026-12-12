"""Exercise the optional ACP entry point, real pipes, kernel and native checkpoints."""

import asyncio
import json
import os
import shutil
import sys
from pathlib import Path

import pytest

import ksadk

pytestmark = [
    pytest.mark.local_process_heavy,
    pytest.mark.skipif(os.name != "posix", reason="Requires POSIX stdio pipes"),
]


class Peer:
    def __init__(self, child, project):
        self.child = child
        self.project = project
        self.updates = []

    async def send(self, method=None, params=None, *, request_id=None, result=None):
        message = {"jsonrpc": "2.0"}
        if request_id is not None:
            message["id"] = request_id
        if method:
            message.update(method=method, params=params or {})
        else:
            message["result"] = result
        self.child.stdin.write((json.dumps(message, ensure_ascii=False) + "\n").encode())
        await self.child.stdin.drain()

    async def read(self):
        line = await asyncio.wait_for(self.child.stdout.readline(), 15)
        assert line, "ACP process closed stdout"
        assert b"private-" not in line
        message = json.loads(line)
        assert message["jsonrpc"] == "2.0"
        if message.get("method") == "session/update":
            self.updates.append(message["params"])
        return message

    async def reply(self, request_id):
        while (message := await self.read()).get("method") in (
            "session/update",
            "$/cancel_request",
        ):
            pass
        assert "method" not in message and message["id"] == request_id, message
        return message

    async def new(self):
        await self.send("session/new", {"cwd": str(self.project), "mcpServers": []}, request_id=2)
        return (await self.reply(2))["result"]["sessionId"]

    async def prompt(self, sid, text, request_id=3):
        await self.send(
            "session/prompt",
            {"sessionId": sid, "prompt": [{"type": "text", "text": text}]},
            request_id=request_id,
        )

    async def permission(self, sid, action="write"):
        await self.prompt(sid, action)
        while (request := await self.read()).get("method") == "session/update":
            pass
        assert request["method"] == "session/request_permission"
        params = request["params"]
        assert params["sessionId"] == sid
        assert [opt["kind"] for opt in params["options"]] == ["allow_once", "reject_once"]
        assert "save_preview" in params["toolCall"]["title"]
        args = {"rows": 12} if action == "write" else {"mode": action}
        assert params["toolCall"]["rawInput"] == {**args, "token": "[REDACTED]"}
        return request

    def text(self, sid):
        return "".join(
            row["update"]["content"]["text"]
            for row in self.updates
            if row["sessionId"] == sid and row["update"]["sessionUpdate"] == "agent_message_chunk"
        )


@pytest.fixture
async def peer(tmp_path):
    acp = pytest.importorskip("acp")
    project = tmp_path / "example"
    project.mkdir()
    shutil.copyfile(Path(__file__).parent / "fixtures" / "agent.py", project / "agent.py")
    paths = (Path(pkg.__file__).resolve().parents[1] for pkg in [ksadk, acp])
    env = {
        "PATH": os.environ["PATH"],
        "PYTHONPATH": os.pathsep.join(map(str, paths)),
        "HOME": str(tmp_path),
        "TMPDIR": str(tmp_path),
        "PYTHONNOUSERSITE": "1",
        # An unrelated parent shell must not select a remote checkpoint.
        "KSADK_LANGGRAPH_CHECKPOINT_DSN": "unused-fixture",
        "KSADK_CHECKPOINT_DSN": "unused-fixture",
        "KSADK_CHECKPOINT_PATH": str(tmp_path / "foreign.sqlite"),
    }
    with (tmp_path / "diagnostics").open("wb") as diagnostics:
        child = await asyncio.create_subprocess_exec(
            sys.executable,
            "-B",
            "-P",
            "-u",
            "-m",
            "ksadk.acp",
            str(project),
            cwd=tmp_path,
            env=env,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=diagnostics,
        )
        try:
            client = Peer(child, project)
            await client.send("initialize", {"protocolVersion": 1}, request_id=1)
            hello = (await client.reply(1))["result"]
            assert hello["protocolVersion"] == 1
            assert not hello["agentCapabilities"].get("loadSession")
            yield client
        finally:
            child.stdin.close()
            try:
                await asyncio.wait_for(child.wait(), 10)
            except TimeoutError:
                child.kill()
                await child.wait()
                raise
        assert child.returncode == 0
        assert await child.stdout.read() == b""
    diagnostics = (tmp_path / "diagnostics").read_bytes()
    assert b"project diagnostic" in diagnostics and b"native diagnostic" in diagnostics
    assert not (tmp_path / "foreign.sqlite").exists()
    assert not list(tmp_path.glob("ksadk-acp-*"))


async def test_text_is_streamed_once_and_history_is_scoped(peer):
    a, b = await peer.new(), await peer.new()
    assert a != b
    for sid, value, expected in [(a, "你好", "你好"), (b, "b", "b"), (a, "next", "你好 / next")]:
        peer.updates.clear()
        await peer.prompt(sid, value)
        assert (await peer.reply(3))["result"]["stopReason"] == "end_turn"
        assert all(u["sessionId"] == sid for u in peer.updates)
        assert len(peer.updates) >= 2
        assert peer.text(sid) == "开始 🌏\n\nSeen " + expected


@pytest.mark.parametrize("cancel", [False, True])
async def test_first_model_token_reaches_the_client_before_the_model_can_finish(peer, cancel):
    sid = await peer.new()
    await peer.prompt(sid, "stream")
    while not peer.text(sid).endswith("半句🌙"):
        assert (await peer.read()).get("method") == "session/update"
    assert not (peer.project / "resumed").exists()
    if cancel:
        await peer.send("session/cancel", {"sessionId": sid})
    else:
        (peer.project / "continue").touch()
    result = await peer.reply(3)
    assert result["result"]["stopReason"] == ("cancelled" if cancel else "end_turn")
    assert (peer.project / "resumed").exists()
    assert peer.text(sid) == "开始 🌏\n\n半句🌙" + ("" if cancel else "，完成。")
    chunks = [
        row["update"]
        for row in peer.updates
        if row["update"]["sessionUpdate"] == "agent_message_chunk"
    ]
    progress_id, model_id = chunks[0]["messageId"], chunks[1]["messageId"]
    assert progress_id and model_id and progress_id != model_id
    assert all(row["messageId"] == model_id for row in chunks[1:])
    await peer.prompt(sid, "again")
    assert (await peer.reply(3))["result"]["stopReason"] == "end_turn"
    assert peer.text(sid).endswith("again")


async def test_child_answer_requires_public_visibility_and_a_root_output_ref(peer):
    sid = await peer.new()
    for mode in ("ignore", "hidden", "public"):
        peer.updates.clear()
        await peer.prompt(sid, "nested-" + mode)
        assert (await peer.reply(3))["result"]["stopReason"] == "end_turn"
        assert peer.text(sid) == ("delegated" if mode == "public" else "")


async def test_reject_then_approve_and_verify_one_native_write(peer):
    sid = await peer.new()
    receipts = peer.project / "receipts"
    for choice in ("reject", "approve"):
        peer.updates.clear()
        request = await peer.permission(sid)
        assert not receipts.exists()
        await peer.send(
            request_id=request["id"],
            result={"outcome": {"outcome": "selected", "optionId": choice}},
        )
        assert (await peer.reply(3))["result"]["stopReason"] == "end_turn"
        assert peer.text(sid).endswith(choice)
        tools = [row["update"] for row in peer.updates if "toolCallId" in row["update"]]
        assert {t["toolCallId"] for t in tools} == {request["params"]["toolCall"]["toolCallId"]}
        assert [t["status"] for t in tools] == [
            "pending",
            "completed" if choice == "approve" else "failed",
        ]
    assert receipts.read_text() == "approved\n"


async def test_native_tool_execution_is_separate_from_the_approval(peer):
    for mode, choice in [("execute", "reject"), ("execute", "approve"), ("error", "approve")]:
        sid = await peer.new()
        peer.updates.clear()
        request = await peer.permission(sid, mode)
        approval = request["params"]["toolCall"]["toolCallId"]
        await peer.send(
            request_id=request["id"],
            result={"outcome": {"outcome": "selected", "optionId": choice}},
        )
        assert (await peer.reply(3))["result"]["stopReason"] == "end_turn"
        updates = [row["update"] for row in peer.updates if "toolCallId" in row["update"]]
        decisions = [u for u in updates if u["toolCallId"] == approval]
        runs = [u for u in updates if u["toolCallId"] != approval]
        assert decisions[-1]["rawOutput"]["decision"] == (
            "approved" if choice == "approve" else "rejected"
        )
        receipt = peer.project / "executions"
        if choice == "reject":
            assert not runs and not receipt.exists()
            continue
        assert receipt.read_text() == "saved\n"
        assert [u["status"] for u in runs] == [
            "in_progress",
            "completed" if mode == "execute" else "failed",
        ]
        assert runs[0]["title"] == "save_preview"
        assert runs[0]["toolCallId"] == runs[1]["toolCallId"]
        assert all("rawInput" not in u and "rawOutput" not in u for u in runs)


async def test_cancel_during_a_tool_reports_unknown_outcome_without_claiming_success(peer):
    sid = await peer.new()
    request = await peer.permission(sid, "slow")
    approval = request["params"]["toolCall"]["toolCallId"]
    await peer.send(
        request_id=request["id"],
        result={"outcome": {"outcome": "selected", "optionId": "approve"}},
    )
    async with asyncio.timeout(10):
        while not (peer.project / "running").exists():
            await asyncio.sleep(0.02)
        while not any(u["update"].get("status") == "in_progress" for u in peer.updates):
            assert (await peer.read())["method"] == "session/update"
    await peer.send("session/cancel", {"sessionId": sid})
    assert (await peer.reply(3))["result"]["stopReason"] == "cancelled"
    runs = [
        row["update"]
        for row in peer.updates
        if row["update"].get("toolCallId") not in (None, approval)
    ]
    assert [u["status"] for u in runs] == ["in_progress", "failed"]
    assert "outcome unconfirmed" in runs[-1]["title"]
    assert not (peer.project / "executions").exists()


async def test_cancel_interrupts_native_execution_and_releases_the_session(peer):
    sid = await peer.new()
    await peer.prompt(sid, "wait")
    async with asyncio.timeout(8):
        while not (peer.project / "waiting").exists():
            await asyncio.sleep(0.02)
    await peer.send("session/cancel", {"sessionId": sid})
    assert (await peer.reply(3))["result"]["stopReason"] == "cancelled"
    assert (peer.project / "stopped").exists()
    assert "Seen" not in peer.text(sid)
    await peer.prompt(sid, "again")
    assert (await peer.reply(3))["result"]["stopReason"] == "end_turn"
    assert peer.text(sid).endswith("again")


async def test_declines_untrusted_paths_servers_and_unsupported_inputs(peer, tmp_path):
    for params in [
        {"cwd": str(tmp_path)},
        {"cwd": "."},
        {
            "cwd": str(peer.project),
            "mcpServers": [{"name": "test", "command": "unknown", "args": [], "env": []}],
        },
    ]:
        await peer.send("session/new", params, request_id=4)
        assert (await peer.reply(4))["error"]["code"] == -32602
    await peer.prompt("not-a-session", "write")
    assert (await peer.reply(3))["error"]["code"] == -32602
    sid = await peer.new()
    await peer.send("session/load", {"sessionId": sid, "cwd": str(peer.project)}, request_id=5)
    assert (await peer.reply(5))["error"]["code"] == -32601
    for value in ("form", "fail"):
        await peer.prompt(sid, value)
        assert "error" in await peer.reply(3)
    assert not (peer.project / "receipts").exists()


async def test_pending_permission_is_scoped_and_late_approval_cannot_resume_it(peer):
    waiting, independent = await peer.new(), await peer.new()
    request = await peer.permission(waiting)
    await peer.prompt(waiting, "overlap", request_id=7)
    assert (await peer.reply(7))["error"]["code"] == -32600
    await peer.prompt(independent, "other", request_id=8)
    assert (await peer.reply(8))["result"]["stopReason"] == "end_turn"
    assert peer.text(independent) == "开始 🌏\n\nSeen other"
    assert "other" not in peer.text(waiting)
    await peer.send("session/cancel", {"sessionId": waiting})
    assert (await peer.reply(3))["result"]["stopReason"] == "cancelled"
    await peer.send(
        request_id=request["id"],
        result={"outcome": {"outcome": "selected", "optionId": "approve"}},
    )
    await peer.prompt(waiting, "next")
    assert (await peer.reply(3))["result"]["stopReason"] == "end_turn"
    assert peer.text(waiting).endswith("next")
    assert "overlap" not in peer.text(waiting)
    assert not (peer.project / "receipts").exists()


async def test_unknown_permission_option_never_grants_and_a_dismissal_stops(peer):
    sid = await peer.new()
    request = await peer.permission(sid)
    await peer.send(
        request_id=request["id"],
        result={"outcome": {"outcome": "selected", "optionId": "allow_always"}},
    )
    assert "error" in await peer.reply(3)
    request = await peer.permission(sid)
    await peer.send(request_id=request["id"], result={"outcome": {"outcome": "cancelled"}})
    assert (await peer.reply(3))["result"]["stopReason"] == "cancelled"
    assert not (peer.project / "receipts").exists()


async def test_cancel_before_first_frame_does_not_leave_an_active_turn(peer):
    sid = await peer.new()
    await peer.prompt(sid, "wait")
    await peer.send("session/cancel", {"sessionId": sid})
    assert (await peer.reply(3))["result"]["stopReason"] == "cancelled"
    await peer.prompt(sid, "fresh")
    assert (await peer.reply(3))["result"]["stopReason"] == "end_turn"
    assert peer.text(sid).endswith("fresh")


async def test_hosted_mode_fails_before_loading_project_code(tmp_path):
    acp = pytest.importorskip("acp")
    paths = (Path(pkg.__file__).resolve().parents[1] for pkg in [ksadk, acp])
    (tmp_path / "agent.py").write_text(
        "from pathlib import Path\nPath('imported').touch()\n", encoding="utf-8"
    )
    child = await asyncio.create_subprocess_exec(
        sys.executable,
        "-B",
        "-P",
        "-m",
        "ksadk.acp",
        str(tmp_path),
        env={
            "PATH": os.environ["PATH"],
            "HOME": str(tmp_path),
            "TMPDIR": str(tmp_path),
            "PYTHONPATH": os.pathsep.join(map(str, paths)),
            "PYTHONNOUSERSITE": "1",
            "AGENT_KERNEL_AUTHORITY_MODE": "hosted",
        },
        cwd=tmp_path,
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    stdout, stderr = await asyncio.wait_for(child.communicate(b""), 10)
    assert child.returncode != 0 and not stdout
    assert b"standalone local runtime" in stderr
    assert not (tmp_path / "imported").exists()
