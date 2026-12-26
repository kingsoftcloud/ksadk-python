"""New LangGraph chat turns share the hook contract. Replies never start a turn."""

import asyncio
from types import SimpleNamespace

import httpx
import pytest
from ag_ui.core import RunAgentInput
from fastapi import FastAPI

from ksadk.conversations.normalize import normalize_responses_input
from ksadk.conversations.runtime_preparation import build_run_input
from ksadk.kernel import ingress
from ksadk.kernel.conversation_input import conversation_input, validate_chat_enqueue
from ksadk.kernel.errors import InvalidCommandError
from ksadk.kernel.worker_identity import prepare_worker_identity
from ksadk.runners.langgraph_runner import LangGraphRunner
from ksadk.runtime_context import (
    TRUSTED_IDENTITY_METADATA_KEY,
    reset_current_invocation_context,
    session_invocation_context,
    set_current_invocation_context,
)
from ksadk.server.routes import openai_compat, run
from ksadk.sessions import InMemorySessionService
from ksadk.sessions.invocation_identity import identity_native_user_id, identity_scope_ref
from tests.agui.test_attachment_input import BLOCKS, DOC, TEXT, direct_agent, hook, request
from tests.agui.test_kernel_native_input import stack, until
from tests.agui.test_runtime_preprocessing import _CapturingRunner

QUESTION = TEXT["text"]
PARTS = [BLOCKS[0], BLOCKS[2]]


def enqueue(kind, content, **extra):
    return SimpleNamespace(
        command_type="enqueue",
        source=SimpleNamespace(kind=kind),
        tenant_id="tenant",
        agent_instance_id="worker-alias",
        session_id="thread-1",
        payload={"content": content, **extra},
    )


@pytest.mark.parametrize(
    "content",
    [
        QUESTION,
        [BLOCKS[0]],
        PARTS,
        {"role": "user", "content": PARTS},
        [{"role": "user", "content": PARTS}],
    ],
)
async def test_direct_runagent_and_agui_have_same_hook_fields(tmp_path, monkeypatch, content):
    runner = _CapturingRunner()
    agent = direct_agent(runner)
    service = InMemorySessionService()
    monkeypatch.setattr(run.deps, "resolve_session_service", lambda: service)
    monkeypatch.setattr(
        "ksadk.conversations.runtime_preparation.resolve_session_service", lambda: service
    )
    monkeypatch.setattr(
        run, "get_runtime_execution", lambda: (agent._shared.executor, agent._shared.launch_context)
    )
    monkeypatch.setattr(run, "kernel_route_active", lambda: False)
    monkeypatch.setattr(
        "ksadk.server.factory.get_state", lambda: SimpleNamespace(local_interactions=None)
    )
    app = FastAPI()
    app.include_router(run.run_router)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app), base_url="http://local"
    ) as client:
        response = await client.post(
            "/agentengine/api/v1/RunAgent",
            json={
                "AgentId": "agent",
                "UserId": "user-1",
                "SessionId": "run-thread",
                "ResponsesInput": content,
                "ApiFormat": "responses",
            },
        )
        assert response.status_code == 200
    with_doc = content not in (QUESTION, [BLOCKS[0]])
    events = [e async for e in agent.run(request([TEXT, DOC] if with_doc else QUESTION))]
    assert events[-1].type == "RUN_FINISHED"
    graph = LangGraphRunner(SimpleNamespace(), str(tmp_path))
    graph._module = SimpleNamespace(ksadk_prepare_state=hook)
    runagent, agui = [graph._prepare_state_with_hook(v, v["session_id"], []) for v in runner.inputs]
    for key in (
        "text",
        "input_parts",
        "input_content",
        "input_messages",
        "current_attachments",
        "current_attachment_results",
        "has_current_files",
    ):
        assert runagent[key] == agui[key]
    assert agui["text"].startswith(QUESTION)
    assert agui["input_parts"][0] == {"text": QUESTION}
    assert agui["has_current_files"] is with_doc
    assert agui["input_content"] == (PARTS if with_doc else [BLOCKS[0]])


@pytest.mark.parametrize("kind", ["responses", "studio", "agui"])
@pytest.mark.parametrize("content", [QUESTION, PARTS, [{"role": "user", "content": PARTS}]])
async def test_hosted_unwrapped_or_wrapped_uses_authorized_session(kind, content):
    actor = {
        "identity_namespace": "test",
        "subject_type": "user",
        "tenant_id": "tenant",
        "subject_id": "owner",
    }
    service = InMemorySessionService()
    await service.create_session("public-agent", identity_native_user_id(actor), "thread-1")
    cmd = enqueue(kind, content, invocation_identity=actor)
    validate_chat_enqueue(cmd, "langgraph")
    _, verified, agent_id = await prepare_worker_identity(
        command=cmd,
        defaults={},
        session_service=service,
        runtime_type="langgraph",
    )
    assert agent_id == "public-agent" and verified == actor
    prepared = conversation_input(
        cmd, invocation_id="one", invocation_identity=verified, runtime_type="langgraph"
    )
    expected = QUESTION if content == QUESTION else PARTS
    assert prepared["messages"] == [{"role": "user", "content": expected}]


@pytest.mark.parametrize("kind", ["responses", "agui"])
async def test_bare_text_kernel_worker_calls_original_hook_once(kind, tmp_path, monkeypatch):
    calls = []

    def prepare(payload, context):
        calls.append(hook(payload, context))
        return {"messages": [("user", payload["input"].strip())]}

    async with stack(tmp_path, monkeypatch, [], []) as s:
        s.adapter._runner._module = SimpleNamespace(ksadk_prepare_state=prepare)
        trusted = ingress.trusted_context(source_kind=kind, source_ref="one", session_id="thread-1")
        mapper = ingress.map_responses_request if kind == "responses" else ingress.map_agui_request
        command = mapper(
            session_id="thread-1", idempotency_key="one", content=QUESTION, trusted=trusted
        )
        receipt = await ingress.submit_command(command, permit=trusted.permit)
        assert receipt.status == "accepted"

        async def waiting():
            return bool(await s.runtime.kernel_store.list_pending_interactions("local", "thread-1"))

        await until(waiting)
        [result] = calls
        assert result["text"] == QUESTION
        assert result["input_parts"] == [{"text": QUESTION}]
        assert result["input_content"] == [BLOCKS[0]]
        assert result["current_attachments"] == result["current_attachment_results"] == []
        assert not result["has_current_files"]
        service = s.runtime.config.session_service
        assert (
            len([e for e in await service.get_events("thread-1") if e.event_type == "user_message"])
            == 1
        )


async def test_pending_form_cannot_be_replaced_by_a_legacy_reply(tmp_path, monkeypatch):
    before, answers = [], []
    async with stack(tmp_path, monkeypatch, before, answers) as s:
        app = FastAPI()
        app.include_router(run.run_router)
        app.include_router(openai_compat.openai_compat_router)
        for module in (run, openai_compat):
            monkeypatch.setattr(
                module,
                "get_runtime_execution",
                lambda: (s.agent._shared.executor, s.agent._shared.launch_context),
            )
        initial = [event async for event in s.agent.run(request(QUESTION))]
        interaction = initial[-1].outcome.interrupts[0]
        store = s.runtime.kernel_store
        original = await store.list_messages("local-agent")
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app), base_url="http://local"
        ) as client:
            for reply in [
                {
                    "type": "mcp_approval_response",
                    "approval_request_id": interaction.id,
                    "approve": True,
                },
                {"type": "ksadk_resume", "interrupt_id": interaction.id, "value": 0},
                {"type": "function_call_output", "call_id": "tool", "output": "ok"},
                {"type": "agentengine.resume_checkpoint", "run_id": "one", "checkpoint_id": "one"},
            ]:
                for path, body in [
                    (
                        "/agentengine/api/v1/RunAgent",
                        {
                            "AgentId": "agent",
                            "UserId": "user-1",
                            "SessionId": "thread-1",
                            "ResponsesInput": [reply],
                        },
                    ),
                    (
                        "/v1/responses",
                        {"user": "user-1", "conversation": "thread-1", "input": [reply]},
                    ),
                ]:
                    async with asyncio.timeout(5):
                        response = await client.post(path, json=body)
                    assert response.status_code == 409, response.text[:120]
                    assert "pending interaction" in response.text
        assert len(await store.list_messages("local-agent")) == len(original)
        resume = request(QUESTION, "resume").model_dump(by_alias=True)
        resume["resume"] = [{"interruptId": interaction.id, "status": "resolved", "payload": 0}]
        events = [e async for e in s.agent.run(RunAgentInput.model_validate(resume))]
        assert events[-1].outcome.type == "success"
        assert before == [1] and answers == [0]


def test_unknown_sources_and_control_commands_do_not_opt_in():
    for kind, runtime_type in [
        ("responses", "codex"),
        ("responses", "adk"),
        ("studio", "langgraph"),
        ("a2a", "langgraph"),
        ("scheduler", "langgraph"),
        ("system", "langgraph"),
    ]:
        cmd = enqueue(kind, QUESTION)
        assert (
            conversation_input(
                cmd, invocation_identity=None, invocation_id="one", runtime_type=runtime_type
            )
            is None
        )
    for operation in ("submit_interaction", "resume", "interrupt"):
        cmd = enqueue("agui", QUESTION, runtime_options={"conversation": {}})
        cmd.command_type = operation
        assert (
            conversation_input(
                cmd, invocation_identity=None, invocation_id="one", runtime_type="langgraph"
            )
            is None
        )
    for invalid in (
        [],
        [{"type": "mcp_approval_response", "approve": False}],
        {"type": "ksadk_resume", "value": 0},
    ):
        with pytest.raises(InvalidCommandError):
            validate_chat_enqueue(enqueue("responses", invalid), "langgraph")
    assert normalize_responses_input(PARTS)[0]["input_content"] == PARTS


async def test_scoped_upload_produces_the_same_text_in_raw_and_prepared_turns(
    tmp_path, monkeypatch
):
    actor = {
        "identity_namespace": "test",
        "tenant_id": "tenant",
        "subject_type": "user",
        "subject_id": "owner",
    }
    scope = identity_scope_ref(actor)
    monkeypatch.setattr("ksadk.conversations.attachment_storage.uploads_dir", lambda: tmp_path)
    monkeypatch.setattr("ksadk.conversations.attachments.resolve_uploads_dir", lambda: tmp_path)
    owner = tmp_path / "identities" / scope
    owner.mkdir(parents=True)
    (owner / "item.txt").write_text("owned text")
    (tmp_path / "item.txt").write_text("unscoped text")
    blocks = [
        {"type": "input_file", "filename": "report.txt", "file_url": "ksadk-upload://item.txt"}
    ]
    raw = [{"role": "user", "content": blocks}]
    for messages in (raw, normalize_responses_input(raw, owner_scope_ref=scope)):
        service = InMemorySessionService()
        result = await build_run_input(
            agent_id="agent",
            user_id="user",
            session_id="session",
            messages=messages,
            request_metadata={TRUSTED_IDENTITY_METADATA_KEY: actor},
            session_service_provider=lambda: service,
            runtime_type="langgraph",
        )
        assert result.current_attachment_results[0]["text"] == "owned text"
        assert "unscoped text" not in result.user_input


async def test_default_graph_replaces_only_the_current_image_echo(tmp_path, monkeypatch):
    actor = {
        "identity_namespace": "test",
        "tenant_id": "tenant",
        "subject_type": "user",
        "subject_id": "owner",
    }
    scope = identity_scope_ref(actor)
    monkeypatch.setattr("ksadk.conversations.attachment_storage.uploads_dir", lambda: tmp_path)
    monkeypatch.setattr("ksadk.conversations.attachments.resolve_uploads_dir", lambda: tmp_path)
    monkeypatch.setattr("ksadk.conversations.attachments.perform_ocr", lambda *_: {})
    owner = tmp_path / "identities" / scope
    owner.mkdir(parents=True)
    (owner / "item.png").write_bytes(b"image")
    (tmp_path / "item.png").write_bytes(b"other")
    graph = LangGraphRunner(SimpleNamespace(), str(tmp_path))
    service = InMemorySessionService()
    content = [BLOCKS[0], {"type": "input_image", "image_url": "ksadk-upload://item.png"}]
    prepared = await build_run_input(
        agent_id="agent",
        user_id="user",
        session_id="session",
        messages=[{"role": "user", "content": content}],
        request_metadata={TRUSTED_IDENTITY_METADATA_KEY: actor},
        session_service_provider=lambda: service,
        runtime_type="langgraph",
    )
    token = set_current_invocation_context(session_invocation_context({}, identity=actor))
    try:
        state = graph._to_state(
            {
                "input": prepared.user_input,
                "attachments": prepared.attachments,
                "has_current_files": prepared.has_current_files,
            },
            [
                {"role": "user", "content": "earlier"},
                {"role": "model", "content": "ok"},
                *prepared.history,
            ],
        )
    finally:
        reset_current_invocation_context(token)
    first, answer, current = state["messages"]
    assert first.content == "earlier" and answer.content == "ok"
    assert current.content[0]["text"].startswith(QUESTION)
    assert current.content[1]["image_url"]["url"].endswith("base64,aW1hZ2U=")
