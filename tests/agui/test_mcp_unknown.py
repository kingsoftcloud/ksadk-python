"""An unconfirmed dispatch ends the run without inventing a tool result."""

from uuid import uuid4

import pytest

from ksadk.agui import hosted
from ksadk.agui._agent_types import _ThreadRun
from ksadk.common.diagnostics import langgraph_failure_details, mcp_unknown_message
from ksadk.events.canonical import ErrorInfo, RunFailed, SourceRef
from ksadk.kernel.contracts import SessionEventEnvelope
from ksadk.mcp_runtime.oauth.client import MCPToolOutcomeUnknown
from ksadk.runtime.adapter import RunHandle
from tests.agui.test_runtime_adapter import (
    _Adapter,
    _agent_for,
    _common,
    _input,
    _run_started,
    _tool_call_begin,
    _tool_call_end,
)

_CODE = "MCP_TOOL_OUTCOME_UNKNOWN"
_FACT = {"code": _CODE, "outcome_unknown": True}


def _failure(scope_id="scope-1", **changes):
    metadata = {"error_type": "MCPToolOutcomeUnknown", "mcp": _FACT}
    metadata.update(changes.pop("metadata", {}))
    error = ErrorInfo(
        code=changes.pop("error_code", _CODE),
        message=changes.pop("message", f"{_CODE} | fixture diagnostic"),
        source=changes.pop("source", "langgraph"),
        scope_id=changes.pop("error_scope", scope_id),
    )
    source = SourceRef(framework=changes.pop("framework", "langgraph"), metadata=metadata)
    return RunFailed(
        status="failed", error=error, **_common(4, source=source, scope_id=scope_id, **changes)
    )


@pytest.mark.parametrize("blocks", [False, True])
@pytest.mark.parametrize("request_id", [None, "mcp-fixture"])
async def test_unknown_ends_both_presentations_without_synthesizing_a_tool_reply(
    monkeypatch, blocks, request_id
):
    fact = dict(_FACT)
    if request_id:
        fact["request_id"] = request_id
    exc = MCPToolOutcomeUnknown(
        request_id=request_id, rpc_code=42002, rpc_message="fixture diagnostic"
    )
    code, message, metadata = langgraph_failure_details(exc, "langgraph_failed")
    failure = _failure(metadata=metadata, message=message, error_code=code)
    frames = [
        _run_started(),
        _tool_call_begin("lookup-id", "lookup", {}, 2),
        _tool_call_end("lookup-id", "lookup", None, 3)[0],
        failure,
    ]

    async def events():
        for frame in frames:
            yield (
                frame.seq,
                SessionEventEnvelope(
                    event_id=uuid4(),
                    session_id="thread-1",
                    seq=frame.seq,
                    timestamp="2026-12-11T00:00:00Z",
                    family="runtime",
                    family_version=2,
                    event_type=frame.event_type,
                    run_id=frame.run_id,
                    payload=frame.model_dump(mode="json"),
                ),
            )
        pytest.fail("AG-UI kept reading after the terminal event")

    async def observe(*args):
        handle = RunHandle(run_id=failure.run_id, session_id="thread-1", runtime_type="ksadk")
        return hosted.KernelStream(
            failure.run_id, _ThreadRun(handle), events(), lambda key: None, readonly=True
        )

    monkeypatch.setattr(hosted, "observe", observe)
    props = {"ksadk.presentation": {"profile": "agent-block-v1"}} if blocks else {}
    request = _input(run_id="wire-attempt").model_copy(update={"forwarded_props": props})
    output = [e async for e in _agent_for(_Adapter())._kernel_run(request, admission={})]
    assert [e.type.value for e in output if e.type != "CUSTOM"] == [
        "RUN_STARTED",
        "TOOL_CALL_START",
        "TOOL_CALL_ARGS",
        "TOOL_CALL_END",
        "RUN_ERROR",
    ]
    assert output[-1].code == _CODE
    assert all("fixture diagnostic" not in e.model_dump_json() for e in output)

    assert output[-1].message == mcp_unknown_message(request_id)
    if blocks:
        assert output[-2].name == "ksadk.session_event"
        assert output[-2].value["payload"]["source"]["metadata"]["mcp"] == fact
    else:
        assert not any(e.type == "CUSTOM" for e in output)


async def test_standalone_terminal_rebuilds_the_safe_message_from_the_fact():
    adapter = _Adapter()
    adapter.streams["thread-1"] = [_failure(scope_id="ksadk:run-1")]
    output = [e async for e in _agent_for(adapter).run(_input())]
    assert output[-1].type == "RUN_ERROR"
    assert output[-1].code == _CODE
    assert output[-1].message == mcp_unknown_message()


@pytest.mark.parametrize(
    "changes",
    [
        {"framework": "ksadk"},
        {"source": "model"},
        {"parent_scope_id": "parent"},
        {"scope_id": "foreign-scope"},
        {"error_scope": "foreign-scope"},
        {"run_id": "other-run"},
        {"error_code": "langgraph_failed"},
        {"metadata": {"error_type": "RuntimeError"}},
        {"metadata": {"mcp": None}},
        {"metadata": {"mcp": _CODE}},
        {"metadata": {"mcp": {**_FACT, "code": "OTHER"}}},
        {"metadata": {"mcp": {**_FACT, "outcome_unknown": 1}}},
        {"metadata": {"mcp": {**_FACT, "request_id": None}}},
        {"metadata": {"mcp": {**_FACT, "request_id": "bad\nvalue"}}},
        {"metadata": {"mcp": {**_FACT, "extra": True}}},
    ],
)
async def test_similar_text_or_untrusted_metadata_keeps_original_runtime_error(changes):
    failure = _failure(**{"scope_id": "ksadk:run-1", **changes})
    adapter = _Adapter()
    adapter.streams["thread-1"] = [failure]
    output = [e async for e in _agent_for(adapter).run(_input())]
    assert output[-1].type == "RUN_ERROR"
    assert output[-1].code == "RUNTIME_ERROR"
    assert output[-1].message == failure.error.message
