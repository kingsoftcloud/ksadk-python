"""Real local RunAgent, Interaction/v1 and replay on the same LangGraph checkpoint."""

import asyncio
import json

import httpx
import pytest

from scripts.demo_session_recovery import make_app

API = "/agentengine/api/v1/"
SESSION = {"AgentId": "review", "SessionId": "approval-demo"}


def frames(response):
    return [
        json.loads(line[5:])
        for line in response.text.splitlines()
        if line.startswith("data:") and line[5:].strip() != "[DONE]"
    ]


async def wait_for(client, event_type, count, *, session=SESSION):
    async with asyncio.timeout(10):
        while True:
            response = await client.post(API + "ListSessionEvents", json={**session, "Limit": 100})
            response.raise_for_status()
            rows = sorted(response.json()["Data"]["Events"], key=lambda row: row["SeqId"])
            matches = [row for row in rows if row["EventType"] == event_type]
            if len(matches) >= count:
                return matches[-1]
            await asyncio.sleep(0.05)


@pytest.mark.parametrize("stream", [False, True])
async def test_two_native_approvals_and_idempotent_replay(tmp_path, monkeypatch, stream):
    for key in (
        "KSADK_AGENT_KERNEL",
        "AGENT_KERNEL_ENABLED",
        "AGENT_CONTROL_JWKS_URL",
        "KSADK_CHECKPOINT_BACKEND",
        "KSADK_CHECKPOINT_PATH",
        "KSADK_DEPLOYMENT_MODE",
        "KSADK_LANGGRAPH_CHECKPOINT_DSN",
        "KSADK_CHECKPOINT_DSN",
        "KSADK_SESSION_DSN",
        "AGENT_INSTANCE_ID",
    ):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("AGENT_KERNEL_AUTHORITY_MODE", "local")
    monkeypatch.setenv("KSADK_LANGGRAPH_AUTO_CHECKPOINT", "1")
    monkeypatch.setenv("KSADK_SESSION_BACKEND", "local")
    monkeypatch.setenv("AGENTENGINE_UI_DIR", str(tmp_path / ".agentengine" / "ui"))
    public = tmp_path / "public"
    public.mkdir()
    continue_after_write = asyncio.Event()
    app = make_app(tmp_path, public, continue_after_write=continue_after_write)
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url="http://local") as client,
    ):
        created = await client.post(API + "CreateSession", json=SESSION)
        created.raise_for_status()
        async with asyncio.timeout(10):
            result = await client.post(
                API + "RunAgent",
                json={
                    **SESSION,
                    "InvocationId": "one-turn",
                    "Stream": stream,
                    "Messages": [{"role": "user", "content": "review 12 rows"}],
                },
            )
        result.raise_for_status()
        if stream:
            events = frames(result)
            assert events[-1]["type"] == "response.incomplete"
            (item,) = [event["item"] for event in events if "item" in event]
        else:
            data = result.json()["Data"]
            assert data["status"] == "incomplete"
            (item,) = data["output"]
        assert item["type"] == "mcp_approval_request"
        assert item["name"] == "写入临时核对回执"
        assert not list(tmp_path.glob("*.txt"))
        first = {
            **SESSION,
            "RunId": item["run_id"],
            "InteractionId": item["id"],
            "ExpectedRevision": 1,
            "Action": "approve",
            "IdempotencyKey": "decision-1",
        }

        async def decide(decision):
            result = await client.post(API + "SubmitInteraction", json=decision)
            result.raise_for_status()
            return result.json()["Data"]["status"]

        # Both sessions exist. A request for the wrong owner must not consume
        # either the interaction or its idempotency key in the original one.
        other = {**SESSION, "SessionId": "other-session"}
        (await client.post(API + "CreateSession", json=other)).raise_for_status()
        wrong = await client.post(API + "SubmitInteraction", json={**first, **other})
        # 202 acknowledges the command inbox only. The worker must reject it
        # without attributing the attempt to the other session's run.
        assert wrong.status_code == 202
        rejected = await wait_for(client, "control.command_rejected", 1, session=other)
        assert rejected["Content"]["command_id"] == wrong.json()["Data"]["command_id"]
        assert not rejected.get("InvocationId")
        assert not list(tmp_path.glob("*.txt"))

        # Two clients retry the same decision before either has its receipt.
        results = await asyncio.gather(decide(first), decide(first))
        assert sorted(results) == ["accepted", "duplicate"]
        # Stop after the actual tool write but before the next interrupt can
        # confirm consumption. A freshly opened tab has only items-v1 here.
        try:
            async with asyncio.timeout(8):
                while not list(tmp_path.glob("*.txt")):
                    await asyncio.sleep(0.02)
            page = await client.post(
                API + "ListSessionMessages",
                json={**SESSION, "HistoryView": "items-v1", "Limit": 100},
            )
            page.raise_for_status()
            rows = [row["Event"] for row in page.json()["Data"]["Items"]]
            assert [
                row["EventType"] for row in rows if row["EventType"].startswith("interaction.")
            ] == ["interaction.requested"]
            submissions = [
                row["Content"]["session_event"]["payload"]["interaction_submission"]
                for row in rows
                if row["EventType"] == "control.command_accepted"
                and row["Content"]["session_event"]["payload"]["command_type"]
                == "submit_interaction"
            ]
            assert submissions == [
                {
                    "run_id": first["RunId"],
                    "interaction_id": item["id"],
                    "expected_revision": 1,
                }
            ]
            assert await decide(first) == "duplicate"
            assert len(list(tmp_path.glob("*.txt"))) == 1
        finally:
            continue_after_write.set()
        following = await wait_for(client, "interaction.requested", 2)
        second = following["Content"]["session_event"]["payload"]
        assert second["interaction_id"] != item["id"]
        assert following["InvocationId"] == first["RunId"]
        assert await decide(first) == "duplicate"
        conflict = await client.post(API + "SubmitInteraction", json={**first, "Action": "reject"})
        assert conflict.status_code == 409
        assert conflict.json()["Data"]["error"]["code"] == "idempotency_conflict"
        assert (
            await decide(
                {
                    **first,
                    "InteractionId": second["interaction_id"],
                    "Action": "reject",
                    "IdempotencyKey": "decision-2",
                }
            )
            == "accepted"
        )
        await wait_for(client, "run.completed", 1)
        async with asyncio.timeout(8):
            replay = await client.get(
                API + "SubscribeRunEvents",
                params={
                    **SESSION,
                    "InvocationId": first["RunId"],
                    "AfterSeqId": 0,
                },
            )
        replay.raise_for_status()
        history = frames(replay)
        assert {row["InvocationId"] for row in history} == {first["RunId"]}
        assert [
            row["EventType"]
            for row in history
            if row["EventType"]
            in {
                "run.failed",
                "run.completed",
                "run.canceled",
            }
        ] == ["run.completed"]
        assert sum(row["EventType"] == "user_message" for row in history) == 1
        assert not any(
            row["EventType"] == "control.command_rejected"
            and row["Content"].get("command_id") == wrong.json()["Data"]["command_id"]
            for row in history
        )
        assert sum(row["EventType"] == "interaction.resolved" for row in history) == 2
        assert (
            sum(
                row["EventType"] == "item.completed"
                and row["Content"]["runtime_event"]["item_kind"] == "tool_result"
                for row in history
            )
            == 1
        )
        assert "已保留核对回执，未生成摘要。" in replay.text
        (receipt,) = tmp_path.glob("*.txt")
        assert receipt.read_text(encoding="utf-8") == "12 rows checked\n"
