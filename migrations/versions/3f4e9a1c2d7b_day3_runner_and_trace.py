"""day3 runner and trace

Revision ID: 3f4e9a1c2d7b
Revises: 18ba20a1083f
Create Date: 2026-08-05 00:45:00
"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql


revision: str = "3f4e9a1c2d7b"
down_revision: Union[str, None] = "18ba20a1083f"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column(
        "target_versions",
        sa.Column("state", sa.String(length=32), server_default="DRAFT", nullable=False),
    )
    op.add_column(
        "target_versions",
        sa.Column(
            "last_validation",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'{}'::jsonb"),
            nullable=False,
        ),
    )
    op.add_column(
        "target_versions",
        sa.Column("validated_at", sa.DateTime(timezone=True), nullable=True),
    )
    # All pre-Day-3 TargetVersions are the bundled, fully synthetic Demo.
    # Preserve Day-1 Run compatibility while new versions must validate.
    op.execute(
        """
        UPDATE target_versions
        SET state = 'READY',
            last_validation = '{"migrated_bundled_demo": true}'::jsonb,
            validated_at = created_at
        """
    )
    op.create_check_constraint(
        op.f("ck_target_versions_state_allowed"),
        "target_versions",
        "state IN ('DRAFT','VALIDATING','READY','VALIDATION_FAILED')",
    )
    op.alter_column("target_versions", "state", server_default=None)
    op.alter_column("target_versions", "last_validation", server_default=None)

    op.create_table(
        "case_executions",
        sa.Column("run_id", sa.Uuid(), nullable=False),
        sa.Column("test_case_id", sa.Uuid(), nullable=False),
        sa.Column("processing_state", sa.String(length=32), nullable=False),
        sa.Column("outcome", sa.String(length=32), nullable=True),
        sa.Column(
            "canonical_result",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'{}'::jsonb"),
            nullable=False,
        ),
        sa.Column("final_text", sa.Text(), nullable=True),
        sa.Column(
            "structured_output", postgresql.JSONB(astext_type=sa.Text()), nullable=True
        ),
        sa.Column(
            "tool_calls",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'[]'::jsonb"),
            nullable=False,
        ),
        sa.Column(
            "retrieved_documents",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'[]'::jsonb"),
            nullable=False,
        ),
        sa.Column("raw_response_artifact_id", sa.Uuid(), nullable=True),
        sa.Column("trace_id", sa.Uuid(), nullable=True),
        sa.Column("external_trace_id", sa.String(length=200), nullable=True),
        sa.Column("latency_ms", sa.Integer(), nullable=True),
        sa.Column(
            "usage",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'{}'::jsonb"),
            nullable=False,
        ),
        sa.Column("http_status", sa.Integer(), nullable=True),
        sa.Column("delivery_status", sa.String(length=32), nullable=False),
        sa.Column("error_code", sa.String(length=100), nullable=True),
        sa.Column("error_detail", sa.Text(), nullable=True),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("captured_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint(
            "processing_state IN ('PENDING','DISPATCHING','RUNNING','CAPTURED','EVALUATING','TERMINAL')",
            name=op.f("ck_case_executions_processing_state_allowed"),
        ),
        sa.CheckConstraint(
            "outcome IS NULL OR outcome IN ('PASS','FAIL','TARGET_ERROR','TARGET_TIMEOUT','EVALUATOR_ERROR','AMBIGUOUS_DELIVERY','INCONCLUSIVE_TRACE','INVALID_CASE','SKIPPED','CANCELLED')",
            name=op.f("ck_case_executions_outcome_allowed"),
        ),
        sa.CheckConstraint(
            "(processing_state = 'TERMINAL') = (outcome IS NOT NULL)",
            name=op.f("ck_case_executions_terminal_outcome_consistent"),
        ),
        sa.CheckConstraint(
            "delivery_status IN ('NOT_SENT','DELIVERED','FAILED_BEFORE_SEND','AMBIGUOUS','REPLAYED')",
            name=op.f("ck_case_executions_delivery_status_allowed"),
        ),
        sa.CheckConstraint(
            "latency_ms IS NULL OR latency_ms >= 0",
            name=op.f("ck_case_executions_latency_nonnegative"),
        ),
        sa.ForeignKeyConstraint(
            ["run_id"],
            ["evaluation_runs.id"],
            name=op.f("fk_case_executions_run_id_evaluation_runs"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["test_case_id"],
            ["test_cases.id"],
            name=op.f("fk_case_executions_test_case_id_test_cases"),
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["raw_response_artifact_id"],
            ["artifacts.id"],
            name=op.f("fk_case_executions_raw_response_artifact_id_artifacts"),
            ondelete="RESTRICT",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_case_executions")),
        sa.UniqueConstraint("run_id", "test_case_id", name="uq_case_executions_run_case"),
    )
    op.create_index(op.f("ix_case_executions_run_id"), "case_executions", ["run_id"])
    op.create_index(
        op.f("ix_case_executions_test_case_id"), "case_executions", ["test_case_id"]
    )
    op.create_index(op.f("ix_case_executions_trace_id"), "case_executions", ["trace_id"])
    op.execute(
        """
        INSERT INTO case_executions (
            id, run_id, test_case_id, processing_state, outcome,
            canonical_result, tool_calls, retrieved_documents, usage,
            delivery_status, created_at, updated_at
        )
        SELECT
            md5(job.id::text || '-case-execution')::uuid,
            job.run_id,
            (job.payload_json ->> 'test_case_id')::uuid,
            'PENDING',
            NULL,
            '{}'::jsonb,
            '[]'::jsonb,
            '[]'::jsonb,
            '{}'::jsonb,
            'NOT_SENT',
            job.created_at,
            job.updated_at
        FROM jobs AS job
        WHERE job.kind = 'execute_case'
          AND job.run_id IS NOT NULL
          AND job.payload_json ? 'test_case_id'
        ON CONFLICT (run_id, test_case_id) DO NOTHING
        """
    )
    op.execute(
        """
        UPDATE jobs AS job
        SET payload_json = jsonb_set(
            jsonb_set(
                job.payload_json,
                '{case_execution_id}',
                to_jsonb(execution.id::text),
                true
            ),
            '{stage_version}',
            to_jsonb('execute_case-day3-v1'::text),
            true
        )
        FROM case_executions AS execution
        WHERE job.kind = 'execute_case'
          AND job.run_id = execution.run_id
          AND (job.payload_json ->> 'test_case_id')::uuid = execution.test_case_id
        """
    )

    op.create_table(
        "execution_attempts",
        sa.Column("case_execution_id", sa.Uuid(), nullable=False),
        sa.Column("attempt_no", sa.Integer(), nullable=False),
        sa.Column("request_artifact_id", sa.Uuid(), nullable=True),
        sa.Column("response_artifact_id", sa.Uuid(), nullable=True),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("finished_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("http_status", sa.Integer(), nullable=True),
        sa.Column("delivery_status", sa.String(length=32), nullable=False),
        sa.Column("latency_ms", sa.Integer(), nullable=True),
        sa.Column(
            "usage",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'{}'::jsonb"),
            nullable=False,
        ),
        sa.Column("error_code", sa.String(length=100), nullable=True),
        sa.Column("error_detail", sa.Text(), nullable=True),
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint(
            "attempt_no >= 1", name=op.f("ck_execution_attempts_attempt_no_positive")
        ),
        sa.CheckConstraint(
            "delivery_status IN ('NOT_SENT','DELIVERED','FAILED_BEFORE_SEND','AMBIGUOUS','REPLAYED')",
            name=op.f("ck_execution_attempts_delivery_status_allowed"),
        ),
        sa.CheckConstraint(
            "latency_ms IS NULL OR latency_ms >= 0",
            name=op.f("ck_execution_attempts_latency_nonnegative"),
        ),
        sa.ForeignKeyConstraint(
            ["case_execution_id"],
            ["case_executions.id"],
            name=op.f("fk_execution_attempts_case_execution_id_case_executions"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["request_artifact_id"],
            ["artifacts.id"],
            name=op.f("fk_execution_attempts_request_artifact_id_artifacts"),
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["response_artifact_id"],
            ["artifacts.id"],
            name=op.f("fk_execution_attempts_response_artifact_id_artifacts"),
            ondelete="RESTRICT",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_execution_attempts")),
        sa.UniqueConstraint(
            "case_execution_id", "attempt_no", name="uq_execution_attempts_case_attempt"
        ),
    )
    op.create_index(
        op.f("ix_execution_attempts_case_execution_id"),
        "execution_attempts",
        ["case_execution_id"],
    )

    op.create_table(
        "trace_events",
        sa.Column("case_execution_id", sa.Uuid(), nullable=False),
        sa.Column("event_id", sa.Uuid(), nullable=False),
        sa.Column("trace_id", sa.Uuid(), nullable=False),
        sa.Column("span_id", sa.String(length=32), nullable=False),
        sa.Column("parent_span_id", sa.String(length=32), nullable=True),
        sa.Column("seq", sa.Integer(), nullable=False),
        sa.Column("timestamp", sa.DateTime(timezone=True), nullable=False),
        sa.Column("event_type", sa.String(length=50), nullable=False),
        sa.Column("operation", sa.String(length=100), nullable=False),
        sa.Column("name", sa.String(length=200), nullable=False),
        sa.Column("status", sa.String(length=32), nullable=False),
        sa.Column(
            "payload", postgresql.JSONB(astext_type=sa.Text()), nullable=False
        ),
        sa.Column("payload_sha256", sa.String(length=64), nullable=False),
        sa.Column("payload_artifact_id", sa.Uuid(), nullable=True),
        sa.Column("state_before_hash", sa.String(length=64), nullable=True),
        sa.Column("state_after_hash", sa.String(length=64), nullable=True),
        sa.Column("approval_id", sa.String(length=200), nullable=True),
        sa.Column(
            "evidence_refs",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'[]'::jsonb"),
            nullable=False,
        ),
        sa.Column("redaction_applied", sa.Boolean(), nullable=False),
        sa.Column("external_correlation_id", sa.String(length=200), nullable=True),
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint("seq >= 1", name=op.f("ck_trace_events_seq_positive")),
        sa.CheckConstraint(
            "event_type IN ('case.input','target.request','target.response','retrieval.result','tool.request','tool.response','approval.request','approval.result','state.write','model.output','final.answer','checker.result','judge.result','diagnosis.result','error')",
            name=op.f("ck_trace_events_event_type_allowed"),
        ),
        sa.ForeignKeyConstraint(
            ["case_execution_id"],
            ["case_executions.id"],
            name=op.f("fk_trace_events_case_execution_id_case_executions"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["payload_artifact_id"],
            ["artifacts.id"],
            name=op.f("fk_trace_events_payload_artifact_id_artifacts"),
            ondelete="RESTRICT",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_trace_events")),
        sa.UniqueConstraint(
            "case_execution_id", "event_id", name="uq_trace_events_execution_event"
        ),
        sa.UniqueConstraint(
            "case_execution_id",
            "trace_id",
            "seq",
            name="uq_trace_events_execution_trace_seq",
        ),
    )
    op.create_index(
        op.f("ix_trace_events_case_execution_id"), "trace_events", ["case_execution_id"]
    )
    op.create_index(op.f("ix_trace_events_trace_id"), "trace_events", ["trace_id"])

    op.create_table(
        "run_events",
        sa.Column("run_id", sa.Uuid(), nullable=False),
        sa.Column("event_no", sa.Integer(), nullable=False),
        sa.Column("event_type", sa.String(length=100), nullable=False),
        sa.Column("data", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint("event_no >= 1", name=op.f("ck_run_events_event_no_positive")),
        sa.ForeignKeyConstraint(
            ["run_id"],
            ["evaluation_runs.id"],
            name=op.f("fk_run_events_run_id_evaluation_runs"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_run_events")),
        sa.UniqueConstraint("run_id", "event_no", name="uq_run_events_run_event_no"),
    )
    op.create_index(op.f("ix_run_events_run_id"), "run_events", ["run_id"])
    op.execute(
        """
        INSERT INTO run_events (
            id, run_id, event_no, event_type, data, created_at, updated_at
        )
        SELECT
            md5(run.id::text || '-day3-migration-event')::uuid,
            run.id,
            1,
            'run.migrated',
            jsonb_build_object('state', run.state, 'source', 'day3-migration'),
            run.created_at,
            run.updated_at
        FROM evaluation_runs AS run
        ON CONFLICT (run_id, event_no) DO NOTHING
        """
    )


def downgrade() -> None:
    op.drop_index(op.f("ix_run_events_run_id"), table_name="run_events")
    op.drop_table("run_events")
    op.drop_index(op.f("ix_trace_events_trace_id"), table_name="trace_events")
    op.drop_index(op.f("ix_trace_events_case_execution_id"), table_name="trace_events")
    op.drop_table("trace_events")
    op.drop_index(
        op.f("ix_execution_attempts_case_execution_id"), table_name="execution_attempts"
    )
    op.drop_table("execution_attempts")
    op.drop_index(op.f("ix_case_executions_trace_id"), table_name="case_executions")
    op.drop_index(op.f("ix_case_executions_test_case_id"), table_name="case_executions")
    op.drop_index(op.f("ix_case_executions_run_id"), table_name="case_executions")
    op.drop_table("case_executions")
    op.drop_constraint(
        op.f("ck_target_versions_state_allowed"), "target_versions", type_="check"
    )
    op.drop_column("target_versions", "validated_at")
    op.drop_column("target_versions", "last_validation")
    op.drop_column("target_versions", "state")
