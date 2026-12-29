"""Opt-in round trip through native ADK, HTTP A2A and a disposable Langfuse project."""

import asyncio
import base64
import json
import multiprocessing
import os
import socket
import sqlite3
import uuid
from contextlib import AsyncExitStack, asynccontextmanager
from types import SimpleNamespace

import httpx
import pytest

pytestmark = pytest.mark.skipif(
    not os.getenv("KSADK_TEST_LANGFUSE_URL"),
    reason="requires an explicitly configured disposable Langfuse project",
)


async def _native_runtime(tmp_path, name, tools=(), calls=1):
    from google.adk.agents import LlmAgent
    from google.adk.apps import App
    from google.adk.models.base_llm import BaseLlm
    from google.adk.models.llm_response import LlmResponse
    from google.adk.runners import Runner
    from google.adk.sessions import DatabaseSessionService
    from google.genai import types

    from ksadk.runners.adk_runner import ADKRunner
    from ksadk.runtime.framework_adapters import ADKRuntimeAdapter

    class ScriptedModel(BaseLlm):
        model: str = "fixture"

        async def generate_content_async(self, llm_request, stream=False):
            responses = [
                p.function_response
                for c in llm_request.contents
                for p in (c.parts or ())
                if p.function_response is not None
            ]
            if not tools:
                part = types.Part(text="child answer")
            elif responses:
                assert len(responses) == calls and all(
                    r.response == {"reply": "child answer"} for r in responses
                )
                part = types.Part(text="main received child answer")
            else:
                parts = [
                    types.Part(
                        function_call=types.FunctionCall(
                            name=f"ask_{i}",
                            id=f"lookup-{i}",
                            args={"message": f"Which answer {i}?"},
                        )
                    )
                    for i in range(calls)
                ]
                yield LlmResponse(content=types.Content(role="model", parts=parts))
                return
            yield LlmResponse(content=types.Content(role="model", parts=[part]))

    agent = LlmAgent(name=name, model=ScriptedModel(), tools=list(tools))
    app = App(name=name, root_agent=agent)
    sessions = DatabaseSessionService(db_url=f"sqlite+aiosqlite:///{tmp_path}/{name}.db")
    runner = ADKRunner(
        SimpleNamespace(entry_point="agent.py", agent_variable="root_agent", name=name), "."
    )
    runner._agent = agent
    runner._module = SimpleNamespace(app=app)
    runner._runner = Runner(app=app, session_service=sessions)
    runner._session_service = sessions
    runner._short_term_memory = SimpleNamespace(
        backend="database",
        session_service=sessions,
        create_session=sessions.create_session,
    )
    await runner.prepare_runtime_capabilities()
    return ADKRuntimeAdapter(runner)


def _evidence_facts(observations):
    # Langfuse parses structured JSON for OTLP attributes on ingestion.
    facts = []
    for observation in observations:
        metadata = observation.get("metadata") or {}
        if "ksadk_evidence" in metadata:
            value = metadata["ksadk_evidence"]
            event = json.loads(value) if isinstance(value, str) else value
            assert observation["type"] == "SPAN"
            assert observation["name"] == event["event_type"]
            facts.append(event)
    return facts


def _child_process(tmp_path, name, sock, stop, child_env):
    import uvicorn
    from fastapi import FastAPI

    from ksadk.a2a.routes import A2AConfig, add_a2a_protocol_routes
    from ksadk.a2a.task_adapter import A2ARuntimeTaskAdapter
    from ksadk.observability.evidence_transport import stop_evidence_delivery
    from ksadk.sessions import bind_session_service
    from ksadk.sessions.local_service import LocalSessionService
    from ksadk.tracing import setup_tracing

    os.environ.update(child_env)
    os.environ["KSADK_A2A_AGENT_ID"] = name
    os.environ["KSADK_EVIDENCE_DB"] = str(tmp_path / "journal.sqlite")
    setup_tracing(enable_inmemory=False, enable_adk_instrumentation=False)

    async def serve():
        app = FastAPI()
        runtime = await _native_runtime(tmp_path, name)
        endpoint = f"http://127.0.0.1:{sock.getsockname()[1]}"
        add_a2a_protocol_routes(
            app,
            A2AConfig(
                enabled=True,
                base_url=endpoint,
                agent_name=name,
                task_store_dsn=f"sqlite+aiosqlite:///{tmp_path}/tasks.db",
            ),
            task_adapter=A2ARuntimeTaskAdapter(runtime, runtime_type="adk"),
        )
        server = uvicorn.Server(uvicorn.Config(app, log_level="error", lifespan="off"))
        with bind_session_service(LocalSessionService(tmp_path / "sessions.db")):
            serving = asyncio.create_task(server.serve(sockets=[sock]))
            try:
                while not stop.is_set() and not serving.done():
                    await asyncio.sleep(0.1)
            finally:
                server.should_exit = True
                await serving
                stop_evidence_delivery()

    asyncio.run(serve())


@asynccontextmanager
async def _serve_child(tmp_path, name, child_env):
    tmp_path.mkdir()
    ctx = multiprocessing.get_context("spawn")
    stop = ctx.Event()
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        url = f"http://127.0.0.1:{sock.getsockname()[1]}"
        process = ctx.Process(target=_child_process, args=(tmp_path, name, sock, stop, child_env))
        process.start()
        try:
            async with httpx.AsyncClient(trust_env=False) as client, asyncio.timeout(30):
                while process.is_alive():
                    try:
                        card = await client.get(url + "/.well-known/agent-card.json", timeout=1)
                        if card.status_code == 200:
                            break
                    except httpx.TransportError:
                        pass
                    await asyncio.sleep(0.1)
                else:
                    raise RuntimeError(f"Child {name} exited during startup")
            yield url
        finally:
            stop.set()
            await asyncio.to_thread(process.join, 10)
            if process.is_alive():
                process.terminate()
                await asyncio.to_thread(process.join, 5)
            assert process.exitcode == 0


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "separate_projects",
    [
        False,
        pytest.param(
            True,
            marks=pytest.mark.skipif(
                not os.getenv("KSADK_TEST_LANGFUSE_CHILD_PROJECT_ID"),
                reason="requires a second disposable Langfuse project",
            ),
        ),
    ],
)
async def test_main_receipt_discovers_child_and_consumption(
    tmp_path, monkeypatch, separate_projects
):
    from opentelemetry import trace

    from ksadk.a2a import standalone_handoff_tool
    from ksadk.observability.evidence_transport import stop_evidence_delivery
    from ksadk.runtime.adapter import StartRequest
    from ksadk.sessions import bind_session_service
    from ksadk.sessions.local_service import LocalSessionService
    from ksadk.tracing import setup_tracing

    url = os.environ["KSADK_TEST_LANGFUSE_URL"].rstrip("/")
    auth = (
        os.environ["KSADK_TEST_LANGFUSE_PUBLIC_KEY"],
        os.environ["KSADK_TEST_LANGFUSE_SECRET_KEY"],
    )

    def otlp_auth(keys):
        return "Authorization=Basic%20" + base64.b64encode(":".join(keys).encode()).decode()

    project = os.environ["KSADK_TEST_LANGFUSE_PROJECT_ID"]
    child_project = project
    child_auth = auth
    child_env = {}
    if separate_projects:
        child_project = os.environ["KSADK_TEST_LANGFUSE_CHILD_PROJECT_ID"]
        child_auth = (
            os.environ["KSADK_TEST_LANGFUSE_CHILD_PUBLIC_KEY"],
            os.environ["KSADK_TEST_LANGFUSE_CHILD_SECRET_KEY"],
        )
        assert child_project != project and child_auth != auth
        monkeypatch.setenv(
            "KSADK_EVIDENCE_PEER_PROJECTS",
            json.dumps(
                {
                    "research": child_project,
                    "review": child_project,
                }
            ),
        )
        child_env = {
            "KSADK_EVIDENCE_PROJECT_ID": child_project,
            "OTEL_EXPORTER_OTLP_TRACES_HEADERS": otlp_auth(child_auth),
            "KSADK_EVIDENCE_PEER_PROJECTS": json.dumps({"main_1": project, "main_2": project}),
        }
    for key, value in {
        "KSADK_EVIDENCE_ENABLED": "true",
        "KSADK_EVIDENCE_EXCLUSIVE_A2A": "true",
        "KSADK_EVIDENCE_AUTHORITATIVE_CHILD_LEDGER": "true",
        "KSADK_EVIDENCE_SOURCE_ID": "local-test",
        "KSADK_EVIDENCE_PROJECT_ID": project,
        "KSADK_EVIDENCE_CONTEXT_KEY": uuid.uuid4().hex,
        "KSADK_EVIDENCE_CAPTURE_CONTENT": "true",
        "KSADK_EVIDENCE_DB": str(tmp_path / "journal.sqlite"),
        "OTEL_EXPORTER_OTLP_TRACES_ENDPOINT": url + "/api/public/otel/v1/traces",
        "OTEL_EXPORTER_OTLP_TRACES_HEADERS": otlp_auth(auth),
        "OTEL_EXPORTER_OTLP_TRACES_PROTOCOL": "http/protobuf",
    }.items():
        monkeypatch.setenv(key, value)
    setup_tracing(enable_inmemory=False, enable_adk_instrumentation=False)
    public = LocalSessionService(tmp_path / "sessions.sqlite")
    with bind_session_service(public):
        async with AsyncExitStack() as stack:
            stack.callback(stop_evidence_delivery)
            targets = [
                (
                    "research",
                    await stack.enter_async_context(
                        _serve_child(tmp_path / "research", "research", child_env)
                    ),
                ),
                (
                    "review",
                    await stack.enter_async_context(
                        _serve_child(tmp_path / "review", "review", child_env)
                    ),
                ),
            ]
            async with (
                httpx.AsyncClient(base_url=url, auth=auth, timeout=10, trust_env=False) as client,
                httpx.AsyncClient(
                    base_url=url, auth=child_auth, timeout=10, trust_env=False
                ) as child_client,
            ):
                for count in (0, 1, 2):
                    name = f"main_{count}"
                    session = name + "-session"
                    await public.create_session(name, "u", session_id=session)
                    tools = [
                        standalone_handoff_tool(endpoint, agent_id=child, name=f"ask_{i}")
                        for i, (child, endpoint) in enumerate(targets[:count])
                    ]
                    main = await _native_runtime(tmp_path, name, tools, calls=count)
                    handle = await main.start(
                        StartRequest(
                            input="Answer the question",
                            user_id="u",
                            agent_id=name,
                            session_id=session,
                            metadata={"invocation_id": uuid.uuid4().hex},
                        )
                    )
                    events = [event async for event in main.stream(handle)]
                    assert events[-1].event_type == "run.completed", events[-1]
                    receipt = handle.native_ref["execution_receipt"]
                    assert receipt["root_run_id"] == handle.run_id
                    assert trace.get_tracer_provider().force_flush(timeout_millis=10000)
                    await _assert_langfuse(client, receipt, count, child_client, child_project)
                for db_path in tmp_path.rglob("journal.sqlite"):
                    with sqlite3.connect(db_path) as db:
                        assert db.execute("SELECT DISTINCT delivery FROM ev_fact").fetchall() == [
                            ("accepted",)
                        ]


async def _assert_langfuse(client, receipt, count, child_client, child_project):
    trace_id = receipt["root_trace_ref"]["trace_id"]
    separate = child_project != receipt["root_trace_ref"]["project_id"]
    observed = {}
    for _ in range(90):
        response = await client.get("/api/public/traces/" + trace_id)
        if response.status_code == 200:
            observed = {o["id"]: o for o in response.json()["observations"]}
            facts = _evidence_facts(observed.values())
            closures = sum(e["event_type"] == "run.evidence.closed" for e in facts)
            links = sum(e["event_type"] == "a2a.child_run.linked" for e in facts)
            consumers = [
                e["data"]["consumer_span"]["span_id"]
                for e in facts
                if e["event_type"] == "a2a.result.consumed"
            ]
            if (
                closures == (1 if separate else 1 + count)
                and links == count
                and len(consumers) == count
                and all(span in observed for span in consumers)
            ):
                break
        else:
            assert response.status_code == 404, response.status_code
        await asyncio.sleep(1)
    facts = _evidence_facts(observed.values())
    assert facts, f"No collaboration observations visible in {trace_id}"
    for run in {e["stream_id"] for e in facts}:
        stream = sorted((e for e in facts if e["stream_id"] == run), key=lambda e: e["seq"])
        assert stream[-1]["event_type"] == "run.evidence.closed"
        assert [e["seq"] for e in stream] == list(range(1, stream[-1]["data"]["final_seq"] + 1))
    assert receipt["root_span_id"] in observed
    closed = next(
        e["data"]
        for e in facts
        if e["event_type"] == "run.evidence.closed" and e["producer"]["role"] == "main"
    )
    assert closed["coverage"]["delegation"] == "complete"
    assert closed["local_attempt_count"] == len(closed["delegation_manifest"]) == count
    children = set()
    for item in closed["delegation_manifest"]:
        by_type = {
            e["event_type"]: e for e in facts if e["delegation_ref"] == item["delegation_ref"]
        }
        attempt = by_type["a2a.delegation.started"]
        child = by_type["a2a.child_run.linked"]
        received = by_type["a2a.result.received"]
        consumed = by_type["a2a.result.consumed"]
        assert attempt["data"]["delegation_span"] == child["data"]["delegation_span"]
        assert observed[attempt["data"]["delegation_span"]["span_id"]]["name"] == "a2a.delegate"
        assert received["event_id"] == consumed["data"]["received_event"]["event_id"]
        assert consumed["data"]["output_id"] == received["data"]["output_id"]
        assert (
            observed[received["data"]["output_ref"]["span_ref"]["span_id"]]["output"]
            == "child answer"
        )
        call_id = item["delegation_ref"]["call_id"]
        index = ["lookup-0", "lookup-1"].index(call_id)
        content = attempt["data"]["input_ref"]
        assert observed[content["span_ref"]["span_id"]]["input"] == [
            {"text": f"Which answer {index}?"}
        ]
        consumer_id = consumed["data"]["consumer_span"]["span_id"]
        assert observed[consumer_id]["name"] in {"call_llm", "adk.model_input"}
        consumed_input = consumed["data"]["consumer_input_ref"]
        assert observed[consumed_input["span_ref"]["span_id"]]["input"] == {
            "id": call_id,
            "name": f"ask_{index}",
            "response": {"reply": "child answer"},
        }
        child_run = child["data"]["child_run"]
        assert child_run["agent"]["agent_id"] == ("research", "review")[index]
        assert item["child_enumeration"] == "complete" and item["child_run_ids"] == [
            child_run["run_id"]
        ]
        child_root = child_run["root_span"]
        assert child_root["project_id"] == child_project
        if separate:
            assert (
                await client.get("/api/public/traces/" + child_root["trace_id"])
            ).status_code == 404
            assert (await child_client.get("/api/public/traces/" + trace_id)).status_code == 404
        children.add(child_root["trace_id"])
        async with asyncio.timeout(60):
            while True:
                response = await child_client.get("/api/public/traces/" + child_root["trace_id"])
                if response.status_code == 200:
                    if child_root["span_id"] in {o["id"] for o in response.json()["observations"]}:
                        break
                else:
                    assert response.status_code == 404, response.status_code
                await asyncio.sleep(0.5)
    assert len(children - {trace_id}) == count
