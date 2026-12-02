"""Exercise per-call usage from real LangGraph runs and checkpoint replay."""

import asyncio
import json
from types import SimpleNamespace

import httpx
import pytest
from langchain_core.language_models.fake_chat_models import (
    FakeListChatModel,
    FakeMessagesListChatModel,
)
from langchain_core.messages import AIMessage, AIMessageChunk, message_chunk_to_message
from langchain_core.outputs import ChatGenerationChunk
from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver
from langgraph.graph import END, START, MessagesState, StateGraph
from langgraph.types import interrupt

from ksadk.events.canonical import InteractionRequested, UsageReported, parse_runtime_event
from ksadk.runners.langgraph_runner import LangGraphRunner
from ksadk.runtime import RuntimeExecutor, RuntimeLaunchContext, RuntimeRegistry
from ksadk.runtime.adapter import ResumePayload, ResumeTarget, RunHandle
from ksadk.runtime.framework_adapters import LangGraphRuntimeAdapter
from ksadk.server.composition import configure_runtime_app
from ksadk.server.factory import RuntimeAppConfig, create_runtime_app
from ksadk.sessions.in_memory import InMemorySessionService
from ksadk.studio.contracts import RunRecord, RunStatus
from ksadk.studio.run_service import StudioRunService, StudioRunSpec, _apply_usage_event
from ksadk.studio.workspace import Workspace


def _usage(total):
    return {
        "input_tokens": total - 3,
        "output_tokens": 3,
        "total_tokens": total,
        "input_token_details": {"cache_read": 1},
        "output_token_details": {"reasoning": 1},
    }


class _StreamingModel(FakeListChatModel):
    total: int

    def _stream(self, *args, **kwargs):
        yield ChatGenerationChunk(message=AIMessageChunk(content="an"))
        yield ChatGenerationChunk(
            message=AIMessageChunk(content="swer", usage_metadata=_usage(self.total))
        )

    async def _astream(self, *args, **kwargs):
        for chunk in self._stream(*args, **kwargs):
            yield chunk


def _streaming_model(total):
    return _StreamingModel(responses=["unused"], total=total)


def _snapshot_model(total=8):
    return FakeMessagesListChatModel(
        responses=[AIMessage(content="answer", usage_metadata=_usage(total))],
        disable_streaming=True,
    )


async def test_manual_message_usage_snapshots_declare_new_delta_contract(tmp_path):
    def work(_state):
        # No model callbacks/provenance exist for user-supplied message snapshots.
        return {"messages": [AIMessage(id=f"manual-{total}", content="answer",
                                       usage_metadata=_usage(total)) for total in (8, 12)]}

    builder = StateGraph(MessagesState)
    builder.add_node("work", work)
    builder.add_edge(START, "work")
    builder.add_edge("work", END)
    usage, events = await _studio_usage(builder, tmp_path)
    assert usage.total_tokens == 20
    assert [event.total_tokens for event in events] == [8, 12]
    assert all(event.source.metadata["usage_contract"] == "model_call_delta_v1" for event in events)
    assert all("usage_origin" not in event.source.metadata for event in events)


async def _studio_usage(graph, tmp_path):
    runner = LangGraphRunner(SimpleNamespace(), str(tmp_path))
    runner._agent = graph.compile()
    record = RunRecord(
        id="usage-run",
        build_id="test-build",
        agent_id="test-agent",
        session_id="test-session",
        trace_id="test-trace",
        input="question",
    )
    events = []
    try:
        async for event in runner.stream_canonical_events(
            {"input": record.input, "run_id": record.id, "session_id": record.session_id}
        ):
            events.append(event)
            if isinstance(event, UsageReported):
                _apply_usage_event(record, event)
    finally:
        await runner.close()

    assert events[-1].event_type == "run.completed"
    return record.usage, [event for event in events if isinstance(event, UsageReported)]


@pytest.mark.parametrize("parallel", [False, True], ids=["serial", "parallel"])
async def test_studio_applies_usage_deltas_from_two_model_calls(tmp_path, parallel):
    async def first(state):
        return {"messages": [await _streaming_model(8).ainvoke(state["messages"])]}

    async def second(state):
        return {"messages": [await _streaming_model(12).ainvoke(state["messages"])]}

    graph = StateGraph(MessagesState)
    graph.add_node("first", first)
    graph.add_node("second", second)
    graph.add_edge(START, "first")
    graph.add_edge(START if parallel else "first", "second")
    if parallel:
        graph.add_edge("first", END)
    graph.add_edge("second", END)

    usage, events = await _studio_usage(graph, tmp_path)
    assert (usage.input_tokens, usage.output_tokens, usage.total_tokens) == (14, 6, 20)
    assert [event.mode for event in events] == ["delta", "delta"]
    totals = [event.total_tokens for event in events]
    assert (sorted(totals) if parallel else totals) == [8, 12]


@pytest.mark.parametrize(
    "sources",
    [
        ("stream",),
        ("serialized",),
        ("stream", "stream"),
        ("snapshot",),
        ("stream", "snapshot"),
    ],
    ids=[
        "renamed-copy",
        "renamed-round-trip",
        "independent-equal-usage",
        "snapshot-only",
        "stream-and-snapshot",
    ],
)
async def test_studio_counts_each_model_call_once_when_graph_renames_messages(tmp_path, sources):
    async def node(state):
        messages = []
        for index, source in enumerate(sources):
            model = _snapshot_model() if source == "snapshot" else _streaming_model(8)
            response = await model.ainvoke(state["messages"])
            business_id = f"business-message-{index}"
            if source == "serialized":
                response = AIMessage.model_validate(
                    {**response.model_dump(mode="json"), "id": business_id}
                )
                assert response.usage_metadata == _usage(8)
            elif source == "stream":
                response = response.model_copy(update={"id": business_id})
            messages.append(response)
        return {"messages": messages}

    graph = StateGraph(MessagesState)
    graph.add_node("node", node)
    graph.add_edge(START, "node")
    graph.add_edge("node", END)

    usage, events = await _studio_usage(graph, tmp_path)
    calls = len(sources)
    assert [(event.total_tokens, event.mode) for event in events] == [(8, "delta")] * calls
    assert (usage.input_tokens, usage.output_tokens, usage.total_tokens) == (
        5 * calls,
        3 * calls,
        8 * calls,
    )


@pytest.mark.parametrize("copy_checkpoint_message", [False, True], ids=["resume", "rename-history"])
async def test_studio_keeps_usage_after_reopening_a_real_langgraph_checkpoint(
    tmp_path, copy_checkpoint_message
):
    async def before(state):
        return {"messages": [await _streaming_model(8).ainvoke(state["messages"])]}

    def pause(_state):
        interrupt("Continue?")
        return {}

    async def after(state):
        # Test both multiple calls after one resume and an exact historical copy.
        totals = (12,) if copy_checkpoint_message else (5, 7)
        messages = [
            await _streaming_model(total).ainvoke(state["messages"])
            for total in totals
        ]
        if copy_checkpoint_message:
            historical = next(
                message for message in state["messages"] if isinstance(message, AIMessage)
            )
            messages.append(historical.model_copy(update={"id": "renamed-checkpoint-message"}))
        return {"messages": messages}

    graph = StateGraph(MessagesState)
    graph.add_node("before", before).add_node("pause", pause).add_node("after", after)
    graph.add_edge(START, "before").add_edge("before", "pause")
    graph.add_edge("pause", "after").add_edge("after", END)
    checkpoint_path = str(tmp_path / "checkpoint.sqlite")
    workspace = Workspace(tmp_path)
    workspace.initialize()
    spec = StudioRunSpec(
        launch_context=RuntimeLaunchContext(runtime_type="langgraph", project_dir=tmp_path),
        build_id="test-build",
        agent_id="test-agent",
    )

    def make_service(saver, replay=None):
        runner = LangGraphRunner(SimpleNamespace(), str(tmp_path))
        runner._agent = graph.compile(checkpointer=saver)

        class Adapter(LangGraphRuntimeAdapter):
            async def stream(self, handle):
                if replay is not None:
                    yield replay
                async for event in super().stream(handle):
                    yield event

        registry = RuntimeRegistry()
        adapter = Adapter(runner)
        registry.register("langgraph", lambda _: adapter)
        return StudioRunService(workspace, RuntimeExecutor(registry)), adapter

    async with AsyncSqliteSaver.from_conn_string(checkpoint_path) as saver:
        first, _ = make_service(saver)
        task = asyncio.create_task(first.run(spec, "question", session_id="usage-session"))
        try:
            async with asyncio.timeout(5):
                while not first._waiting_modes:
                    if task.done():
                        pytest.fail(f"Studio did not wait: {(await task).error}")
                    await asyncio.sleep(0.01)
            run_id = next(iter(first._waiting_modes))
            saved = first.event_store.get(run_id)
            assert saved.status == RunStatus.WAITING_INPUT
            assert saved.usage.total_tokens == 8
            handle = RunHandle.model_validate_json(first._active_handles[run_id].model_dump_json())
            prior_events = [
                parse_runtime_event(row.data["runtimeEvent"])
                for row in first.event_store.events(run_id)
                if "runtimeEvent" in row.data
            ]
            (prior_usage,) = (event for event in prior_events if isinstance(event, UsageReported))
        finally:
            first._detaching_recoveries = True
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    async with AsyncSqliteSaver.from_conn_string(checkpoint_path) as saver:
        second, adapter = make_service(saver, replay=prior_usage)
        restored = second.event_store.get(run_id)
        assert restored.usage.total_tokens == 8
        interaction_id, wait = next(iter(handle.native_ref["native_waits"].items()))
        handle.native_ref.update(
            {key: wait[key] for key in ("checkpoint_id", "checkpoint_ns", "thread_id")}
        )
        handle = await second.executor.attach(spec.launch_context, handle)
        await adapter.restore_interaction_context(
            handle,
            [event for event in prior_events if isinstance(event, InteractionRequested)],
            prior_events,
        )
        handle = await second.executor.resume(
            handle,
            ResumeTarget(kind="checkpoint_id", id=wait["checkpoint_id"]),
            ResumePayload(
                kind="approval_decision", call_id=interaction_id, data={"decision": "yes"}
            ),
        )
        result = await second._execute_runtime_record(
            spec, restored.input, record=restored, restored_handle=handle
        )

    assert result.status == RunStatus.COMPLETED, result.error
    calls = 2 if copy_checkpoint_message else 3
    assert (result.usage.input_tokens, result.usage.output_tokens, result.usage.total_tokens) == (
        20 - 3 * calls,
        3 * calls,
        20,
    )
    assert result.usage.reasoning_output_tokens == calls
    assert second.event_store.get(run_id).usage == result.usage
    rows = [
        row.data
        for row in second.event_store.events(run_id) if row.type == "usage.reported"
    ]
    usage_rows = [row["runtimeEvent"] for row in rows]
    assert sum(event["event_id"] == prior_usage.event_id for event in usage_rows) == 1
    expected = [8, 12] if copy_checkpoint_message else [8, 5, 7]
    assert [event["mode"] for event in usage_rows] == ["delta"] * calls
    assert [event["total_tokens"] for event in usage_rows] == expected
    assert [row["totalTokens"] for row in rows] == expected
    assert [row["reasoningTokens"] for row in rows] == [1] * calls
    for key, field in (
        ("inputTokens", "input_tokens"),
        ("outputTokens", "output_tokens"),
        ("totalTokens", "total_tokens"),
        ("cachedTokens", "cached_input_tokens"),
        ("reasoningTokens", "reasoning_output_tokens"),
    ):
        assert sum(row[key] for row in rows) == getattr(result.usage, field)


@pytest.mark.parametrize("api", ["invoke", "ainvoke", "stream", "astream"])
@pytest.mark.parametrize("calls", [1, 2])
async def test_canonical_usage_survives_model_return_round_trip(tmp_path, api, calls):
    def business_message(response, index):
        return AIMessage.model_validate(
            {**response.model_dump(mode="json"), "id": f"business-{index}"}
        )

    def sync_node(state):
        messages = []
        for index in range(calls):
            model = _streaming_model(8)
            if api == "stream":
                chunks = iter(model.stream(state["messages"]))
                aggregate = next(chunks)
                for chunk in chunks:
                    aggregate += chunk
                response = message_chunk_to_message(aggregate)
            else:
                response = model.invoke(state["messages"])
            messages.append(business_message(response, index))
        return {"messages": messages}

    async def async_node(state):
        messages = []
        for index in range(calls):
            model = _streaming_model(8)
            if api == "astream":
                chunks = model.astream(state["messages"])
                aggregate = await anext(chunks)
                async for chunk in chunks:
                    aggregate += chunk
                response = message_chunk_to_message(aggregate)
            else:
                response = await model.ainvoke(state["messages"])
            messages.append(business_message(response, index))
        return {"messages": messages}

    graph = StateGraph(MessagesState)
    graph.add_node("node", async_node if api.startswith("a") else sync_node)
    graph.add_edge(START, "node").add_edge("node", END)
    usage, events = await _studio_usage(graph, tmp_path)
    assert usage.total_tokens == 8 * calls, [event.total_tokens for event in events]
    assert [(event.total_tokens, event.mode) for event in events] == [(8, "delta")] * calls


@pytest.mark.parametrize("cold", [False, True], ids=["warm", "cold"])
async def test_canonical_usage_same_public_run_through_two_resumes(tmp_path, cold):
    async def first(state):
        return {"messages": [await _snapshot_model(8).ainvoke(state["messages"])]}

    def pause(_state):
        interrupt("Continue?")
        return {}

    async def second(state):
        original = next(m for m in state["messages"] if isinstance(m, AIMessage))
        copy = AIMessage.model_validate({**original.model_dump(mode="json"), "id": "copy"})
        return {"messages": [copy, await _snapshot_model(12).ainvoke(state["messages"])]}

    async def last(state):
        return {"messages": [await _snapshot_model(5).ainvoke(state["messages"])]}

    graph = StateGraph(MessagesState)
    for name, node in [
        ("first", first), ("pause_one", pause), ("second", second),
        ("pause_two", pause), ("last", last),
    ]:
        graph.add_node(name, node)
    path = (START, "first", "pause_one", "second", "pause_two", "last", END)
    for a, b in zip(path, path[1:]):
        graph.add_edge(a, b)

    record = RunRecord(
        id="same-run", build_id="test-build", agent_id="test-agent",
        session_id="usage-session", trace_id="test-trace", input="question",
    )

    async def collect(runner, *, resume):
        return [
            event async for event in runner.stream_canonical_events({
                "input": True if resume else record.input,
                "session_id": record.session_id,
                "run_id": record.id,
                "resume": resume,
            })
        ]

    def make_runner(saver):
        runner = LangGraphRunner(SimpleNamespace(), str(tmp_path))
        runner._agent = graph.compile(checkpointer=saver)
        return runner

    segments = []
    db = str(tmp_path / "same-run.sqlite")
    if cold:
        for resume in (False, True, True):
            async with AsyncSqliteSaver.from_conn_string(db) as saver:
                runner = make_runner(saver)
                try:
                    segments.append(await collect(runner, resume=resume))
                finally:
                    await runner.close()
    else:
        async with AsyncSqliteSaver.from_conn_string(db) as saver:
            runner = make_runner(saver)
            try:
                for resume in (False, True, True):
                    segments.append(await collect(runner, resume=resume))
            finally:
                await runner.close()

    assert [events[-1].event_type for events in segments] == [
        "run.interrupted", "run.interrupted", "run.completed",
    ]
    usage_events = [
        event for events in segments for event in events if isinstance(event, UsageReported)
    ]
    assert len({event.scope_id for event in usage_events}) == 1
    for event in usage_events:
        assert event.run_id == record.id
        _apply_usage_event(record, event)
        if event.total_tokens == 12:
            assert record.usage.total_tokens == 20
    assert record.usage.total_tokens == 25, [
        (event.total_tokens, event.mode) for event in usage_events
    ]
    assert [(event.total_tokens, event.mode) for event in usage_events] == [
        (8, "delta"), (12, "delta"), (5, "delta"),
    ]


@pytest.mark.parametrize("stream", [False, True], ids=["json", "sse"])
@pytest.mark.parametrize("protocol", ["responses", "chat/completions"])
async def test_real_langgraph_usage_reaches_responses_and_span(tmp_path, monkeypatch, stream, protocol):
    async def node(state):
        messages = [
            await _snapshot_model(total).ainvoke(state["messages"]) for total in (8, 12)
        ]
        return {"messages": messages}

    graph = StateGraph(MessagesState)
    graph.add_node("node", node).add_edge(START, "node").add_edge("node", END)
    runner = LangGraphRunner(SimpleNamespace(), str(tmp_path))
    runner._agent = graph.compile()

    span_usage = []
    monkeypatch.setattr(
        "ksadk.runtime._runner_adapter.stream_mapping._set_conversation_usage_attributes",
        lambda _span, usage: span_usage.append(usage),
    )
    service = InMemorySessionService()
    registry = RuntimeRegistry()
    registry.register("langgraph", lambda _: LangGraphRuntimeAdapter(runner))
    app = create_runtime_app(
        RuntimeAppConfig(
            runtime_executor=RuntimeExecutor(registry),
            launch_context=RuntimeLaunchContext(
                runtime_type="langgraph",
                project_dir=tmp_path,
                detection=SimpleNamespace(name="usage-agent"),
            ),
            route_groups={"openai_compat"},
            session_service_provider=lambda: service,
        ),
        configure_runtime_app,
    )
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            response = await client.post(
                f"/v1/{protocol}",
                json={"input": "hello", "messages": [{"role": "user", "content": "hello"}],
                      "user": "usage-user", "stream": stream},
            )
    finally:
        await runner.close()

    assert response.status_code == 200, response.text
    if stream:
        assert response.headers["content-type"].startswith("text/event-stream")
        (completed,) = [
            json.loads(block.split("data: ", 1)[1])
            for block in response.text.split("\n\n")
            if ("data: " in block and (block.startswith("event: response.completed\n")
                or (protocol == "chat/completions" and '"type": "completed"' in block)))
        ]
    else:
        completed = response.json()
    if protocol == "responses":
        assert completed["usage"] == {
        "input_tokens": 14, "input_tokens_details": {"cached_tokens": 2},
        "output_tokens": 6, "output_tokens_details": {"reasoning_tokens": 2},
        "total_tokens": 20,
        }
    else:
        assert completed["usage"]["total_tokens"] == 20
    assert span_usage == [{
        "input_tokens": 14, "output_tokens": 6, "total_tokens": 20,
        "cached_tokens": 2, "reasoning_tokens": 2,
    }]
