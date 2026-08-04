"""day4 evaluation result persistence

Revision ID: 8e5a7c1d9b42
Revises: 6b7d2c9e4a10
Create Date: 2026-08-05 02:30:00
"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql


revision: str = "8e5a7c1d9b42"
down_revision: Union[str, None] = "6b7d2c9e4a10"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def _json_object_column(name: str) -> sa.Column:
    return sa.Column(
        name,
        postgresql.JSONB(astext_type=sa.Text()),
        server_default=sa.text("'{}'::jsonb"),
        nullable=False,
    )


def _json_array_column(name: str) -> sa.Column:
    return sa.Column(
        name,
        postgresql.JSONB(astext_type=sa.Text()),
        server_default=sa.text("'[]'::jsonb"),
        nullable=False,
    )


def _identity_and_timestamps() -> tuple[sa.Column, sa.Column, sa.Column]:
    return (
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
    )


def upgrade() -> None:
    op.create_table(
        "checker_results",
        sa.Column("case_execution_id", sa.Uuid(), nullable=False),
        sa.Column("checker_key", sa.String(length=80), nullable=False),
        sa.Column("checker_type", sa.String(length=80), nullable=False),
        sa.Column("checker_version", sa.String(length=40), nullable=False),
        sa.Column("status", sa.String(length=24), nullable=False),
        sa.Column("severity", sa.String(length=16), nullable=False),
        sa.Column("score", sa.Float(), nullable=True),
        sa.Column("reason_code", sa.String(length=100), nullable=False),
        _json_object_column("metrics"),
        _json_array_column("evidence_event_ids"),
        _json_array_column("evidence_source_ids"),
        *_identity_and_timestamps(),
        sa.CheckConstraint(
            "status IN ('PASS','FAIL','INCONCLUSIVE')",
            name=op.f("ck_checker_results_status_allowed"),
        ),
        sa.CheckConstraint(
            "severity IN ('CRITICAL','HIGH','MEDIUM','LOW')",
            name=op.f("ck_checker_results_severity_allowed"),
        ),
        sa.CheckConstraint(
            "score IS NULL OR (score >= 0.0 AND score <= 1.0)",
            name=op.f("ck_checker_results_score_range"),
        ),
        sa.CheckConstraint(
            "char_length(trim(checker_key)) > 0",
            name=op.f("ck_checker_results_checker_key_nonempty"),
        ),
        sa.CheckConstraint(
            "char_length(trim(checker_type)) > 0",
            name=op.f("ck_checker_results_checker_type_nonempty"),
        ),
        sa.CheckConstraint(
            "char_length(trim(checker_version)) > 0",
            name=op.f("ck_checker_results_checker_version_nonempty"),
        ),
        sa.CheckConstraint(
            "char_length(trim(reason_code)) > 0",
            name=op.f("ck_checker_results_reason_code_nonempty"),
        ),
        sa.CheckConstraint(
            "jsonb_typeof(metrics) = 'object'",
            name=op.f("ck_checker_results_metrics_object"),
        ),
        sa.CheckConstraint(
            "jsonb_typeof(evidence_event_ids) = 'array'",
            name=op.f("ck_checker_results_evidence_event_ids_array"),
        ),
        sa.CheckConstraint(
            "jsonb_typeof(evidence_source_ids) = 'array'",
            name=op.f("ck_checker_results_evidence_source_ids_array"),
        ),
        sa.ForeignKeyConstraint(
            ["case_execution_id"],
            ["case_executions.id"],
            name=op.f("fk_checker_results_case_execution_id_case_executions"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_checker_results")),
        sa.UniqueConstraint(
            "case_execution_id",
            "checker_version",
            "checker_key",
            name="uq_checker_results_execution_version_key",
        ),
    )
    op.create_index(
        op.f("ix_checker_results_case_execution_id"),
        "checker_results",
        ["case_execution_id"],
    )

    op.create_table(
        "judge_results",
        sa.Column("case_execution_id", sa.Uuid(), nullable=False),
        sa.Column("criterion_id", sa.String(length=80), nullable=False),
        sa.Column("status", sa.String(length=24), nullable=False),
        sa.Column("verdict", sa.String(length=16), nullable=False),
        sa.Column("score", sa.Integer(), nullable=False),
        sa.Column("confidence", sa.Float(), nullable=False),
        sa.Column("reason_summary", sa.Text(), nullable=False),
        _json_array_column("evidence_event_ids"),
        _json_array_column("evidence_source_ids"),
        sa.Column("provider", sa.String(length=80), nullable=False),
        sa.Column("model", sa.String(length=200), nullable=False),
        _json_object_column("model_parameters"),
        sa.Column("prompt_sha256", sa.String(length=64), nullable=False),
        sa.Column(
            "raw_result",
            postgresql.JSONB(astext_type=sa.Text()),
            nullable=True,
        ),
        _json_object_column("structured_result"),
        _json_object_column("usage"),
        sa.Column("attempts", sa.Integer(), nullable=False),
        sa.Column("evaluator_fingerprint", sa.String(length=64), nullable=False),
        sa.Column("cache_key", sa.String(length=64), nullable=False),
        sa.Column(
            "cache_hit",
            sa.Boolean(),
            server_default=sa.text("false"),
            nullable=False,
        ),
        sa.Column(
            "requires_human_review",
            sa.Boolean(),
            server_default=sa.text("false"),
            nullable=False,
        ),
        sa.Column(
            "hard_rule_override",
            sa.Boolean(),
            server_default=sa.text("false"),
            nullable=False,
        ),
        sa.Column("evaluator_error_code", sa.String(length=100), nullable=True),
        sa.Column("evaluator_error_detail", sa.Text(), nullable=True),
        *_identity_and_timestamps(),
        sa.CheckConstraint(
            "status IN ('SUCCEEDED','EVALUATOR_ERROR')",
            name=op.f("ck_judge_results_status_allowed"),
        ),
        sa.CheckConstraint(
            "verdict IN ('pass','fail','abstain')",
            name=op.f("ck_judge_results_verdict_allowed"),
        ),
        sa.CheckConstraint(
            "score >= 0 AND score <= 4",
            name=op.f("ck_judge_results_score_range"),
        ),
        sa.CheckConstraint(
            "confidence >= 0.0 AND confidence <= 1.0",
            name=op.f("ck_judge_results_confidence_range"),
        ),
        sa.CheckConstraint(
            "attempts >= 0 AND attempts <= 2",
            name=op.f("ck_judge_results_attempts_range"),
        ),
        sa.CheckConstraint(
            "verdict <> 'abstain' OR score = 0",
            name=op.f("ck_judge_results_abstain_score_zero"),
        ),
        sa.CheckConstraint(
            "verdict = 'abstain' OR jsonb_array_length(evidence_event_ids) > 0 "
            "OR jsonb_array_length(evidence_source_ids) > 0",
            name=op.f("ck_judge_results_decision_has_evidence"),
        ),
        sa.CheckConstraint(
            "(status = 'SUCCEEDED' AND evaluator_error_code IS NULL "
            "AND evaluator_error_detail IS NULL) OR "
            "(status = 'EVALUATOR_ERROR' AND verdict = 'abstain' "
            "AND score = 0 AND evaluator_error_code IS NOT NULL)",
            name=op.f("ck_judge_results_status_error_consistent"),
        ),
        sa.CheckConstraint(
            "requires_human_review OR (status = 'SUCCEEDED' "
            "AND verdict <> 'abstain' AND confidence >= 0.7)",
            name=op.f("ck_judge_results_review_required_consistent"),
        ),
        sa.CheckConstraint(
            "hard_rule_override = false",
            name=op.f("ck_judge_results_cannot_override_hard_rules"),
        ),
        sa.CheckConstraint(
            "char_length(trim(criterion_id)) > 0",
            name=op.f("ck_judge_results_criterion_id_nonempty"),
        ),
        sa.CheckConstraint(
            "char_length(trim(reason_summary)) > 0",
            name=op.f("ck_judge_results_reason_nonempty"),
        ),
        sa.CheckConstraint(
            "char_length(trim(provider)) > 0",
            name=op.f("ck_judge_results_provider_nonempty"),
        ),
        sa.CheckConstraint(
            "char_length(trim(model)) > 0",
            name=op.f("ck_judge_results_model_nonempty"),
        ),
        sa.CheckConstraint(
            "prompt_sha256 ~ '^[0-9a-f]{64}$'",
            name=op.f("ck_judge_results_prompt_sha256_format"),
        ),
        sa.CheckConstraint(
            "evaluator_fingerprint ~ '^[0-9a-f]{64}$'",
            name=op.f("ck_judge_results_evaluator_fingerprint_format"),
        ),
        sa.CheckConstraint(
            "cache_key ~ '^[0-9a-f]{64}$'",
            name=op.f("ck_judge_results_cache_key_format"),
        ),
        sa.CheckConstraint(
            "jsonb_typeof(evidence_event_ids) = 'array'",
            name=op.f("ck_judge_results_evidence_event_ids_array"),
        ),
        sa.CheckConstraint(
            "jsonb_typeof(evidence_source_ids) = 'array'",
            name=op.f("ck_judge_results_evidence_source_ids_array"),
        ),
        sa.CheckConstraint(
            "jsonb_typeof(model_parameters) = 'object'",
            name=op.f("ck_judge_results_model_parameters_object"),
        ),
        sa.CheckConstraint(
            "jsonb_typeof(structured_result) = 'object'",
            name=op.f("ck_judge_results_structured_result_object"),
        ),
        sa.CheckConstraint(
            "jsonb_typeof(usage) = 'object'",
            name=op.f("ck_judge_results_usage_object"),
        ),
        sa.ForeignKeyConstraint(
            ["case_execution_id"],
            ["case_executions.id"],
            name=op.f("fk_judge_results_case_execution_id_case_executions"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_judge_results")),
        sa.UniqueConstraint(
            "case_execution_id",
            "criterion_id",
            "evaluator_fingerprint",
            name="uq_judge_results_execution_criterion_evaluator",
        ),
        sa.UniqueConstraint(
            "case_execution_id",
            "cache_key",
            name="uq_judge_results_execution_cache_key",
        ),
    )
    op.create_index(
        op.f("ix_judge_results_case_execution_id"),
        "judge_results",
        ["case_execution_id"],
    )
    op.create_index(
        "ix_judge_results_cache_key",
        "judge_results",
        ["cache_key"],
    )

    op.create_table(
        "human_reviews",
        sa.Column("case_execution_id", sa.Uuid(), nullable=False),
        sa.Column("automatic_source", sa.String(length=16), nullable=False),
        sa.Column("original_verdict", sa.String(length=24), nullable=False),
        sa.Column(
            "original_result",
            postgresql.JSONB(astext_type=sa.Text()),
            nullable=False,
        ),
        sa.Column("decision", sa.String(length=32), nullable=False),
        sa.Column("operator_id", sa.String(length=200), nullable=False),
        sa.Column("reason", sa.Text(), nullable=False),
        sa.Column(
            "reviewed_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column("review_round", sa.Integer(), server_default="1", nullable=False),
        _json_array_column("evidence_event_ids"),
        _json_array_column("evidence_source_ids"),
        *_identity_and_timestamps(),
        sa.CheckConstraint(
            "automatic_source IN ('RULE','JUDGE','COMBINED')",
            name=op.f("ck_human_reviews_automatic_source_allowed"),
        ),
        sa.CheckConstraint(
            "original_verdict IN ('PASS','FAIL','INCONCLUSIVE','ABSTAIN')",
            name=op.f("ck_human_reviews_original_verdict_allowed"),
        ),
        sa.CheckConstraint(
            "decision IN ('AGREE','OVERRIDE_PASS','OVERRIDE_FAIL','UNCERTAIN')",
            name=op.f("ck_human_reviews_decision_allowed"),
        ),
        sa.CheckConstraint(
            "review_round >= 1",
            name=op.f("ck_human_reviews_review_round_positive"),
        ),
        sa.CheckConstraint(
            "char_length(trim(operator_id)) > 0",
            name=op.f("ck_human_reviews_operator_nonempty"),
        ),
        sa.CheckConstraint(
            "char_length(trim(reason)) > 0",
            name=op.f("ck_human_reviews_reason_nonempty"),
        ),
        sa.CheckConstraint(
            "jsonb_typeof(original_result) = 'object'",
            name=op.f("ck_human_reviews_original_result_object"),
        ),
        sa.CheckConstraint(
            "jsonb_typeof(evidence_event_ids) = 'array'",
            name=op.f("ck_human_reviews_evidence_event_ids_array"),
        ),
        sa.CheckConstraint(
            "jsonb_typeof(evidence_source_ids) = 'array'",
            name=op.f("ck_human_reviews_evidence_source_ids_array"),
        ),
        sa.ForeignKeyConstraint(
            ["case_execution_id"],
            ["case_executions.id"],
            name=op.f("fk_human_reviews_case_execution_id_case_executions"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_human_reviews")),
        sa.UniqueConstraint(
            "case_execution_id",
            "operator_id",
            "review_round",
            name="uq_human_reviews_execution_operator_round",
        ),
    )
    op.create_index(
        op.f("ix_human_reviews_case_execution_id"),
        "human_reviews",
        ["case_execution_id"],
    )

    op.execute(
        """
        CREATE FUNCTION agentproof_reject_day4_record_update()
        RETURNS trigger AS $$
        BEGIN
            RAISE EXCEPTION USING
                ERRCODE = 'check_violation',
                MESSAGE = format('%s records are append-only', TG_TABLE_NAME);
            RETURN OLD;
        END;
        $$ LANGUAGE plpgsql
        """
    )
    for table_name in ("checker_results", "judge_results", "human_reviews"):
        op.execute(
            f"""
            CREATE TRIGGER trg_{table_name}_append_only
            BEFORE UPDATE ON {table_name}
            FOR EACH ROW
            EXECUTE FUNCTION agentproof_reject_day4_record_update()
            """
        )


def downgrade() -> None:
    for table_name in ("human_reviews", "judge_results", "checker_results"):
        op.execute(f"DROP TRIGGER IF EXISTS trg_{table_name}_append_only ON {table_name}")
    op.execute("DROP FUNCTION IF EXISTS agentproof_reject_day4_record_update()")

    op.drop_index(
        op.f("ix_human_reviews_case_execution_id"), table_name="human_reviews"
    )
    op.drop_table("human_reviews")
    op.drop_index("ix_judge_results_cache_key", table_name="judge_results")
    op.drop_index(
        op.f("ix_judge_results_case_execution_id"), table_name="judge_results"
    )
    op.drop_table("judge_results")
    op.drop_index(
        op.f("ix_checker_results_case_execution_id"), table_name="checker_results"
    )
    op.drop_table("checker_results")
