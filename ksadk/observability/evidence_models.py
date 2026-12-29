"""Typed producer-side data for the multi-agent v2 collaboration event contract."""

from __future__ import annotations

from typing import Annotated, Literal

from pydantic import AfterValidator, BaseModel, ConfigDict, Field

Identifier = Annotated[str, Field(min_length=1)]
CoverageStatus = Literal["complete", "partial", "unsupported"]


def _nonzero(value: str) -> str:
    if int(value, 16) == 0:
        raise ValueError("zero is not a valid OpenTelemetry ID")
    return value


TraceId = Annotated[str, Field(pattern=r"^[0-9a-f]{32}$"), AfterValidator(_nonzero)]
SpanId = Annotated[str, Field(pattern=r"^[0-9a-f]{16}$"), AfterValidator(_nonzero)]


class WireModel(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", hide_input_in_errors=True)


class TraceRef(WireModel):
    source_id: Identifier
    project_id: Identifier
    trace_id: TraceId


class SpanRef(TraceRef):
    span_id: SpanId


class ExecutionReceipt(WireModel):
    schema_version: Literal["ksadk.execution.receipt/v2"]
    root_run_id: Identifier
    root_trace_ref: TraceRef
    root_span_id: SpanId


class DelegationRef(WireModel):
    caller_run_id: Identifier
    call_id: Identifier
    attempt_id: Identifier


class DelegationContext(WireModel):
    schema_version: Literal["ksadk.delegation.context/v2"]
    root_run_id: Identifier
    root_trace_ref: TraceRef
    root_span_id: SpanId
    delegation_ref: DelegationRef
    delegation_span: SpanRef


class EventRef(WireModel):
    stream_id: Identifier
    event_id: Identifier


class Missing(WireModel):
    code: Identifier
    path: Identifier
    detail: Identifier


class AgentIdentity(WireModel):
    agent_id: Identifier
    version_id: Identifier | None


class Producer(WireModel):
    run_id: Identifier
    agent: AgentIdentity
    session_id: Identifier | None
    role: Literal["main", "child"]


class Coverage(WireModel):
    delegation: CoverageStatus
    child_link: CoverageStatus
    result_received: CoverageStatus
    result_consumed: CoverageStatus
    business_spans: CoverageStatus


class ContentRef(WireModel):
    span_ref: SpanRef
    field: Literal["input", "output"]
    state: Literal["complete", "redacted", "truncated", "unavailable"]


class ChildRun(WireModel):
    run_id: Identifier
    agent: AgentIdentity
    session_id: Identifier | None
    root_span: SpanRef


class DelegationManifestItem(WireModel):
    delegation_ref: DelegationRef
    child_enumeration: CoverageStatus
    child_run_ids: list[Identifier]


class SpanInventory(WireModel):
    status: CoverageStatus
    spans: list[SpanRef]


class RunStarted(WireModel):
    root_span: SpanRef
    parent_delegation: DelegationRef | None
    coverage: Coverage


class DelegationStarted(WireModel):
    scope_id: Identifier | None
    target: AgentIdentity
    delegation_span: SpanRef
    input_ref: ContentRef | None


class ChildLinked(WireModel):
    delegation_span: SpanRef
    child_run: ChildRun


class StatusObserved(WireModel):
    protocol: Identifier
    status: Identifier
    remote_task_id: Identifier | None


class ResultReceived(WireModel):
    output_id: Identifier
    child_run_id: Identifier | None
    output_ref: ContentRef | None


class ResultConsumed(WireModel):
    output_id: Identifier
    received_event: EventRef
    consumer_span: SpanRef
    consumer_input_ref: ContentRef | None


class DelegationFinished(WireModel):
    status: Literal["completed", "failed", "rejected", "timed_out", "cancelled"]
    reason: Identifier | None


class RunFinished(WireModel):
    status: Literal["completed", "failed", "cancelled"]
    output_ref: ContentRef | None


class RunClosed(WireModel):
    final_seq: Annotated[int, Field(ge=1)]
    local_attempt_count: Annotated[int, Field(ge=0)]
    delegation_manifest: list[DelegationManifestItem]
    coverage: Coverage
    span_inventory: SpanInventory


EVENT_DATA: dict[str, type[WireModel]] = {
    "run.started": RunStarted,
    "a2a.delegation.started": DelegationStarted,
    "a2a.child_run.linked": ChildLinked,
    "a2a.status.observed": StatusObserved,
    "a2a.result.received": ResultReceived,
    "a2a.result.consumed": ResultConsumed,
    "a2a.delegation.finished": DelegationFinished,
    "run.finished": RunFinished,
    "run.evidence.closed": RunClosed,
}
