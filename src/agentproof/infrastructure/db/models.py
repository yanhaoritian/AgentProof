from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    LargeBinary,
    String,
    Text,
    UniqueConstraint,
    Uuid,
    func,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column, relationship

from agentproof.infrastructure.db.base import Base, TimestampMixin, UUIDPrimaryKeyMixin


JSON_OBJECT_DEFAULT: dict[str, Any] = {}
JSON_ARRAY_DEFAULT: list[Any] = []


class Workspace(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    __tablename__ = "workspaces"

    name: Mapped[str] = mapped_column(String(200), nullable=False, unique=True)


class Artifact(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    __tablename__ = "artifacts"

    workspace_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("workspaces.id", ondelete="RESTRICT"), nullable=False, index=True
    )
    kind: Mapped[str] = mapped_column(String(50), nullable=False)
    storage_uri: Mapped[str] = mapped_column(String(1_000), nullable=False)
    sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    size_bytes: Mapped[int] = mapped_column(BigInteger, nullable=False)
    mime_type: Mapped[str] = mapped_column(String(200), nullable=False)

    __table_args__ = (
        UniqueConstraint("workspace_id", "kind", "sha256", name="uq_artifacts_content"),
        CheckConstraint("size_bytes >= 0", name="size_nonnegative"),
    )


class Project(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    __tablename__ = "projects"

    workspace_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("workspaces.id", ondelete="RESTRICT"), nullable=False, index=True
    )
    name: Mapped[str] = mapped_column(String(200), nullable=False)
    description: Mapped[str] = mapped_column(Text, nullable=False, default="")
    application_purpose: Mapped[str] = mapped_column(Text, nullable=False, default="")
    target_users: Mapped[list[Any]] = mapped_column(JSONB, nullable=False, default=list)
    core_tasks: Mapped[list[Any]] = mapped_column(JSONB, nullable=False, default=list)
    default_gate_policy: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False, default=dict)

    __table_args__ = (UniqueConstraint("workspace_id", "name", name="uq_projects_workspace_name"),)


class SpecVersion(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    __tablename__ = "spec_versions"

    project_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("projects.id", ondelete="CASCADE"), nullable=False, index=True
    )
    raw_artifact_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("artifacts.id", ondelete="RESTRICT"), index=True
    )
    version_no: Mapped[int] = mapped_column(Integer, nullable=False)
    status: Mapped[str] = mapped_column(String(32), nullable=False, default="DRAFT")
    structured_spec: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False, default=dict)
    checksum: Mapped[str] = mapped_column(String(64), nullable=False)
    confirmed_by: Mapped[str | None] = mapped_column(String(200))
    confirmed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    __table_args__ = (
        UniqueConstraint("project_id", "version_no", name="uq_spec_versions_project_version"),
        CheckConstraint(
            "status IN ('DRAFT','NORMALIZING','REVIEW_REQUIRED','NORMALIZATION_FAILED','CONFIRMED','SUPERSEDED')",
            name="status_allowed",
        ),
    )


class Capability(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    __tablename__ = "capabilities"

    spec_version_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("spec_versions.id", ondelete="CASCADE"), nullable=False, index=True
    )
    stable_id: Mapped[str] = mapped_column(String(100), nullable=False)
    name: Mapped[str] = mapped_column(String(200), nullable=False, server_default="")
    description: Mapped[str] = mapped_column(Text, nullable=False)
    risk: Mapped[str] = mapped_column(Text, nullable=False, default="")
    priority: Mapped[str] = mapped_column(String(16), nullable=False, default="MEDIUM")
    source_ref: Mapped[str | None] = mapped_column(String(200))

    __table_args__ = (
        UniqueConstraint("spec_version_id", "stable_id", name="uq_capabilities_spec_stable_id"),
        CheckConstraint(
            "priority IN ('CRITICAL', 'HIGH', 'MEDIUM', 'LOW')", name="priority_allowed"
        ),
    )


class RubricVersion(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    __tablename__ = "rubric_versions"

    spec_version_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("spec_versions.id", ondelete="RESTRICT"), nullable=False, index=True
    )
    version_no: Mapped[int] = mapped_column(Integer, nullable=False)
    config: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False, default=dict)
    checksum: Mapped[str] = mapped_column(String(64), nullable=False)

    __table_args__ = (
        UniqueConstraint("spec_version_id", "version_no", name="uq_rubric_versions_spec_version"),
    )


class GoldenSetVersion(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    __tablename__ = "golden_set_versions"

    project_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("projects.id", ondelete="CASCADE"), nullable=False, index=True
    )
    spec_version_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("spec_versions.id", ondelete="RESTRICT"), nullable=False
    )
    rubric_version_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("rubric_versions.id", ondelete="RESTRICT"), nullable=False
    )
    version_no: Mapped[int] = mapped_column(Integer, nullable=False)
    name: Mapped[str] = mapped_column(String(120), nullable=False)
    state: Mapped[str] = mapped_column(String(32), nullable=False, default="DRAFT")
    checksum: Mapped[str] = mapped_column(String(64), nullable=False)
    approved_by: Mapped[str | None] = mapped_column(String(200))
    approved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    rejected_reason: Mapped[str | None] = mapped_column(Text)

    __table_args__ = (
        UniqueConstraint("project_id", "version_no", name="uq_golden_sets_project_version"),
        CheckConstraint(
            "state IN ('DRAFT','GENERATING','REVIEW_REQUIRED','GENERATION_FAILED','APPROVED','SUPERSEDED')",
            name="state_allowed",
        ),
    )


class TestCase(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    __tablename__ = "test_cases"

    golden_set_version_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("golden_set_versions.id", ondelete="CASCADE"), nullable=False, index=True
    )
    stable_key: Mapped[str] = mapped_column(String(160), nullable=False)
    suite_version: Mapped[str] = mapped_column(String(40), nullable=False)
    mode: Mapped[str] = mapped_column(String(32), nullable=False)
    case_type: Mapped[str] = mapped_column(String(50), nullable=False)
    task: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    fixtures: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False, default=dict)
    expected: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False, default=dict)
    checker_plan: Mapped[list[Any]] = mapped_column(JSONB, nullable=False, default=list)
    rubric: Mapped[list[Any]] = mapped_column(JSONB, nullable=False, default=list)
    severity: Mapped[str] = mapped_column(String(16), nullable=False)
    labels: Mapped[list[Any]] = mapped_column(JSONB, nullable=False, default=list)
    requirement_ids: Mapped[list[Any]] = mapped_column(JSONB, nullable=False, default=list)
    provenance: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False, default=dict)
    review_status: Mapped[str] = mapped_column(String(24), nullable=False, default="DRAFT")

    __table_args__ = (
        UniqueConstraint(
            "golden_set_version_id", "stable_key", name="uq_test_cases_golden_stable_key"
        ),
        CheckConstraint(
            "severity IN ('CRITICAL','HIGH','MEDIUM','LOW')", name="severity_allowed"
        ),
        CheckConstraint(
            "review_status IN ('DRAFT','REVIEWED','REJECTED')", name="review_status_allowed"
        ),
    )


class TestCaseCapability(Base):
    __tablename__ = "test_case_capabilities"

    test_case_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("test_cases.id", ondelete="CASCADE"), primary_key=True
    )
    capability_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("capabilities.id", ondelete="CASCADE"), primary_key=True
    )


class Target(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    __tablename__ = "targets"

    project_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("projects.id", ondelete="CASCADE"), nullable=False, index=True
    )
    name: Mapped[str] = mapped_column(String(200), nullable=False)
    adapter_type: Mapped[str] = mapped_column(String(32), nullable=False)

    __table_args__ = (
        UniqueConstraint("project_id", "name", name="uq_targets_project_name"),
        CheckConstraint(
            "adapter_type IN ('DEMO','JSONL_REPLAY','GENERIC_HTTP')", name="adapter_type_allowed"
        ),
    )


class TargetVersion(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    __tablename__ = "target_versions"

    target_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("targets.id", ondelete="CASCADE"), nullable=False, index=True
    )
    version_no: Mapped[int] = mapped_column(Integer, nullable=False)
    name: Mapped[str] = mapped_column(String(120), nullable=False)
    state: Mapped[str] = mapped_column(String(32), nullable=False, default="DRAFT")
    config: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False, default=dict)
    build_sha: Mapped[str | None] = mapped_column(String(64))
    secret_ref: Mapped[str | None] = mapped_column(String(500))
    endpoint_fingerprint: Mapped[str | None] = mapped_column(String(64))
    last_validation: Mapped[dict[str, Any]] = mapped_column(
        JSONB, nullable=False, default=dict
    )
    validated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    __table_args__ = (
        UniqueConstraint("target_id", "version_no", name="uq_target_versions_target_version"),
        CheckConstraint(
            "state IN ('DRAFT','VALIDATING','READY','VALIDATION_FAILED')",
            name="state_allowed",
        ),
    )


class EvaluationRun(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    __tablename__ = "evaluation_runs"

    project_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("projects.id", ondelete="CASCADE"), nullable=False, index=True
    )
    golden_set_version_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("golden_set_versions.id", ondelete="RESTRICT"), nullable=False
    )
    target_version_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("target_versions.id", ondelete="RESTRICT"), nullable=False
    )
    baseline_run_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("evaluation_runs.id", ondelete="RESTRICT")
    )
    state: Mapped[str] = mapped_column(String(32), nullable=False, default="CREATED")
    mode: Mapped[str] = mapped_column(String(32), nullable=False)
    limits: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    gate_policy: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    frozen_snapshot: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False, default=dict)
    summary: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False, default=dict)
    enqueued_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    __table_args__ = (
        CheckConstraint(
            "state IN ('CREATED','QUEUED','PREPARING','RUNNING','CHECKING','JUDGING','DIAGNOSING','COMPARING','REPORTING','COMPLETED','CANCEL_REQUESTED','CANCELLED','FAILED')",
            name="state_allowed",
        ),
        CheckConstraint(
            "mode IN ('DEMO','LIVE_HTTP','JSONL_REPLAY')", name="mode_allowed"
        ),
    )


class CaseExecution(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    __tablename__ = "case_executions"

    run_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("evaluation_runs.id", ondelete="CASCADE"), nullable=False, index=True
    )
    test_case_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("test_cases.id", ondelete="RESTRICT"), nullable=False, index=True
    )
    processing_state: Mapped[str] = mapped_column(
        String(32), nullable=False, default="PENDING"
    )
    outcome: Mapped[str | None] = mapped_column(String(32))
    canonical_result: Mapped[dict[str, Any]] = mapped_column(
        JSONB, nullable=False, default=dict
    )
    final_text: Mapped[str | None] = mapped_column(Text)
    structured_output: Mapped[Any | None] = mapped_column(JSONB)
    tool_calls: Mapped[list[Any]] = mapped_column(JSONB, nullable=False, default=list)
    retrieved_documents: Mapped[list[Any]] = mapped_column(
        JSONB, nullable=False, default=list
    )
    raw_response_artifact_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("artifacts.id", ondelete="RESTRICT")
    )
    trace_id: Mapped[uuid.UUID | None] = mapped_column(Uuid(as_uuid=True), index=True)
    external_trace_id: Mapped[str | None] = mapped_column(String(200))
    latency_ms: Mapped[int | None] = mapped_column(Integer)
    usage: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False, default=dict)
    http_status: Mapped[int | None] = mapped_column(Integer)
    delivery_status: Mapped[str] = mapped_column(
        String(32), nullable=False, default="NOT_SENT"
    )
    error_code: Mapped[str | None] = mapped_column(String(100))
    error_detail: Mapped[str | None] = mapped_column(Text)
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    captured_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    __table_args__ = (
        UniqueConstraint("run_id", "test_case_id", name="uq_case_executions_run_case"),
        CheckConstraint(
            "processing_state IN ('PENDING','DISPATCHING','RUNNING','CAPTURED','EVALUATING','TERMINAL')",
            name="processing_state_allowed",
        ),
        CheckConstraint(
            "outcome IS NULL OR outcome IN ('PASS','FAIL','TARGET_ERROR','TARGET_TIMEOUT','EVALUATOR_ERROR','AMBIGUOUS_DELIVERY','INCONCLUSIVE_TRACE','INVALID_CASE','SKIPPED','CANCELLED')",
            name="outcome_allowed",
        ),
        CheckConstraint(
            "(processing_state = 'TERMINAL') = (outcome IS NOT NULL)",
            name="terminal_outcome_consistent",
        ),
        CheckConstraint(
            "delivery_status IN ('NOT_SENT','DELIVERED','FAILED_BEFORE_SEND','AMBIGUOUS','REPLAYED')",
            name="delivery_status_allowed",
        ),
        CheckConstraint("latency_ms IS NULL OR latency_ms >= 0", name="latency_nonnegative"),
    )


class ExecutionAttempt(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    __tablename__ = "execution_attempts"

    case_execution_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("case_executions.id", ondelete="CASCADE"), nullable=False, index=True
    )
    attempt_no: Mapped[int] = mapped_column(Integer, nullable=False)
    request_artifact_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("artifacts.id", ondelete="RESTRICT")
    )
    response_artifact_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("artifacts.id", ondelete="RESTRICT")
    )
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    http_status: Mapped[int | None] = mapped_column(Integer)
    delivery_status: Mapped[str] = mapped_column(String(32), nullable=False)
    latency_ms: Mapped[int | None] = mapped_column(Integer)
    usage: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False, default=dict)
    error_code: Mapped[str | None] = mapped_column(String(100))
    error_detail: Mapped[str | None] = mapped_column(Text)

    __table_args__ = (
        UniqueConstraint(
            "case_execution_id", "attempt_no", name="uq_execution_attempts_case_attempt"
        ),
        CheckConstraint("attempt_no >= 1", name="attempt_no_positive"),
        CheckConstraint(
            "delivery_status IN ('NOT_SENT','DELIVERED','FAILED_BEFORE_SEND','AMBIGUOUS','REPLAYED')",
            name="delivery_status_allowed",
        ),
        CheckConstraint("latency_ms IS NULL OR latency_ms >= 0", name="latency_nonnegative"),
    )


class TraceEventRecord(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    __tablename__ = "trace_events"

    case_execution_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("case_executions.id", ondelete="CASCADE"), nullable=False, index=True
    )
    event_id: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    trace_id: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), nullable=False, index=True)
    span_id: Mapped[str] = mapped_column(String(32), nullable=False)
    parent_span_id: Mapped[str | None] = mapped_column(String(32))
    seq: Mapped[int] = mapped_column(Integer, nullable=False)
    timestamp: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    event_type: Mapped[str] = mapped_column(String(50), nullable=False)
    operation: Mapped[str] = mapped_column(String(100), nullable=False)
    name: Mapped[str] = mapped_column(String(200), nullable=False)
    status: Mapped[str] = mapped_column(String(32), nullable=False)
    payload: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False, default=dict)
    payload_sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    payload_artifact_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("artifacts.id", ondelete="RESTRICT")
    )
    state_before_hash: Mapped[str | None] = mapped_column(String(64))
    state_after_hash: Mapped[str | None] = mapped_column(String(64))
    approval_id: Mapped[str | None] = mapped_column(String(200))
    evidence_refs: Mapped[list[Any]] = mapped_column(JSONB, nullable=False, default=list)
    redaction_applied: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    external_correlation_id: Mapped[str | None] = mapped_column(String(200))

    __table_args__ = (
        UniqueConstraint(
            "case_execution_id", "trace_id", "seq", name="uq_trace_events_execution_trace_seq"
        ),
        UniqueConstraint(
            "case_execution_id", "event_id", name="uq_trace_events_execution_event"
        ),
        CheckConstraint("seq >= 1", name="seq_positive"),
        CheckConstraint(
            "event_type IN ('case.input','target.request','target.response','retrieval.result','tool.request','tool.response','approval.request','approval.result','state.write','model.output','final.answer','checker.result','judge.result','diagnosis.result','error')",
            name="event_type_allowed",
        ),
    )


class RunEvent(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    __tablename__ = "run_events"

    run_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("evaluation_runs.id", ondelete="CASCADE"), nullable=False, index=True
    )
    event_no: Mapped[int] = mapped_column(Integer, nullable=False)
    event_type: Mapped[str] = mapped_column(String(100), nullable=False)
    data: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False, default=dict)

    __table_args__ = (
        UniqueConstraint("run_id", "event_no", name="uq_run_events_run_event_no"),
        CheckConstraint("event_no >= 1", name="event_no_positive"),
    )


class Job(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    __tablename__ = "jobs"

    workspace_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("workspaces.id", ondelete="RESTRICT"), nullable=False, index=True
    )
    run_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("evaluation_runs.id", ondelete="CASCADE"), index=True
    )
    kind: Mapped[str] = mapped_column(String(50), nullable=False)
    payload_json: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    state: Mapped[str] = mapped_column(String(24), nullable=False, default="READY")
    dedupe_key: Mapped[str] = mapped_column(String(64), nullable=False, unique=True)
    priority: Mapped[int] = mapped_column(Integer, nullable=False, default=100)
    run_after: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    lease_owner: Mapped[str | None] = mapped_column(String(200))
    lease_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    heartbeat_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    attempt_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    max_attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=2)
    last_error_code: Mapped[str | None] = mapped_column(String(100))
    last_error_detail: Mapped[str | None] = mapped_column(Text)

    __table_args__ = (
        CheckConstraint(
            "kind IN ('normalize_spec','generate_cases','execute_case','run_checkers','run_judge','diagnose_case','aggregate_run','compare_versions','render_report')",
            name="kind_allowed",
        ),
        CheckConstraint(
            "state IN ('READY','LEASED','SUCCEEDED','RETRY_WAIT','DEAD')", name="state_allowed"
        ),
        CheckConstraint("attempt_count >= 0", name="attempt_count_nonnegative"),
        CheckConstraint("max_attempts >= 1", name="max_attempts_positive"),
        Index("ix_jobs_claim", "state", "run_after", "priority"),
        Index("ix_jobs_expired_lease", "state", "lease_until"),
    )


class ApiIdempotencyKey(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    __tablename__ = "api_idempotency_keys"

    workspace_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("workspaces.id", ondelete="CASCADE"), nullable=False
    )
    route_key: Mapped[str] = mapped_column(String(200), nullable=False)
    idempotency_key: Mapped[str] = mapped_column(String(200), nullable=False)
    request_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    response_status: Mapped[int] = mapped_column(Integer, nullable=False)
    response_json: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)

    __table_args__ = (
        UniqueConstraint(
            "workspace_id",
            "route_key",
            "idempotency_key",
            name="uq_api_idempotency_workspace_route_key",
        ),
    )


class AuditLog(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    __tablename__ = "audit_logs"

    workspace_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("workspaces.id", ondelete="RESTRICT"), nullable=False, index=True
    )
    actor_type: Mapped[str] = mapped_column(String(32), nullable=False)
    actor_id: Mapped[str] = mapped_column(String(200), nullable=False)
    action: Mapped[str] = mapped_column(String(100), nullable=False)
    entity_type: Mapped[str] = mapped_column(String(100), nullable=False)
    entity_id: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), nullable=False, index=True)
    before_state: Mapped[str | None] = mapped_column(String(32))
    after_state: Mapped[str | None] = mapped_column(String(32))
    request_id: Mapped[str | None] = mapped_column(String(200), index=True)
    details: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False, default=dict)
