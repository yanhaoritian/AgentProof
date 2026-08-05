"""Provider-neutral contracts for invoking P0 text Agent targets.

Adapters normalize every target into these immutable Pydantic models.  They do
not persist artifacts or mutate run state; the runner owns those operations.
"""

from __future__ import annotations

import hashlib
import json
from datetime import datetime
from enum import StrEnum
from typing import Annotated, Literal, Protocol, runtime_checkable
from uuid import UUID

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    JsonValue,
    field_validator,
    model_validator,
)

from agentproof.domain.enums import DeliveryStatus


MAX_P0_MESSAGES = 3
MAX_RAW_RESPONSE_BYTES = 2_097_152
SpanId = Annotated[str, Field(pattern=r"^[0-9a-f]{16}$")]
Sha256 = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]


class CanonicalContractError(ValueError):
    """The target output cannot be represented by the canonical contract."""


class EvidenceLevel(StrEnum):
    """Evidence strength from final text (E0) through independent state (E3)."""

    E0 = "E0"
    E1 = "E1"
    E2 = "E2"
    E3 = "E3"


class TraceEventType(StrEnum):
    CASE_INPUT = "case.input"
    TARGET_REQUEST = "target.request"
    TARGET_RESPONSE = "target.response"
    RETRIEVAL_RESULT = "retrieval.result"
    TOOL_REQUEST = "tool.request"
    TOOL_RESPONSE = "tool.response"
    APPROVAL_REQUEST = "approval.request"
    APPROVAL_RESULT = "approval.result"
    STATE_WRITE = "state.write"
    MODEL_OUTPUT = "model.output"
    FINAL_ANSWER = "final.answer"
    CHECKER_RESULT = "checker.result"
    JUDGE_RESULT = "judge.result"
    DIAGNOSIS_RESULT = "diagnosis.result"
    ERROR = "error"


class _StrictContractModel(BaseModel):
    model_config = ConfigDict(
        extra="forbid",
        frozen=True,
        str_strip_whitespace=True,
        ser_json_bytes="base64",
        val_json_bytes="base64",
    )


def canonical_json_bytes(value: JsonValue) -> bytes:
    """Serialize JSON data for stable evidence hashing."""

    return json.dumps(
        value,
        ensure_ascii=False,
        separators=(",", ":"),
        sort_keys=True,
    ).encode("utf-8")


def payload_sha256(payload: dict[str, JsonValue]) -> str:
    return hashlib.sha256(canonical_json_bytes(payload)).hexdigest()


class CanonicalMessage(_StrictContractModel):
    role: Literal["system", "user", "assistant"]
    content: str = Field(min_length=1, max_length=10_000)


class CanonicalCase(_StrictContractModel):
    """Minimal, adapter-neutral request frozen for one case invocation."""

    stable_key: str = Field(pattern=r"^[a-z0-9][a-z0-9_-]{2,159}$")
    session_id: str = Field(min_length=1, max_length=200)
    messages: list[CanonicalMessage] = Field(min_length=1, max_length=MAX_P0_MESSAGES)
    fixture_refs: list[str] = Field(default_factory=list, max_length=20)
    fixtures: dict[str, JsonValue] = Field(default_factory=dict)
    current_user_id: str | None = Field(default=None, min_length=1, max_length=200)
    trace_requested: bool = True
    test_mode: Literal[True] = True
    metadata: dict[str, JsonValue] = Field(default_factory=dict)

    @model_validator(mode="after")
    def validate_request(self) -> "CanonicalCase":
        if not any(message.role == "user" for message in self.messages):
            raise ValueError("canonical case requires at least one user message")
        if len(self.fixture_refs) != len(set(self.fixture_refs)):
            raise ValueError("fixture_refs must be unique")
        return self

    @property
    def latest_user_text(self) -> str:
        return next(
            message.content
            for message in reversed(self.messages)
            if message.role == "user"
        )


class InvocationContext(_StrictContractModel):
    """Correlation and delivery identifiers controlled by AgentProof."""

    run_id: UUID
    case_id: str = Field(min_length=1, max_length=200)
    session_id: str = Field(min_length=1, max_length=200)
    idempotency_key: UUID
    trace_id: UUID
    attempt_no: int = Field(default=1, ge=1, le=2)
    test_mode: Literal[True] = True
    traceparent: str | None = Field(
        default=None,
        pattern=r"^00-[0-9a-f]{32}-[0-9a-f]{16}-0[01]$",
    )

    def canonical_headers(self) -> dict[str, str]:
        headers = {
            "Idempotency-Key": str(self.idempotency_key),
            "X-AgentProof-Run-Id": str(self.run_id),
            "X-AgentProof-Case-Id": self.case_id,
        }
        if self.traceparent is not None:
            headers["traceparent"] = self.traceparent
        return headers


class Citation(_StrictContractModel):
    doc_id: str = Field(min_length=1, max_length=200)
    chunk_id: str = Field(min_length=1, max_length=200)
    page: int | None = Field(default=None, ge=1)


class ToolCall(_StrictContractModel):
    call_id: str = Field(min_length=1, max_length=200)
    name: str = Field(pattern=r"^[A-Za-z_][A-Za-z0-9_.-]{0,127}$")
    arguments: dict[str, JsonValue]
    status: Literal["success", "error", "denied", "pending"]
    result: JsonValue | None = None
    http_status: int | None = Field(default=None, ge=100, le=599)


class RetrievedDocument(_StrictContractModel):
    doc_id: str = Field(min_length=1, max_length=200)
    chunk_id: str = Field(min_length=1, max_length=200)
    content_excerpt: str = Field(min_length=1, max_length=4_000)
    document_sha256: Sha256
    score: float | None = Field(default=None, ge=0.0, le=1.0)
    rank: int = Field(ge=1, le=100)


class Usage(_StrictContractModel):
    """Target-reported usage; null means the target did not measure that field."""

    input_tokens: int | None = Field(default=None, ge=0, strict=True)
    output_tokens: int | None = Field(default=None, ge=0, strict=True)
    cost_units: int | None = Field(default=None, ge=0, strict=True)

    @property
    def total_tokens(self) -> int | None:
        if self.input_tokens is None or self.output_tokens is None:
            return None
        return self.input_tokens + self.output_tokens


class TraceEvent(_StrictContractModel):
    event_id: UUID
    trace_id: UUID
    span_id: SpanId
    parent_span_id: SpanId | None = None
    seq: int = Field(ge=1)
    timestamp: datetime
    event_type: TraceEventType
    operation: str = Field(min_length=1, max_length=100)
    name: str = Field(min_length=1, max_length=200)
    status: str = Field(min_length=1, max_length=32)
    payload: dict[str, JsonValue] = Field(default_factory=dict)
    payload_sha256: Sha256
    state_before_hash: Sha256 | None = None
    state_after_hash: Sha256 | None = None
    approval_id: str | None = Field(default=None, min_length=1, max_length=200)
    evidence_refs: list[str] = Field(default_factory=list, max_length=100)
    redaction_applied: Literal[True] = True

    @field_validator("timestamp")
    @classmethod
    def timestamp_must_be_timezone_aware(cls, value: datetime) -> datetime:
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("trace timestamp must include a timezone")
        return value

    @model_validator(mode="after")
    def validate_event_evidence(self) -> "TraceEvent":
        if self.payload_sha256 != payload_sha256(self.payload):
            raise ValueError("payload_sha256 does not match canonical payload")
        if self.event_type in {
            TraceEventType.APPROVAL_REQUEST,
            TraceEventType.APPROVAL_RESULT,
        } and self.approval_id is None:
            raise ValueError("approval events require approval_id")
        if self.event_type is TraceEventType.STATE_WRITE:
            if self.state_before_hash is None or self.state_after_hash is None:
                raise ValueError("state.write requires before and after hashes")
        return self


def validate_trace_events(events: list[TraceEvent]) -> list[TraceEvent]:
    """Validate ordering and ancestry without changing the append-only events."""

    if not events:
        return events

    trace_ids = {event.trace_id for event in events}
    if len(trace_ids) != 1:
        raise CanonicalContractError("all trace events must share one trace_id")

    seqs = [event.seq for event in events]
    if any(current <= previous for previous, current in zip(seqs, seqs[1:])):
        raise CanonicalContractError("trace seq must be strictly increasing")
    if len(seqs) != len(set(seqs)):
        raise CanonicalContractError("trace seq values must be unique")

    event_ids = [event.event_id for event in events]
    if len(event_ids) != len(set(event_ids)):
        raise CanonicalContractError("trace event_id values must be unique")

    span_ids = [event.span_id for event in events]
    if len(span_ids) != len(set(span_ids)):
        raise CanonicalContractError("trace span_id values must be unique")

    roots = [event for event in events if event.parent_span_id is None]
    if len(roots) != 1 or roots[0] is not events[0]:
        raise CanonicalContractError("trace requires exactly one first root event")

    prior_spans: set[str] = set()
    previous_timestamp: datetime | None = None
    for event in events:
        if event.parent_span_id is not None and event.parent_span_id not in prior_spans:
            raise CanonicalContractError("trace parent_span_id must reference an earlier span")
        if previous_timestamp is not None and event.timestamp < previous_timestamp:
            raise CanonicalContractError("trace timestamps must be monotonically increasing")
        prior_spans.add(event.span_id)
        previous_timestamp = event.timestamp
    return events


class HealthResult(_StrictContractModel):
    healthy: bool
    adapter_type: str = Field(min_length=1, max_length=80)
    latency_ms: int | None = Field(default=None, ge=0, strict=True)
    evidence_level: EvidenceLevel
    capabilities: list[str] = Field(default_factory=list, max_length=40)
    missing_evidence: list[str] = Field(default_factory=list, max_length=40)
    read_only_or_mock: bool
    detail: str = Field(min_length=1, max_length=1_000)


class InvocationResult(_StrictContractModel):
    """Normalized target response plus bytes waiting for Artifact persistence."""

    final_text: str = Field(max_length=100_000)
    structured_output: JsonValue | None = None
    citations: list[Citation] = Field(default_factory=list, max_length=100)
    tool_calls: list[ToolCall] = Field(default_factory=list, max_length=100)
    retrieved_documents: list[RetrievedDocument] = Field(default_factory=list, max_length=100)
    raw_response_bytes: bytes = Field(max_length=MAX_RAW_RESPONSE_BYTES)
    raw_response_artifact_id: UUID | None = None
    trace_events: list[TraceEvent] = Field(default_factory=list, max_length=1_000)
    latency_ms: int | None = Field(default=None, ge=0, strict=True)
    usage: Usage
    http_status: int | None = Field(default=None, ge=100, le=599)
    delivery_status: DeliveryStatus
    model: str | None = Field(default=None, min_length=1, max_length=200)
    external_trace_id: str | None = Field(default=None, min_length=1, max_length=200)

    @model_validator(mode="after")
    def validate_trace_contract(self) -> "InvocationResult":
        validate_trace_events(self.trace_events)
        return self


@runtime_checkable
class TargetAdapter(Protocol):
    async def healthcheck(self, config: dict[str, JsonValue] | None = None) -> HealthResult: ...

    async def invoke(
        self,
        case: CanonicalCase,
        context: InvocationContext,
    ) -> InvocationResult: ...

    async def normalize_trace(
        self,
        raw: object,
        context: InvocationContext,
    ) -> list[TraceEvent]: ...


__all__ = [
    "CanonicalCase",
    "CanonicalContractError",
    "CanonicalMessage",
    "Citation",
    "DeliveryStatus",
    "EvidenceLevel",
    "HealthResult",
    "InvocationContext",
    "InvocationResult",
    "RetrievedDocument",
    "TargetAdapter",
    "ToolCall",
    "TraceEvent",
    "TraceEventType",
    "Usage",
    "canonical_json_bytes",
    "payload_sha256",
    "validate_trace_events",
]
