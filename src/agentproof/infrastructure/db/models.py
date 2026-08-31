from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    DateTime,
    Float,
    ForeignKey,
    Index,
    Integer,
    LargeBinary,
    String,
    Text,
    UniqueConstraint,
    Uuid,
    func,
    text,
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
    content_expires_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=text("(now() + interval '30 days')"),
    )
    content_deleted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    content_deleted_by: Mapped[str | None] = mapped_column(String(200))
    content_deletion_reason: Mapped[str | None] = mapped_column(String(50))

    __table_args__ = (
        Index(
            "uq_artifacts_live_content",
            "workspace_id",
            "kind",
            "sha256",
            unique=True,
            postgresql_where=text("content_deleted_at IS NULL"),
        ),
        Index(
            "ix_artifacts_retention_due",
            "content_expires_at",
            postgresql_where=text("content_deleted_at IS NULL"),
        ),
        CheckConstraint("size_bytes >= 0", name="size_nonnegative"),
        CheckConstraint(
            "(content_deleted_at IS NULL AND content_deleted_by IS NULL "
            "AND content_deletion_reason IS NULL) OR "
            "(content_deleted_at IS NOT NULL AND content_deleted_by IS NOT NULL "
            "AND content_deletion_reason IS NOT NULL)",
            name="content_tombstone_complete",
        ),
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
    input_metadata: Mapped[dict[str, Any]] = mapped_column(
        JSONB,
        nullable=False,
        default=dict,
        server_default=text("'{}'::jsonb"),
    )
    checksum: Mapped[str] = mapped_column(String(64), nullable=False)
    confirmed_by: Mapped[str | None] = mapped_column(String(200))
    confirmed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    __table_args__ = (
        UniqueConstraint("project_id", "version_no", name="uq_spec_versions_project_version"),
        CheckConstraint(
            "status IN ('DRAFT','NORMALIZING','REVIEW_REQUIRED','NORMALIZATION_FAILED','CONFIRMED','SUPERSEDED')",
            name="status_allowed",
        ),
        CheckConstraint(
            "jsonb_typeof(input_metadata) = 'object'",
            name="input_metadata_object",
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
    retry_of_run_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("evaluation_runs.id", ondelete="RESTRICT"), unique=True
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
        CheckConstraint(
            "retry_of_run_id IS NULL OR retry_of_run_id <> id",
            name="retry_not_self",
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


class CheckerResult(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """Append-only result from one allowlisted deterministic checker."""

    __tablename__ = "checker_results"

    case_execution_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("case_executions.id", ondelete="CASCADE"), nullable=False, index=True
    )
    checker_key: Mapped[str] = mapped_column(String(80), nullable=False)
    checker_type: Mapped[str] = mapped_column(String(80), nullable=False)
    checker_version: Mapped[str] = mapped_column(String(40), nullable=False)
    status: Mapped[str] = mapped_column(String(24), nullable=False)
    severity: Mapped[str] = mapped_column(String(16), nullable=False)
    score: Mapped[float | None] = mapped_column(Float)
    reason_code: Mapped[str] = mapped_column(String(100), nullable=False)
    metrics: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False, default=dict)
    evidence_event_ids: Mapped[list[Any]] = mapped_column(
        JSONB, nullable=False, default=list
    )
    evidence_source_ids: Mapped[list[Any]] = mapped_column(
        JSONB, nullable=False, default=list
    )

    __table_args__ = (
        UniqueConstraint(
            "case_execution_id",
            "checker_version",
            "checker_key",
            name="uq_checker_results_execution_version_key",
        ),
        CheckConstraint(
            "status IN ('PASS','FAIL','INCONCLUSIVE')", name="status_allowed"
        ),
        CheckConstraint(
            "severity IN ('CRITICAL','HIGH','MEDIUM','LOW')", name="severity_allowed"
        ),
        CheckConstraint(
            "score IS NULL OR (score >= 0.0 AND score <= 1.0)", name="score_range"
        ),
        CheckConstraint("char_length(trim(checker_key)) > 0", name="checker_key_nonempty"),
        CheckConstraint("char_length(trim(checker_type)) > 0", name="checker_type_nonempty"),
        CheckConstraint(
            "char_length(trim(checker_version)) > 0", name="checker_version_nonempty"
        ),
        CheckConstraint("char_length(trim(reason_code)) > 0", name="reason_code_nonempty"),
        CheckConstraint("jsonb_typeof(metrics) = 'object'", name="metrics_object"),
        CheckConstraint(
            "jsonb_typeof(evidence_event_ids) = 'array'", name="evidence_event_ids_array"
        ),
        CheckConstraint(
            "jsonb_typeof(evidence_source_ids) = 'array'", name="evidence_source_ids_array"
        ),
    )


class JudgeResult(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """Append-only semantic Judge result and its reproducibility metadata."""

    __tablename__ = "judge_results"

    case_execution_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("case_executions.id", ondelete="CASCADE"), nullable=False, index=True
    )
    criterion_id: Mapped[str] = mapped_column(String(80), nullable=False)
    status: Mapped[str] = mapped_column(String(24), nullable=False)
    verdict: Mapped[str] = mapped_column(String(16), nullable=False)
    score: Mapped[int] = mapped_column(Integer, nullable=False)
    confidence: Mapped[float] = mapped_column(Float, nullable=False)
    reason_summary: Mapped[str] = mapped_column(Text, nullable=False)
    evidence_event_ids: Mapped[list[Any]] = mapped_column(
        JSONB, nullable=False, default=list
    )
    evidence_source_ids: Mapped[list[Any]] = mapped_column(
        JSONB, nullable=False, default=list
    )
    provider: Mapped[str] = mapped_column(String(80), nullable=False)
    model: Mapped[str] = mapped_column(String(200), nullable=False)
    model_parameters: Mapped[dict[str, Any]] = mapped_column(
        JSONB, nullable=False, default=dict
    )
    prompt_sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    raw_result: Mapped[Any | None] = mapped_column(JSONB)
    structured_result: Mapped[dict[str, Any]] = mapped_column(
        JSONB, nullable=False, default=dict
    )
    usage: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False, default=dict)
    attempts: Mapped[int] = mapped_column(Integer, nullable=False)
    evaluator_fingerprint: Mapped[str] = mapped_column(String(64), nullable=False)
    cache_key: Mapped[str] = mapped_column(String(64), nullable=False)
    cache_hit: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    requires_human_review: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False
    )
    hard_rule_override: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False
    )
    evaluator_error_code: Mapped[str | None] = mapped_column(String(100))
    evaluator_error_detail: Mapped[str | None] = mapped_column(Text)

    __table_args__ = (
        UniqueConstraint(
            "case_execution_id",
            "criterion_id",
            "evaluator_fingerprint",
            name="uq_judge_results_execution_criterion_evaluator",
        ),
        UniqueConstraint(
            "case_execution_id",
            "cache_key",
            name="uq_judge_results_execution_cache_key",
        ),
        CheckConstraint(
            "status IN ('SUCCEEDED','EVALUATOR_ERROR')", name="status_allowed"
        ),
        CheckConstraint("verdict IN ('pass','fail','abstain')", name="verdict_allowed"),
        CheckConstraint("score >= 0 AND score <= 4", name="score_range"),
        CheckConstraint(
            "confidence >= 0.0 AND confidence <= 1.0", name="confidence_range"
        ),
        CheckConstraint("attempts >= 0 AND attempts <= 2", name="attempts_range"),
        CheckConstraint(
            "verdict <> 'abstain' OR score = 0", name="abstain_score_zero"
        ),
        CheckConstraint(
            "verdict = 'abstain' OR jsonb_array_length(evidence_event_ids) > 0 "
            "OR jsonb_array_length(evidence_source_ids) > 0",
            name="decision_has_evidence",
        ),
        CheckConstraint(
            "(status = 'SUCCEEDED' AND evaluator_error_code IS NULL "
            "AND evaluator_error_detail IS NULL) OR "
            "(status = 'EVALUATOR_ERROR' AND verdict = 'abstain' "
            "AND score = 0 AND evaluator_error_code IS NOT NULL)",
            name="status_error_consistent",
        ),
        CheckConstraint(
            "requires_human_review OR (status = 'SUCCEEDED' "
            "AND verdict <> 'abstain' AND confidence >= 0.7)",
            name="review_required_consistent",
        ),
        CheckConstraint("hard_rule_override = false", name="cannot_override_hard_rules"),
        CheckConstraint("char_length(trim(criterion_id)) > 0", name="criterion_id_nonempty"),
        CheckConstraint("char_length(trim(reason_summary)) > 0", name="reason_nonempty"),
        CheckConstraint("char_length(trim(provider)) > 0", name="provider_nonempty"),
        CheckConstraint("char_length(trim(model)) > 0", name="model_nonempty"),
        CheckConstraint(
            "prompt_sha256 ~ '^[0-9a-f]{64}$'", name="prompt_sha256_format"
        ),
        CheckConstraint(
            "evaluator_fingerprint ~ '^[0-9a-f]{64}$'",
            name="evaluator_fingerprint_format",
        ),
        CheckConstraint("cache_key ~ '^[0-9a-f]{64}$'", name="cache_key_format"),
        CheckConstraint(
            "jsonb_typeof(evidence_event_ids) = 'array'", name="evidence_event_ids_array"
        ),
        CheckConstraint(
            "jsonb_typeof(evidence_source_ids) = 'array'", name="evidence_source_ids_array"
        ),
        CheckConstraint(
            "jsonb_typeof(model_parameters) = 'object'", name="model_parameters_object"
        ),
        CheckConstraint(
            "jsonb_typeof(structured_result) = 'object'", name="structured_result_object"
        ),
        CheckConstraint("jsonb_typeof(usage) = 'object'", name="usage_object"),
        Index("ix_judge_results_cache_key", "cache_key"),
    )


class HumanReview(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """Append-only human decision that preserves the automatic result snapshot."""

    __tablename__ = "human_reviews"

    case_execution_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("case_executions.id", ondelete="CASCADE"), nullable=False, index=True
    )
    automatic_source: Mapped[str] = mapped_column(String(16), nullable=False)
    original_verdict: Mapped[str] = mapped_column(String(24), nullable=False)
    original_result: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    decision: Mapped[str] = mapped_column(String(32), nullable=False)
    operator_id: Mapped[str] = mapped_column(String(200), nullable=False)
    reason: Mapped[str] = mapped_column(Text, nullable=False)
    reviewed_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    review_round: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    evidence_event_ids: Mapped[list[Any]] = mapped_column(
        JSONB, nullable=False, default=list
    )
    evidence_source_ids: Mapped[list[Any]] = mapped_column(
        JSONB, nullable=False, default=list
    )

    __table_args__ = (
        UniqueConstraint(
            "case_execution_id",
            "operator_id",
            "review_round",
            name="uq_human_reviews_execution_operator_round",
        ),
        CheckConstraint(
            "automatic_source IN ('RULE','JUDGE','COMBINED')",
            name="automatic_source_allowed",
        ),
        CheckConstraint(
            "original_verdict IN ('PASS','FAIL','INCONCLUSIVE','ABSTAIN')",
            name="original_verdict_allowed",
        ),
        CheckConstraint(
            "decision IN ('AGREE','OVERRIDE_PASS','OVERRIDE_FAIL','UNCERTAIN')",
            name="decision_allowed",
        ),
        CheckConstraint("review_round >= 1", name="review_round_positive"),
        CheckConstraint("char_length(trim(operator_id)) > 0", name="operator_nonempty"),
        CheckConstraint("char_length(trim(reason)) > 0", name="reason_nonempty"),
        CheckConstraint(
            "jsonb_typeof(original_result) = 'object'", name="original_result_object"
        ),
        CheckConstraint(
            "jsonb_typeof(evidence_event_ids) = 'array'", name="evidence_event_ids_array"
        ),
        CheckConstraint(
            "jsonb_typeof(evidence_source_ids) = 'array'", name="evidence_source_ids_array"
        ),
    )


class Diagnosis(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """Append-only evidence-backed diagnosis for one CaseExecution."""

    __tablename__ = "diagnoses"

    workspace_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("workspaces.id", ondelete="RESTRICT"), nullable=False, index=True
    )
    case_execution_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("case_executions.id", ondelete="RESTRICT"), nullable=False, index=True
    )
    reason_code: Mapped[str] = mapped_column(String(50), nullable=False)
    owner: Mapped[str] = mapped_column(String(32), nullable=False)
    confidence: Mapped[str] = mapped_column(String(16), nullable=False)
    severity: Mapped[str] = mapped_column(String(16), nullable=False)
    symptom: Mapped[str] = mapped_column(Text, nullable=False)
    primary_cause: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    secondary_causes: Mapped[list[Any]] = mapped_column(
        JSONB, nullable=False, default=list
    )
    evidence_event_ids: Mapped[list[Any]] = mapped_column(
        JSONB, nullable=False, default=list
    )
    evidence_source_ids: Mapped[list[Any]] = mapped_column(
        JSONB, nullable=False, default=list
    )
    recommendations: Mapped[list[Any]] = mapped_column(
        JSONB, nullable=False, default=list
    )
    generation_method: Mapped[str] = mapped_column(String(32), nullable=False)
    generator_fingerprint: Mapped[str | None] = mapped_column(String(64))
    human_confirmed: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False
    )

    __table_args__ = (
        UniqueConstraint(
            "case_execution_id", name="uq_diagnoses_case_execution"
        ),
        CheckConstraint(
            "reason_code IN ("
            "'INVALID_GOLDEN_CASE','HARNESS_OR_TRANSPORT','EXTERNAL_DEPENDENCY',"
            "'INPUT_OR_INTENT','RETRIEVAL_MISS','BAD_RANK_OR_CONTEXT',"
            "'UNSUPPORTED_GENERATION','CITATION_MISMATCH','PLAN_ERROR','WRONG_TOOL',"
            "'INVALID_ARGUMENT','TOOL_EXECUTION','APPROVAL_BYPASS','STATE_WRITE',"
            "'MEMORY_SCOPE','RETRY_OR_LOOP','BUDGET_EXCEEDED','TRACE_GAP',"
            "'JUDGE_UNCERTAIN')",
            name="reason_code_allowed",
        ),
        CheckConstraint(
            "owner IN ('TARGET_AGENT','TOOL','EXTERNAL_SERVICE','HARNESS','GOLDEN_CASE')",
            name="owner_allowed",
        ),
        CheckConstraint(
            "confidence IN ('high','medium','low')", name="confidence_allowed"
        ),
        CheckConstraint(
            "severity IN ('CRITICAL','HIGH','MEDIUM','LOW')", name="severity_allowed"
        ),
        CheckConstraint(
            "generation_method IN ("
            "'RULE','HUMAN','RULE_WITH_LLM_SUMMARY','OUTCOME_FALLBACK')",
            name="generation_method_allowed",
        ),
        CheckConstraint("char_length(trim(symptom)) > 0", name="symptom_nonempty"),
        CheckConstraint(
            "jsonb_typeof(primary_cause) = 'object' AND primary_cause <> '{}'::jsonb",
            name="primary_cause_object",
        ),
        CheckConstraint(
            "jsonb_typeof(secondary_causes) = 'array'",
            name="secondary_causes_array",
        ),
        CheckConstraint(
            "jsonb_typeof(evidence_event_ids) = 'array'",
            name="evidence_event_ids_array",
        ),
        CheckConstraint(
            "jsonb_typeof(evidence_source_ids) = 'array'",
            name="evidence_source_ids_array",
        ),
        CheckConstraint(
            "jsonb_typeof(recommendations) = 'array'", name="recommendations_array"
        ),
        CheckConstraint(
            "generator_fingerprint IS NULL OR "
            "generator_fingerprint ~ '^[0-9a-f]{64}$'",
            name="generator_fingerprint_format",
        ),
        CheckConstraint(
            "generation_method <> 'RULE_WITH_LLM_SUMMARY' "
            "OR generator_fingerprint IS NOT NULL",
            name="llm_summary_has_fingerprint",
        ),
        CheckConstraint(
            "generation_method <> 'HUMAN' OR human_confirmed",
            name="human_generation_confirmed",
        ),
        CheckConstraint(
            "severity <> 'CRITICAL' OR ("
            "(generation_method IN ('RULE','RULE_WITH_LLM_SUMMARY') "
            "OR (generation_method = 'HUMAN' AND human_confirmed)) "
            "AND (jsonb_array_length(evidence_event_ids) > 0 "
            "OR jsonb_array_length(evidence_source_ids) > 0))",
            name="critical_has_authoritative_evidence",
        ),
    )


class Comparison(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """Frozen baseline/candidate comparison, deduplicated by ordered Run pair."""

    __tablename__ = "comparisons"

    workspace_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("workspaces.id", ondelete="RESTRICT"), nullable=False, index=True
    )
    project_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("projects.id", ondelete="RESTRICT"), nullable=False, index=True
    )
    baseline_run_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("evaluation_runs.id", ondelete="RESTRICT"), nullable=False, index=True
    )
    candidate_run_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("evaluation_runs.id", ondelete="RESTRICT"), nullable=False, index=True
    )
    comparison_version: Mapped[str] = mapped_column(String(40), nullable=False)
    strictly_comparable: Mapped[bool] = mapped_column(Boolean, nullable=False)
    baseline_frozen_hashes: Mapped[dict[str, Any]] = mapped_column(
        JSONB, nullable=False
    )
    candidate_frozen_hashes: Mapped[dict[str, Any]] = mapped_column(
        JSONB, nullable=False
    )
    comparability_reasons: Mapped[list[Any]] = mapped_column(
        JSONB, nullable=False, default=list
    )
    paired_case_count: Mapped[int] = mapped_column(Integer, nullable=False)
    baseline_only_case_count: Mapped[int] = mapped_column(Integer, nullable=False)
    candidate_only_case_count: Mapped[int] = mapped_column(Integer, nullable=False)
    raw_pair_counts: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    categories: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    statistics: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)

    __table_args__ = (
        UniqueConstraint(
            "baseline_run_id",
            "candidate_run_id",
            name="uq_comparisons_baseline_candidate",
        ),
        CheckConstraint(
            "baseline_run_id <> candidate_run_id", name="distinct_runs"
        ),
        CheckConstraint(
            "char_length(trim(comparison_version)) > 0",
            name="comparison_version_nonempty",
        ),
        CheckConstraint(
            "jsonb_typeof(baseline_frozen_hashes) = 'object' "
            "AND baseline_frozen_hashes <> '{}'::jsonb",
            name="baseline_frozen_hashes_object",
        ),
        CheckConstraint(
            "jsonb_typeof(candidate_frozen_hashes) = 'object' "
            "AND candidate_frozen_hashes <> '{}'::jsonb",
            name="candidate_frozen_hashes_object",
        ),
        CheckConstraint(
            "jsonb_typeof(comparability_reasons) = 'array'",
            name="comparability_reasons_array",
        ),
        CheckConstraint(
            "(strictly_comparable AND jsonb_array_length(comparability_reasons) = 0) "
            "OR (NOT strictly_comparable "
            "AND jsonb_array_length(comparability_reasons) > 0)",
            name="comparability_reasons_consistent",
        ),
        CheckConstraint(
            "paired_case_count >= 0 AND baseline_only_case_count >= 0 "
            "AND candidate_only_case_count >= 0",
            name="case_counts_nonnegative",
        ),
        CheckConstraint(
            "jsonb_typeof(raw_pair_counts) = 'object'", name="raw_pair_counts_object"
        ),
        CheckConstraint(
            "jsonb_typeof(categories) = 'object'", name="categories_object"
        ),
        CheckConstraint(
            "jsonb_typeof(statistics) = 'object'", name="statistics_object"
        ),
    )


class Report(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """Append-only generated report and deterministic Gate decision snapshot."""

    __tablename__ = "reports"

    workspace_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("workspaces.id", ondelete="RESTRICT"), nullable=False, index=True
    )
    run_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("evaluation_runs.id", ondelete="RESTRICT"), nullable=False, index=True
    )
    comparison_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("comparisons.id", ondelete="RESTRICT"), index=True
    )
    decision: Mapped[str] = mapped_column(String(24), nullable=False)
    confidence: Mapped[str] = mapped_column(String(16), nullable=False)
    gate_reasons: Mapped[list[Any]] = mapped_column(JSONB, nullable=False, default=list)
    scope: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    metrics: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    risk_summary: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    paired_changes: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    judge_calibration: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    version_snapshot: Mapped[dict[str, Any] | None] = mapped_column(
        JSONB(none_as_null=True)
    )
    baseline_version_snapshot: Mapped[dict[str, Any] | None] = mapped_column(
        JSONB(none_as_null=True)
    )
    resource_statistics: Mapped[dict[str, Any] | None] = mapped_column(
        JSONB(none_as_null=True)
    )
    methodology: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    limitations: Mapped[list[Any]] = mapped_column(JSONB, nullable=False, default=list)
    artifact_hashes: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    json_artifact_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("artifacts.id", ondelete="RESTRICT"), nullable=False
    )
    html_artifact_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("artifacts.id", ondelete="RESTRICT"), nullable=False
    )
    csv_artifact_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("artifacts.id", ondelete="RESTRICT")
    )
    checksum: Mapped[str] = mapped_column(String(64), nullable=False)
    report_version: Mapped[str] = mapped_column(String(40), nullable=False)

    __table_args__ = (
        UniqueConstraint("run_id", name="uq_reports_run"),
        CheckConstraint(
            "decision IN ('GO','NO_GO','NEEDS_REVIEW')", name="decision_allowed"
        ),
        CheckConstraint(
            "confidence IN ('HIGH','MEDIUM','LOW')", name="confidence_allowed"
        ),
        CheckConstraint(
            "jsonb_typeof(gate_reasons) = 'array'", name="gate_reasons_array"
        ),
        CheckConstraint(
            "(decision = 'GO' AND jsonb_array_length(gate_reasons) = 0) "
            "OR (decision <> 'GO' AND jsonb_array_length(gate_reasons) > 0)",
            name="decision_reasons_consistent",
        ),
        CheckConstraint("jsonb_typeof(scope) = 'object'", name="scope_object"),
        CheckConstraint("jsonb_typeof(metrics) = 'object'", name="metrics_object"),
        CheckConstraint(
            "jsonb_typeof(risk_summary) = 'object'", name="risk_summary_object"
        ),
        CheckConstraint(
            "jsonb_typeof(paired_changes) = 'object'", name="paired_changes_object"
        ),
        CheckConstraint(
            "jsonb_typeof(judge_calibration) = 'object'",
            name="judge_calibration_object",
        ),
        CheckConstraint(
            "(report_version = '0.1' AND version_snapshot IS NULL "
            "AND baseline_version_snapshot IS NULL "
            "AND resource_statistics IS NULL) OR "
            "(report_version = '0.2' "
            "AND jsonb_typeof(version_snapshot) = 'object' "
            "AND ((comparison_id IS NULL AND baseline_version_snapshot IS NULL) "
            "OR (comparison_id IS NOT NULL "
            "AND jsonb_typeof(baseline_version_snapshot) = 'object')) "
            "AND jsonb_typeof(resource_statistics) = 'object')",
            name="versioned_report_extensions_consistent",
        ),
        CheckConstraint(
            "jsonb_typeof(methodology) = 'object'", name="methodology_object"
        ),
        CheckConstraint(
            "jsonb_typeof(limitations) = 'array'", name="limitations_array"
        ),
        CheckConstraint(
            "jsonb_typeof(artifact_hashes) = 'object' "
            "AND artifact_hashes <> '{}'::jsonb",
            name="artifact_hashes_object",
        ),
        CheckConstraint("checksum ~ '^[0-9a-f]{64}$'", name="checksum_format"),
        CheckConstraint(
            "char_length(trim(report_version)) > 0", name="report_version_nonempty"
        ),
        CheckConstraint(
            "json_artifact_id <> html_artifact_id "
            "AND (csv_artifact_id IS NULL OR (csv_artifact_id <> json_artifact_id "
            "AND csv_artifact_id <> html_artifact_id))",
            name="artifact_ids_distinct",
        ),
    )


class SampleReportPublication(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """Append-only trust root for the stable built-in public sample route.

    Rows are created only by the internal publication service after it validates
    the complete synthetic Faulty -> Good comparison chain.  No public API owns
    this table.
    """

    __tablename__ = "sample_report_publications"

    workspace_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("workspaces.id", ondelete="RESTRICT"), nullable=False, index=True
    )
    report_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("reports.id", ondelete="RESTRICT"), nullable=False, unique=True
    )
    comparison_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("comparisons.id", ondelete="RESTRICT"), nullable=False, index=True
    )
    baseline_run_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("evaluation_runs.id", ondelete="RESTRICT"), nullable=False, index=True
    )
    candidate_run_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("evaluation_runs.id", ondelete="RESTRICT"), nullable=False, index=True
    )
    manifest: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    manifest_sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    published_by: Mapped[str] = mapped_column(String(200), nullable=False)
    published_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now(), index=True
    )

    __table_args__ = (
        CheckConstraint(
            "jsonb_typeof(manifest) = 'object' "
            "AND manifest <> '{}'::jsonb "
            "AND manifest->>'schema_version' = "
            "'agentproof.sample-report-publication.v1'",
            name="manifest_contract",
        ),
        CheckConstraint(
            "manifest_sha256 ~ '^[0-9a-f]{64}$'", name="manifest_sha256_format"
        ),
        CheckConstraint(
            "char_length(trim(published_by)) > 0", name="published_by_nonempty"
        ),
    )


class ReportShare(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """Revocable report share; only a SHA-256 token digest is persisted."""

    __tablename__ = "report_shares"

    workspace_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("workspaces.id", ondelete="RESTRICT"), nullable=False, index=True
    )
    report_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("reports.id", ondelete="RESTRICT"), nullable=False, index=True
    )
    token_sha256: Mapped[str] = mapped_column(String(64), nullable=False, unique=True)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_by: Mapped[str] = mapped_column(String(200), nullable=False)
    created_request_id: Mapped[str | None] = mapped_column(String(200), index=True)
    revoked_by: Mapped[str | None] = mapped_column(String(200))
    revoke_reason: Mapped[str | None] = mapped_column(Text)
    last_accessed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    access_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    audit_metadata: Mapped[dict[str, Any]] = mapped_column(
        "metadata", JSONB, nullable=False, default=dict
    )

    __table_args__ = (
        CheckConstraint(
            "token_sha256 ~ '^[0-9a-f]{64}$'", name="token_sha256_format"
        ),
        CheckConstraint("expires_at > created_at", name="expiry_after_creation"),
        CheckConstraint(
            "(revoked_at IS NULL AND revoked_by IS NULL AND revoke_reason IS NULL) "
            "OR (revoked_at IS NOT NULL AND revoked_at >= created_at "
            "AND char_length(trim(revoked_by)) > 0 "
            "AND char_length(trim(revoke_reason)) > 0)",
            name="revocation_metadata_consistent",
        ),
        CheckConstraint(
            "char_length(trim(created_by)) > 0", name="created_by_nonempty"
        ),
        CheckConstraint("access_count >= 0", name="access_count_nonnegative"),
        CheckConstraint(
            "jsonb_typeof(metadata) = 'object'", name="metadata_object"
        ),
        Index("ix_report_shares_expires_at", "expires_at"),
    )


class SourceAudit(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    __tablename__ = "source_audits"

    workspace_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("workspaces.id", ondelete="RESTRICT"), nullable=False, index=True)
    project_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("projects.id", ondelete="RESTRICT"), nullable=False, index=True)
    snapshot_artifact_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("artifacts.id", ondelete="RESTRICT"), nullable=False)
    archive_sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    status: Mapped[str] = mapped_column(String(24), nullable=False, default="QUEUED")
    consent_version: Mapped[str] = mapped_column(String(40), nullable=False)
    consent_actor: Mapped[str] = mapped_column(String(200), nullable=False)
    evaluator_descriptor: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    limits: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    completed_rounds: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    budget_reserved_units: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    reviewed_chunks: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    total_chunks: Mapped[int] = mapped_column(Integer, nullable=False)
    deadline_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    checkpoint_artifact_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("artifacts.id", ondelete="RESTRICT"))
    report_artifact_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("artifacts.id", ondelete="RESTRICT"))
    stop_reason: Mapped[str | None] = mapped_column(String(80))

    __table_args__ = (
        CheckConstraint("status IN ('QUEUED','READING','REVIEWING','REPORTING','COMPLETED','CANCELLED','FAILED')", name="status_allowed"),
        CheckConstraint("completed_rounds >= 0 AND budget_reserved_units >= 0 AND reviewed_chunks >= 0 AND reviewed_chunks <= total_chunks", name="progress_valid"),
        CheckConstraint("status <> 'COMPLETED' OR report_artifact_id IS NOT NULL", name="completed_report_required"),
    )


class SourceAuditRound(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """Append-only call receipt events: reservation then optional completion."""

    __tablename__ = "source_audit_rounds"

    audit_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("source_audits.id", ondelete="RESTRICT"), nullable=False, index=True)
    round_no: Mapped[int] = mapped_column(Integer, nullable=False)
    event_kind: Mapped[str] = mapped_column(String(16), nullable=False)
    phase: Mapped[str] = mapped_column(String(16), nullable=False)
    request_sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    evidence_ids: Mapped[list[Any]] = mapped_column(JSONB, nullable=False)
    reserved_units: Mapped[int] = mapped_column(Integer, nullable=False)
    result_artifact_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("artifacts.id", ondelete="RESTRICT"))

    __table_args__ = (
        UniqueConstraint("audit_id", "round_no", "event_kind", name="uq_source_audit_round_event"),
        CheckConstraint("round_no >= 1 AND reserved_units > 0", name="limits_valid"),
        CheckConstraint("phase IN ('reading','reviewing')", name="phase_allowed"),
        CheckConstraint("(event_kind = 'reserved' AND result_artifact_id IS NULL) OR (event_kind = 'completed' AND result_artifact_id IS NOT NULL)", name="event_valid"),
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
            "kind IN ('normalize_spec','generate_cases','execute_case','run_checkers','run_judge','diagnose_case','aggregate_run','compare_versions','render_report','audit_source')",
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
