"""ADK snapshots from one native response contribute one model call."""

import pytest
from google.genai import types

from ksadk.events.canonical import UsageReported
from ksadk.runners.adk_runner import ADKRunner
from tests.runners.test_adk_multi_llm_runtime_events import native_text_event, runner_for


def event_with_usage(event_id, prompt, output, *, partial=False):
    event = native_text_event('answer', event_id, partial=partial)
    event.usage_metadata = types.GenerateContentResponseUsageMetadata(
        prompt_token_count=prompt,
        candidates_token_count=output,
        total_token_count=prompt + output,
    )
    return event


@pytest.mark.asyncio
@pytest.mark.parametrize('surface', ['invoke', 'canonical'])
async def test_adk_uses_latest_snapshot_per_model_response(surface):
    runner = runner_for([
        event_with_usage('model-a', 5, 1, partial=True),
        event_with_usage('model-a', 5, 3, partial=True),
        event_with_usage('model-a', 5, 3),
        event_with_usage('model-b', 5, 3),
    ])
    runner._extract_event_usage = ADKRunner._extract_event_usage
    request = {'input': 'hello', 'run_id': 'public-run', 'session_id': 'session-1'}
    if surface == 'invoke':
        result = await runner.invoke(request)
        assert result['usage']['total_tokens'] == 16
        assert result['metadata']['last_usage']['total_tokens'] == 8
    else:
        reports = [event async for event in runner.stream_canonical_events(request)
                   if isinstance(event, UsageReported)]
        assert sum(event.total_tokens for event in reports) == 16


@pytest.mark.asyncio
async def test_adk_canonical_distinguishes_unknown_from_zero_and_keeps_usage_details():
    unknown = native_text_event("unknown", "unknown", partial=False)
    zero = event_with_usage("zero", 0, 0)
    count = event_with_usage("count", 5, 2)
    count.usage_metadata.cached_content_token_count = 3
    count.usage_metadata.thoughts_token_count = 1
    runner = runner_for([unknown, zero, count])
    runner._extract_event_usage = ADKRunner._extract_event_usage
    reports = [
        event async for event in runner.stream_canonical_events(
            {"input": "hello", "run_id": "public-run", "session_id": "session-1"}
        )
        if isinstance(event, UsageReported)
    ]
    assert [(event.total_tokens, event.cached_tokens, event.reasoning_tokens) for event in reports] == [
        (0, 0, 0), (7, 3, 1),
    ]
