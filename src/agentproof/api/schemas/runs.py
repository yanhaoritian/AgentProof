import uuid
from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field


class RunLimits(BaseModel):
    max_cases: int = Field(default=50, ge=1, le=50)
    max_concurrency: int = Field(default=5, ge=1, le=5)
    case_timeout_ms: int = Field(default=20_000, ge=100, le=300_000)
    budget_units: int = Field(default=200_000, ge=1)
    # Existing API requests and frozen Runs remain cost-based unless callers
    # explicitly opt into Canonical input/output token metering.
    budget_metric: Literal["cost_units", "total_tokens"] = "cost_units"


class GatePolicyInput(BaseModel):
    critical_case_pass_rate: float = Field(default=1.0, ge=0.0, le=1.0)
    overall_pass_rate: float = Field(default=0.9, ge=0.0, le=1.0)
    max_critical_regressions: int = Field(default=0, ge=0)
    max_infra_error_rate: float = Field(default=0.02, ge=0.0, le=1.0)


class RunCreate(BaseModel):
    golden_set_version_id: uuid.UUID
    target_version_id: uuid.UUID
    baseline_run_id: uuid.UUID | None = None
    mode: Literal["DEMO", "LIVE_HTTP", "JSONL_REPLAY"] = "DEMO"
    enable_judge: bool = True
    limits: RunLimits = Field(default_factory=RunLimits)
    gate_policy: GatePolicyInput = Field(default_factory=GatePolicyInput)


class RunCreateResponse(BaseModel):
    id: uuid.UUID
    state: str
    project_id: uuid.UUID
    golden_set_version_id: uuid.UUID
    target_version_id: uuid.UUID
    baseline_run_id: uuid.UUID | None = None
    retry_of_run_id: uuid.UUID | None = None
    job_ids: list[uuid.UUID]
    case_execution_ids: list[uuid.UUID]
    created_at: datetime


class RunResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    state: str
    project_id: uuid.UUID
    golden_set_version_id: uuid.UUID
    target_version_id: uuid.UUID
    baseline_run_id: uuid.UUID | None
    retry_of_run_id: uuid.UUID | None = None
    mode: str
    limits: dict[str, object]
    gate_policy: dict[str, object]
    frozen_snapshot: dict[str, object]
    summary: dict[str, object]
    created_at: datetime
    updated_at: datetime


class CaseExecutionResponse(BaseModel):
    id: uuid.UUID
    run_id: uuid.UUID
    test_case_id: uuid.UUID
    stable_key: str
    processing_state: str
    outcome: str | None
    canonical_result: dict[str, object]
    final_text: str | None
    structured_output: object | None
    tool_calls: list[object]
    retrieved_documents: list[object]
    raw_response_artifact_id: uuid.UUID | None
    trace_id: uuid.UUID | None
    external_trace_id: str | None
    latency_ms: int | None
    usage: dict[str, object]
    http_status: int | None
    delivery_status: str
    error_code: str | None
    error_detail: str | None
    created_at: datetime
    updated_at: datetime


class RunCasesResponse(BaseModel):
    run_id: uuid.UUID
    cases: list[CaseExecutionResponse]


class TraceEventResponse(BaseModel):
    event_id: uuid.UUID
    trace_id: uuid.UUID
    span_id: str
    parent_span_id: str | None
    seq: int
    timestamp: datetime
    event_type: str
    operation: str
    name: str
    status: str
    payload: dict[str, object]
    payload_sha256: str
    payload_artifact_id: uuid.UUID | None
    state_before_hash: str | None
    state_after_hash: str | None
    approval_id: str | None
    evidence_refs: list[object]
    redaction_applied: bool
    external_correlation_id: str | None


class CaseTraceResponse(BaseModel):
    case_execution_id: uuid.UUID
    trace_id: uuid.UUID | None
    events: list[TraceEventResponse]


class RunActionResponse(BaseModel):
    id: uuid.UUID
    state: str
