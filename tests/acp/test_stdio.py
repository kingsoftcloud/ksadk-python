"""Exercise the optional ACP entry point, real pipes, kernel and native checkpoints."""

import asyncio
import json
import os
import shutil
import signal
import sys
from contextlib import asynccontextmanager
from pathlib import Path
from tempfile import mkdtemp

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

    async def read(self, *, timeout=15):
        line = await asyncio.wait_for(self.child.stdout.readline(), timeout)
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

    async def close(self, sid):
        await self.send("session/close", {"sessionId": sid}, request_id=8)
        response = await self.reply(8)
        assert response.get("result") == {}, response

    async def resume(self, sid, **overrides):
        params = {"sessionId": sid, "cwd": str(self.project), "mcpServers": [], **overrides}
        before = len(self.updates)
        await self.send("session/resume", params, request_id=6)
        response = await self.reply(6)
        # A Client already has its transcript. Resume must never replay it.
        assert len(self.updates) == before
        return response

    async def load(self, sid, **overrides):
        params = {"sessionId": sid, "cwd": str(self.project), "mcpServers": [], **overrides}
        await self.send("session/load", params, request_id=7)
        return await self.reply(7)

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


async def start_agent(
    project, home, *, state=None, history=False, diagnostics=asyncio.subprocess.PIPE, **options
):
    acp = pytest.importorskip("acp")
    paths = (Path(pkg.__file__).resolve().parents[1] for pkg in [ksadk, acp])
    env = {
        "PATH": os.environ["PATH"],
        "PYTHONPATH": os.pathsep.join(map(str, paths)),
        "HOME": str(home),
        "TMPDIR": str(home),
        "PYTHONNOUSERSITE": "1",
        # An unrelated parent shell must not select a remote checkpoint.
        "KSADK_LANGGRAPH_CHECKPOINT_DSN": "unused-fixture",
        "KSADK_CHECKPOINT_DSN": "unused-fixture",
        "KSADK_CHECKPOINT_PATH": str(home / "foreign.sqlite"),
        **options,
    }
    return await asyncio.create_subprocess_exec(
        sys.executable,
        "-B",
        "-P",
        "-u",
        "-m",
        "ksadk.acp",
        str(project),
        *(["--state-dir", str(state)] if state else []),
        *(["--save-history"] if history else []),
        cwd=home,
        env=env,
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=diagnostics,
    )


@asynccontextmanager
async def open_peer(tmp_path, *, persistent=False, history=False, killed=False):
    project = tmp_path / "example"
    if not project.exists():
        project.mkdir()
        shutil.copyfile(Path(__file__).parent / "fixtures" / "agent.py", project / "agent.py")
    state = tmp_path / "state" if persistent else None
    home = Path(mkdtemp(dir=tmp_path))
    with (home / "diagnostics").open("wb") as diagnostics:
        child = await start_agent(
            project, home, state=state, history=history, diagnostics=diagnostics
        )
        try:
            client = Peer(child, project)
            await client.send("initialize", {"protocolVersion": 1}, request_id=1)
            # Before advertising capabilities the process imports the project
            # and validates its actual checkpointer. Budget cold startup only
            # on this first frame. Never skip unsolicited updates at startup.
            first = await client.read(timeout=45)
            assert first.get("id") == 1 and "method" not in first, first
            hello = first["result"]
            assert hello["protocolVersion"] == 1
            assert bool(hello["agentCapabilities"].get("loadSession")) is history
            capabilities = hello["agentCapabilities"].get("sessionCapabilities", {})
            assert ("resume" in capabilities) == persistent
            client.capabilities = capabilities
            yield client
        finally:
            child.stdin.close()
            try:
                await asyncio.wait_for(child.wait(), 10)
            except TimeoutError:
                child.kill()
                await child.wait()
                raise
        assert child.returncode == (-signal.SIGKILL if killed else 0)
        remaining = await child.stdout.read()
        if killed:
            assert b"private-" not in remaining
            for line in remaining.splitlines():
                assert json.loads(line)["method"] == "session/update"
        else:
            assert remaining == b""
    diagnostics = (home / "diagnostics").read_bytes()
    assert b"project diagnostic" in diagnostics and b"native diagnostic" in diagnostics
    assert not (home / "foreign.sqlite").exists()
    if not killed:
        assert not list(home.glob("ksadk-acp-*"))


@pytest.fixture
async def peer(tmp_path):
    async with open_peer(tmp_path) as client:
        yield client


async def test_session_resume_requires_explicit_storage(peer, tmp_path):
    assert (await peer.resume(await peer.new()))["error"]["code"] == -32601
    # The SDK should not parse even malformed payloads for disabled routes.
    for method in ("session/resume", "session/load"):
        await peer.send(method, {}, request_id=5)
        assert (await peer.reply(5))["error"]["code"] == -32601
    assert not (tmp_path / "state").exists()


async def test_load_history_replays_only_public_updates_without_reexecuting_tools(tmp_path):
    expected = []
    async with open_peer(tmp_path, persistent=True, history=True) as first:
        sid, other = await first.new(), await first.new()
        await first.send("session/load", {}, request_id=5)
        assert (await first.reply(5))["error"]["code"] == -32602
        await first.prompt(other, "isolated")
        assert (await first.reply(3))["result"]["stopReason"] == "end_turn"
        for text in ("hello 🌏", "execute"):
            first.updates.clear()
            if text == "execute":
                request = await first.permission(sid, text)
                await first.send(
                    request_id=request["id"],
                    result={"outcome": {"outcome": "selected", "optionId": "approve"}},
                )
            else:
                await first.prompt(sid, text)
            assert (await first.reply(3))["result"]["stopReason"] == "end_turn"
            expected.append(
                {
                    "sessionId": sid,
                    "update": {
                        "sessionUpdate": "user_message_chunk",
                        "content": {"type": "text", "text": text},
                    },
                }
            )
            expected.extend(first.updates)
        receipt = first.project / "executions"
        assert receipt.read_text() == "saved\n"
        saved = tmp_path / "state" / f"{sid}.session"
        assert saved.stat().st_mode & 0o077 == 0
        assert b"private-" not in saved.read_bytes()
        assert b"session/request_permission" not in saved.read_bytes()

    async with open_peer(tmp_path, persistent=True, history=True) as second:
        assert (await second.load(sid, cwd=str(tmp_path)))["error"]["code"] == -32602
        assert not second.updates
        assert (await second.load(sid))["result"] == {}
        assert second.updates == expected
        assert (await second.load(sid))["error"]["code"] == -32600
        assert second.updates == expected
        await second.close(sid)
        assert (await second.resume(sid))["result"] == {}
        assert second.updates == expected
        request = await second.permission(sid, "execute")
        await second.send(
            request_id=request["id"],
            result={"outcome": {"outcome": "selected", "optionId": "reject"}},
        )
        assert (await second.reply(3))["result"]["stopReason"] == "end_turn"
        assert receipt.read_text() == "saved\n"
        second.updates.clear()
        assert (await second.load(other))["result"] == {}
        assert second.text(other).endswith("Seen isolated")
        assert all(u["sessionId"] == other for u in second.updates)


async def test_load_history_rejects_corruption_before_sending_a_prefix(tmp_path):
    async with open_peer(tmp_path, persistent=True, history=True) as first:
        sid = await first.new()
        await first.prompt(sid, "example")
        assert (await first.reply(3))["result"]["stopReason"] == "end_turn"
    path = tmp_path / "state" / f"{sid}.session"
    with path.open("ab") as output:
        output.write(b"truncated")
    async with open_peer(tmp_path, persistent=True, history=True) as second:
        assert (await second.load(sid))["error"]["code"] == -32002
        assert (await second.resume(sid))["error"]["code"] == -32002
        assert not second.updates


async def test_load_history_is_separate_from_native_resume(tmp_path):
    async with open_peer(tmp_path, persistent=True) as first:
        assert (await first.load(await first.new()))["error"]["code"] == -32601
        await first.send("session/load", {}, request_id=5)
        assert (await first.reply(5))["error"]["code"] == -32601
    child = await start_agent(first.project, tmp_path, history=True)
    out, err = await child.communicate()
    assert child.returncode and not out and b"--state-dir" in err
    assert b"project diagnostic" not in err


async def test_close_is_idempotent_and_scoped_to_the_requested_session(peer):
    sid, other = await peer.new(), await peer.new()
    await peer.close(sid)
    assert peer.capabilities.get("close") == {}
    await peer.close(sid)
    await peer.close("missing")
    await peer.prompt(sid, "late")
    assert (await peer.reply(3))["error"]["code"] == -32602
    await peer.prompt(other, "independent")
    assert (await peer.reply(3))["result"]["stopReason"] == "end_turn"
    assert peer.text(other).endswith("Seen independent")


async def test_close_transfers_only_a_settled_session_before_process_exit(tmp_path):
    async with open_peer(tmp_path, persistent=True) as first:
        sid = await first.new()
        await first.prompt(sid, "first")
        assert (await first.reply(3))["result"]["stopReason"] == "end_turn"
        async with open_peer(tmp_path, persistent=True) as second:
            assert (await second.resume(sid))["error"]["code"] == -32600
            await first.close(sid)
            assert first.capabilities.get("close") == {}
            assert (await second.resume(sid))["result"] == {}
            await first.close(sid)
            await second.prompt(sid, "second")
            assert (await second.reply(3))["result"]["stopReason"] == "end_turn"
            assert second.text(sid).endswith("Seen first / second")
            await second.close(sid)
            assert (await first.resume(sid))["result"] == {}
            first.updates.clear()
            await first.prompt(sid, "third")
            assert (await first.reply(3))["result"]["stopReason"] == "end_turn"
            assert first.text(sid).endswith("Seen first / second / third")


async def test_close_during_permission_stops_once_and_ignores_late_approval(tmp_path):
    async with open_peer(tmp_path, persistent=True) as first:
        sid = await first.new()
        request = await first.permission(sid)
        for number in (8, 9):
            await first.send("session/close", {"sessionId": sid}, request_id=number)
        replies = {}
        while len(replies) < 3:
            message = await first.read()
            if message.get("method") in ("session/update", "$/cancel_request"):
                continue
            assert "result" in message, message
            assert message["id"] not in replies
            replies[message["id"]] = message["result"]
        assert replies == {3: {"stopReason": "cancelled"}, 8: {}, 9: {}}
        await first.send(
            request_id=request["id"],
            result={"outcome": {"outcome": "selected", "optionId": "approve"}},
        )
        await first.prompt(sid, "late")
        assert (await first.reply(3))["error"]["code"] == -32602
        assert (await first.resume(sid))["error"]["code"] == -32002
        assert not (first.project / "receipts").exists()


async def test_resume_restores_only_the_requested_native_thread(tmp_path):
    async with open_peer(tmp_path, persistent=True) as first:
        sid, other = await first.new(), await first.new()
        await first.prompt(sid, "first")
        assert (await first.reply(3))["result"]["stopReason"] == "end_turn"
        async with open_peer(tmp_path, persistent=True) as concurrent:
            assert (await concurrent.resume(sid))["error"]["code"] == -32600
            local = await concurrent.new()
            await concurrent.prompt(local, "isolated")
            assert (await concurrent.reply(3))["result"]["stopReason"] == "end_turn"
            assert concurrent.text(local).endswith("Seen isolated")

    async with open_peer(tmp_path, persistent=True) as second:
        for invalid in ("../checkpoints.sqlite", "0" * 32):
            assert (await second.resume(invalid))["error"]["code"] == -32002
        for params in [
            {"cwd": str(tmp_path)},
            {"additionalDirectories": [str(tmp_path)]},
            {"mcpServers": [{"name": "test", "command": "unknown", "args": [], "env": []}]},
        ]:
            assert (await second.resume(sid, **params))["error"]["code"] == -32602
        assert (await second.resume(sid))["result"] == {}
        assert (await second.resume(other))["result"] == {}
        await second.prompt(sid, "second")
        assert (await second.reply(3))["result"]["stopReason"] == "end_turn"
        assert second.text(sid) == "开始 🌏\n\nSeen first / second"
        await second.prompt(other, "new")
        assert (await second.reply(3))["result"]["stopReason"] == "end_turn"
        assert second.text(other) == "开始 🌏\n\nSeen new"


async def test_resume_never_replays_an_approval_or_reuses_consent(tmp_path):
    async with open_peer(tmp_path, persistent=True) as first:
        sid = await first.new()
        request = await first.permission(sid)
        await first.send(
            request_id=request["id"],
            result={"outcome": {"outcome": "selected", "optionId": "approve"}},
        )
        assert (await first.reply(3))["result"]["stopReason"] == "end_turn"
        receipt = first.project / "receipts"
        assert receipt.read_text() == "approved\n"
    async with open_peer(tmp_path, persistent=True) as second:
        assert (await second.resume(sid))["result"] == {}
        request = await second.permission(sid)
        await second.send(
            request_id=request["id"],
            result={"outcome": {"outcome": "selected", "optionId": "reject"}},
        )
        assert (await second.reply(3))["result"]["stopReason"] == "end_turn"
        assert second.text(sid).endswith("reject")
        assert receipt.read_text() == "approved\n"


@pytest.mark.parametrize("after_write", [False, True])
@pytest.mark.parametrize("history", [False, True])
async def test_lost_process_cannot_resume_unsettled_work(tmp_path, after_write, history):
    async with open_peer(tmp_path, persistent=True, history=history, killed=True) as first:
        sid = await first.new()
        await first.prompt(sid, "clean")
        assert (await first.reply(3))["result"]["stopReason"] == "end_turn"
        request = await first.permission(sid, "committed" if after_write else "write")
        if after_write:
            await first.send(
                request_id=request["id"],
                result={"outcome": {"outcome": "selected", "optionId": "approve"}},
            )
            async with asyncio.timeout(8):
                while not (first.project / "applied").exists():
                    await asyncio.sleep(0.02)
        first.child.kill()
        await first.child.wait()
    async with open_peer(tmp_path, persistent=True, history=history) as second:
        assert (await second.resume(sid))["error"]["code"] == -32002
        if history:
            assert (await second.load(sid))["error"]["code"] == -32002
            assert not second.updates
        await second.prompt(sid, "write")
        assert "error" in await second.reply(3)
        assert not (second.project / "receipts").exists()
        if after_write:
            assert (second.project / "executions").read_text() == "saved\n"


async def test_cancel_and_failure_do_not_certify_a_checkpoint(tmp_path):
    async with open_peer(tmp_path, persistent=True) as first:
        cancelled, failed = await first.new(), await first.new()
        await first.permission(cancelled)
        await first.send("session/cancel", {"sessionId": cancelled})
        assert (await first.reply(3))["result"]["stopReason"] == "cancelled"
        await first.prompt(failed, "fail")
        assert "error" in await first.reply(3)
    async with open_peer(tmp_path, persistent=True) as second:
        for sid in (cancelled, failed):
            assert (await second.resume(sid))["error"]["code"] == -32002
        assert not (second.project / "receipts").exists()


async def test_a_lost_checkpoint_is_not_silently_replaced_with_an_empty_session(tmp_path):
    async with open_peer(tmp_path, persistent=True) as first:
        sid = await first.new()
        await first.prompt(sid, "first")
        assert (await first.reply(3))["result"]["stopReason"] == "end_turn"
    database = tmp_path / "state" / "checkpoints.sqlite"
    assert database.stat().st_size
    database.write_bytes(b"")
    async with open_peer(tmp_path, persistent=True) as second:
        assert (await second.resume(sid))["error"]["code"] == -32002
        assert not second.updates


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


async def test_persistent_mode_refuses_a_project_owned_saver_before_initialize(tmp_path):
    project = tmp_path / "custom"
    project.mkdir()
    (project / "agent.py").write_text(
        "from langgraph.graph import StateGraph, MessagesState, END, START\n"
        "from langgraph.checkpoint.memory import InMemorySaver\n"
        "graph = StateGraph(MessagesState)\n"
        "graph.add_node('step', lambda state: {})\n"
        "graph.add_edge(START, 'step')\n"
        "graph.add_edge('step', END)\n"
        "root_agent = graph.compile(checkpointer=InMemorySaver())\n",
        encoding="utf-8",
    )
    child = await start_agent(project, tmp_path, state=tmp_path / "sessions")
    stdout, stderr = await asyncio.wait_for(child.communicate(b""), 15)
    assert child.returncode != 0 and not stdout
    assert b"ACP --state-dir requires the SDK-managed local SQLite checkpointer" in stderr


async def test_hosted_mode_fails_before_loading_project_code(tmp_path):
    (tmp_path / "agent.py").write_text(
        "from pathlib import Path\nPath('imported').touch()\n", encoding="utf-8"
    )
    child = await start_agent(tmp_path, tmp_path, AGENT_KERNEL_AUTHORITY_MODE="hosted")
    stdout, stderr = await asyncio.wait_for(child.communicate(b""), 10)
    assert child.returncode != 0 and not stdout
    assert b"standalone local runtime" in stderr
    assert not (tmp_path / "imported").exists()
