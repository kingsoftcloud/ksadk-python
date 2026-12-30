import pytest

from ksadk.conversations.message_projection import project_session_messages


def test_a2ui_history_combines_operation_batches_without_duplicating_the_surface():
    from tests.a2ui.test_official_wire import components, create

    birth = [create(), components([{"id": "root", "component": "Text", "text": "Waiting"}])]
    update = [components([{"id": "root", "component": "Text", "text": "Completed"}])]
    events = [{
        "EventId": f"surface-{seq}", "EventType": "a2ui.surface.begin",
        "InvocationId": "original-run", "SeqId": seq,
        "Timestamp": "2026-10-20T00:00:00Z", "Content": {
            "surface_id": "card", "a2ui_operations": ops, "interactionId": "input-1",
        },
    } for seq, ops in enumerate([birth, update], start=1)]
    messages = project_session_messages(events, include_tool_events=True)
    activities = [activity for message in messages for activity in message.get("Activities", [])]
    assert len(activities) == 1
    assert activities[0]["Content"]["a2ui_operations"] == birth + update
    assert activities[0]["Content"]["interactionId"] == "input-1"


def _event(
    seq_id: int,
    event_type: str,
    text: str,
    *,
    stream_boundary: bool = False,
) -> dict:
    return {
        "EventId": f"evt-{seq_id}",
        "EventType": event_type,
        "InvocationId": "inv-1",
        "SeqId": seq_id,
        "Timestamp": "2026-07-29T00:00:00Z",
        "Content": {"role": "model", "parts": [{"text": text}]},
        **({"Metadata": {"stream_boundary": "before_text"}} if stream_boundary else {}),
    }


def test_history_projection_preserves_interleaved_reasoning_and_stream_text():
    messages = project_session_messages(
        [
            _event(1, "user_message", "演示开发流程"),
            _event(2, "reasoning", "先确定演示结构。", stream_boundary=True),
            _event(3, "assistant_stream_snapshot", "【阶段 1/2】已确定解决思路。"),
            _event(4, "reasoning", "现在展开最终答案。", stream_boundary=True),
            _event(
                5,
                "assistant_stream_snapshot",
                "【阶段 1/2】已确定解决思路。【阶段 2/2】下面是最终答案。",
            ),
            _event(
                6,
                "assistant_message",
                "【阶段 1/2】已确定解决思路。【阶段 2/2】下面是最终答案。",
            ),
        ],
        include_reasoning=True,
    )

    assert messages[-1]["Blocks"] == [
        {"Type": "thinking", "Content": "先确定演示结构。", "SeqId": 2},
        {"Type": "text", "Content": "【阶段 1/2】已确定解决思路。", "SeqId": 3},
        {"Type": "thinking", "Content": "现在展开最终答案。", "SeqId": 4},
        {"Type": "text", "Content": "【阶段 2/2】下面是最终答案。", "SeqId": 5},
    ]


def test_history_projection_keeps_legacy_late_reasoning_on_fallback_contract():
    messages = project_session_messages(
        [
            _event(1, "user_message", "演示开发流程"),
            _event(2, "assistant_stream_snapshot", "【阶段 1/2】已确定解决思路。"),
            _event(
                3,
                "assistant_stream_snapshot",
                "【阶段 1/2】已确定解决思路。【阶段 2/2】下面是最终答案。",
            ),
            _event(4, "reasoning", "合并的历史推理。"),
            _event(
                5,
                "assistant_message",
                "【阶段 1/2】已确定解决思路。【阶段 2/2】下面是最终答案。",
            ),
        ],
        include_reasoning=True,
    )

    assert "Blocks" not in messages[-1]


def test_standalone_terminal_answer_keeps_commentary_only_across_a_known_boundary():
    commentary = _event(1, "assistant_stream_snapshot", "开始查询。")
    thinking = _event(2, "reasoning", "整理结果。", stream_boundary=True)
    answer = _event(3, "assistant_message", "找到三条。")
    message, = project_session_messages([commentary, thinking, answer], include_reasoning=True)
    assert message["Content"]["text"] == "找到三条。"
    assert [(block["Type"], block["Content"]) for block in message["Blocks"]] == [
        ("text", "开始查询。"), ("thinking", "整理结果。"), ("text", "找到三条。"),
    ]
    # A contiguous replacement or multiple final messages cannot be attributed this way.
    second = _event(4, "assistant_message", "第二条。")
    for events in ([commentary, answer], [commentary, thinking, answer, second]):
        assert all(
            "Blocks" not in msg for msg in project_session_messages(events, include_reasoning=True)
        )


def test_canonical_approval_placeholder_has_its_own_message_identity():
    user = _event(1, 'user_message', 'Run the expert')
    approval = _event(2, 'interaction.requested', '')
    approval['Metadata'] = {'interrupt_info': {
        'approval_request_id': 'approval-test', 'tool_name': 'hosted_echo',
        'arguments': {'message': 'test'},
    }}
    answer = _event(3, 'assistant_message', 'Done')
    messages = project_session_messages([user, approval, answer], include_tool_events=True)
    assert [m['Role'] for m in messages] == ['user', 'assistant', 'assistant']
    assert len({m['MessageId'] for m in messages}) == 3
    assert messages[1]['MessageId'] == approval['EventId']
    assert messages[1]['SeqId'] == 2


def _canonical_tool_fact(seq, event_type, item_kind, parts):
    return {
        "EventId": f"canonical-{seq}", "SeqId": seq, "InvocationId": "run-1",
        "EventType": event_type,
        "Metadata": {"family": "runtime", "ksadk_session_event_envelope": True},
        "Content": {"runtime_event": {
            "schema_version": 2, "event_type": event_type, "item_kind": item_kind,
            "run_id": "run-1", "scope_id": "scope-1", "item_id": "item-tool",
            "source": {"framework": "langgraph"},
            "initial" if event_type == "item.started" else "snapshot": {"parts": parts},
        }},
    }


def _call_part(name="web_search", call_id="call-1", **arguments):
    return {"content_type": "tool_call", "part_id": call_id, "name": name,
            "call_id": call_id, "arguments": arguments}


def _result_fact(seq=4, call_id="call-1", is_error=False):
    return _canonical_tool_fact(seq, "item.completed", "tool_result", [{
        "content_type": "tool_result", "part_id": "result-" + call_id,
        "call_id": call_id, "result": "real result", "is_error": is_error,
    }])


@pytest.mark.parametrize("is_error", [False, True])
@pytest.mark.parametrize("existing_name", [None, "existing_name"])
def test_standalone_native_tool_result_keeps_name_without_model_call(is_error, existing_name):
    event = _result_fact(is_error=is_error)
    event["Content"]["runtime_event"]["source"]["metadata"] = {
        "tool_name": "native_lookup",
    }
    if existing_name is not None:
        event["Metadata"]["tool_name"] = existing_name
    messages = project_session_messages([event], include_tool_events=True)
    tools = [entry for message in messages for entry in message.get("ToolEvents", [])]
    assert len(tools) == 1
    assert tools[0]["Name"] == (existing_name or "native_lookup")
    assert tools[0]["ToolCallId"] == "call-1"
    assert tools[0]["Result"] == "real result"
    assert tools[0]["Status"] == ("failed" if is_error else "completed")


def _message_fact(seq, item, text, op=None, *, kind="message"):
    part = {"content_type": "text", "part_id": f"{item}-part", "text": text}
    event = _canonical_tool_fact(seq, "item.updated" if op else "item.completed", kind, [part])
    raw = event["Content"]["runtime_event"]
    raw["item_id"] = item
    if op:
        del raw["snapshot"]
        raw.update(op=op, update=part)
    return event


@pytest.mark.parametrize("include_reasoning", [False, True])
@pytest.mark.parametrize("deferred_completion", [False, True])
def test_canonical_message_replay_keeps_commentary_before_tool_and_answer_separate(
    include_reasoning, deferred_completion,
):

    events = [
        _message_fact(1, "intro", "开始", "append"),
        _message_fact(2, "intro", "开始检索", "replace"),
        _canonical_tool_fact(3, "item.completed", "tool_call", [_call_part()]),
        _message_fact(8 if deferred_completion else 4, "intro", "开始检索"),
        _result_fact(5),
        _message_fact(6, "answer", "完成", "append"),
        _message_fact(7, "answer", "完成", "replace"),
        _message_fact(9, "answer", "完成"),
    ]
    intro, answer = project_session_messages(
        events, include_reasoning=include_reasoning, include_tool_events=True,
    )
    assert intro["ToolEvents"][0]["ResultSeqId"] == 5
    assert "ToolEvents" not in answer
    if include_reasoning:
        assert [(part["Type"], part.get("Content")) for part in intro["Blocks"]] == [
            ("text", "开始检索"), ("tool", None),
        ]
        assert answer["Blocks"] == [{"Type": "text", "Content": "完成", "SeqId": 6}]


@pytest.mark.parametrize("final", ["开始检索", "重新检索", ""])
def test_refresh_before_item_completion_uses_authoritative_part_text(final):
    events = [
        _message_fact(1, "thought", "先", "append", kind="reasoning"),
        _message_fact(2, "thought", "先确认", "replace", kind="reasoning"),
        _message_fact(3, "intro", "开始", "append"),
        _message_fact(4, "intro", final, "replace"),
    ]
    for include_reasoning in [False, True]:
        row, = project_session_messages(events, include_reasoning=include_reasoning)
        assert row["Content"]["text"] == final
        if include_reasoning:
            assert "".join(part["text"] for part in row["Reasoning"]) == "先确认"
            assert [(block["Type"], block["Content"]) for block in row["Blocks"]] == [
                ("thinking", "先确认"), *([("text", final)] if final else []),
            ]


def _projected_tools(facts):
    messages = project_session_messages(
        [_event(1, "user_message", "research"), *facts,
         _event(100, "assistant_message", "done")], include_tool_events=True,
    )
    return [tool for message in messages for tool in message.get("ToolEvents", [])]


def test_canonical_tool_identity_available_only_at_completion():
    tools = _projected_tools([
        _canonical_tool_fact(2, "item.started", "tool_call", []),
        _canonical_tool_fact(3, "item.completed", "tool_call", [_call_part(query="docs")]),
        _result_fact(),
    ])
    assert len(tools) == 1
    assert tools[0]["Name"] == "web_search"
    assert tools[0]["Args"] == {"query": "docs"}
    assert tools[0]["ToolCallId"] == "call-1"
    assert tools[0]["Status"] == "completed"
    assert tools[0]["Result"] == "real result"


def test_canonical_completed_tool_updates_start_without_duplicate():
    tools = _projected_tools([
        _canonical_tool_fact(2, "item.started", "tool_call", [_call_part()]),
        _canonical_tool_fact(3, "item.completed", "tool_call", [_call_part(query="docs")]),
        _result_fact(),
    ])
    assert len(tools) == 1
    assert tools[0]["SeqId"] == 2
    assert tools[0]["Args"] == {"query": "docs"}
    assert tools[0]["Status"] == "completed"


def test_canonical_completed_tool_is_sufficient_in_a_history_window():
    tools = _projected_tools([
        _canonical_tool_fact(3, "item.completed", "tool_call", [_call_part(query="docs")]),
        _result_fact(is_error=True),
    ])
    assert len(tools) == 1
    assert tools[0]["Name"] == "web_search"
    assert tools[0]["Status"] == "failed"


def test_late_canonical_tools_share_run_but_keep_distinct_call_ids():
    facts = []
    for i, name in enumerate(["classify", "search", "reader", "extract"]):
        seq = i * 4 + 2
        facts += [
            _canonical_tool_fact(seq, "item.started", "tool_call", []),
            _canonical_tool_fact(seq+1, "item.completed", "tool_call", [
                _call_part(name, f"call-{i}", query=name),
            ]),
            _result_fact(seq+2, f"call-{i}"),
        ]
    tools = _projected_tools(facts)
    assert [tool["Name"] for tool in tools] == ["classify", "search", "reader", "extract"]
    assert len({tool["ToolCallId"] for tool in tools}) == 4
    assert all(tool["Status"] == "completed" for tool in tools)


def test_legacy_result_identity_never_completes_a_different_named_call():
    def fact(n, kind, **metadata):
        return {**_event(n, kind, "lookup"), "Metadata": {"tool_name": "lookup", **metadata}}

    tools = _projected_tools([
        fact(2, "tool_call", tool_call_id="first"),
        fact(3, "tool_result", tool_call_id="unrelated", tool_output=0),
        fact(4, "tool_call", run_id="legacy-run"),
        fact(5, "tool_result", run_id="legacy-run", tool_output=False,
             tool_receipt={"tool_call_id": "only-known-on-result"}),
    ])
    assert [(t["ToolCallId"], t.get("Result")) for t in tools] == [
        ("first", None), ("unrelated", 0), ("only-known-on-result", False),
    ]


def _approval_envelope(seq, event_type, identity="review", **fields):
    run = {"session_id": "session", "run_id": "inv-1", "event_type": event_type}
    family = {"family": "interaction", "family_version": 1}
    return {
        **_event(seq, event_type, ""),
        "SessionId": "session",
        "Content": {"session_event": {
            **family, **run,
            "payload": {**run, "kind": "approval", "interaction_id": identity, **fields},
        }},
        "Metadata": {**family, "ksadk_session_event_envelope": True},
    }


@pytest.mark.parametrize(("terminal", "fields", "expected"), [
    ("interaction.cancelled", {"reason": "user"}, "cancelled"),
    ("interaction.resolved", {"outcome": "approved"}, "approved"),
    ("interaction.resolved", {"outcome": "rejected"}, "denied"),
    ("interaction.resolved", {"outcome": "cancelled"}, "cancelled"),
])
def test_approval_history_pairs_only_the_matching_decision(terminal, fields, expected):
    events = [
        _event(1, "user_message", "test"),
        _approval_envelope(2, "interaction.requested", request={"kind": "approval"}),
        _approval_envelope(3, terminal, **fields),
        _approval_envelope(4, "interaction.requested", identity="pending"),
        _event(5, "assistant_message", "done"),
    ]
    rows = project_session_messages(events, include_tool_events=True)
    approvals = [tool for row in rows for tool in row.get("ToolEvents", [])]
    assert [(tool["ApprovalRequestId"], tool["Status"]) for tool in approvals] == [
        ("review", expected), ("pending", "paused"),
    ]
    assert [m["Content"]["text"] for m in rows if m["Content"]["text"]] == ["test", "done"]
    assert all("ToolEvents" not in m for m in project_session_messages(events))


def test_mismatched_cancellation_envelope_does_not_end_approval():
    cancel = _approval_envelope(2, "interaction.cancelled")
    cancel["Content"]["session_event"]["payload"]["run_id"] = "different"
    events = [_approval_envelope(1, "interaction.requested"), cancel]
    rows = project_session_messages(events, include_tool_events=True)
    assert rows[0]["ToolEvents"][0]["Status"] == "paused"
