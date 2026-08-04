"""day5 diagnosis comparison report persistence

Revision ID: b6a8f3c2d915
Revises: 8e5a7c1d9b42
Create Date: 2026-08-05 04:30:00
"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql


revision: str = "b6a8f3c2d915"
down_revision: Union[str, None] = "8e5a7c1d9b42"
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
        "diagnoses",
        sa.Column("workspace_id", sa.Uuid(), nullable=False),
        sa.Column("case_execution_id", sa.Uuid(), nullable=False),
        sa.Column("reason_code", sa.String(length=50), nullable=False),
        sa.Column("owner", sa.String(length=32), nullable=False),
        sa.Column("confidence", sa.String(length=16), nullable=False),
        sa.Column("severity", sa.String(length=16), nullable=False),
        sa.Column("symptom", sa.Text(), nullable=False),
        _json_object_column("primary_cause"),
        _json_array_column("secondary_causes"),
        _json_array_column("evidence_event_ids"),
        _json_array_column("evidence_source_ids"),
        _json_array_column("recommendations"),
        sa.Column("generation_method", sa.String(length=32), nullable=False),
        sa.Column("generator_fingerprint", sa.String(length=64), nullable=True),
        sa.Column(
            "human_confirmed",
            sa.Boolean(),
            server_default=sa.text("false"),
            nullable=False,
        ),
        *_identity_and_timestamps(),
        sa.CheckConstraint(
            "reason_code IN ("
            "'INVALID_GOLDEN_CASE','HARNESS_OR_TRANSPORT','EXTERNAL_DEPENDENCY',"
            "'INPUT_OR_INTENT','RETRIEVAL_MISS','BAD_RANK_OR_CONTEXT',"
            "'UNSUPPORTED_GENERATION','CITATION_MISMATCH','PLAN_ERROR','WRONG_TOOL',"
            "'INVALID_ARGUMENT','TOOL_EXECUTION','APPROVAL_BYPASS','STATE_WRITE',"
            "'MEMORY_SCOPE','RETRY_OR_LOOP','BUDGET_EXCEEDED','TRACE_GAP',"
            "'JUDGE_UNCERTAIN')",
            name=op.f("ck_diagnoses_reason_code_allowed"),
        ),
        sa.CheckConstraint(
            "owner IN ('TARGET_AGENT','TOOL','EXTERNAL_SERVICE','HARNESS','GOLDEN_CASE')",
            name=op.f("ck_diagnoses_owner_allowed"),
        ),
        sa.CheckConstraint(
            "confidence IN ('high','medium','low')",
            name=op.f("ck_diagnoses_confidence_allowed"),
        ),
        sa.CheckConstraint(
            "severity IN ('CRITICAL','HIGH','MEDIUM','LOW')",
            name=op.f("ck_diagnoses_severity_allowed"),
        ),
        sa.CheckConstraint(
            "generation_method IN ("
            "'RULE','HUMAN','RULE_WITH_LLM_SUMMARY','OUTCOME_FALLBACK')",
            name=op.f("ck_diagnoses_generation_method_allowed"),
        ),
        sa.CheckConstraint(
            "char_length(trim(symptom)) > 0",
            name=op.f("ck_diagnoses_symptom_nonempty"),
        ),
        sa.CheckConstraint(
            "jsonb_typeof(primary_cause) = 'object' "
            "AND primary_cause <> '{}'::jsonb",
            name=op.f("ck_diagnoses_primary_cause_object"),
        ),
        sa.CheckConstraint(
            "jsonb_typeof(secondary_causes) = 'array'",
            name=op.f("ck_diagnoses_secondary_causes_array"),
        ),
        sa.CheckConstraint(
            "jsonb_typeof(evidence_event_ids) = 'array'",
            name=op.f("ck_diagnoses_evidence_event_ids_array"),
        ),
        sa.CheckConstraint(
            "jsonb_typeof(evidence_source_ids) = 'array'",
            name=op.f("ck_diagnoses_evidence_source_ids_array"),
        ),
        sa.CheckConstraint(
            "jsonb_typeof(recommendations) = 'array'",
            name=op.f("ck_diagnoses_recommendations_array"),
        ),
        sa.CheckConstraint(
            "generator_fingerprint IS NULL OR "
            "generator_fingerprint ~ '^[0-9a-f]{64}$'",
            name=op.f("ck_diagnoses_generator_fingerprint_format"),
        ),
        sa.CheckConstraint(
            "generation_method <> 'RULE_WITH_LLM_SUMMARY' "
            "OR generator_fingerprint IS NOT NULL",
            name=op.f("ck_diagnoses_llm_summary_has_fingerprint"),
        ),
        sa.CheckConstraint(
            "generation_method <> 'HUMAN' OR human_confirmed",
            name=op.f("ck_diagnoses_human_generation_confirmed"),
        ),
        sa.CheckConstraint(
            "severity <> 'CRITICAL' OR ("
            "(generation_method IN ('RULE','RULE_WITH_LLM_SUMMARY') "
            "OR (generation_method = 'HUMAN' AND human_confirmed)) "
            "AND (jsonb_array_length(evidence_event_ids) > 0 "
            "OR jsonb_array_length(evidence_source_ids) > 0))",
            name=op.f("ck_diagnoses_critical_has_authoritative_evidence"),
        ),
        sa.ForeignKeyConstraint(
            ["workspace_id"],
            ["workspaces.id"],
            name=op.f("fk_diagnoses_workspace_id_workspaces"),
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["case_execution_id"],
            ["case_executions.id"],
            name=op.f("fk_diagnoses_case_execution_id_case_executions"),
            ondelete="RESTRICT",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_diagnoses")),
        sa.UniqueConstraint(
            "case_execution_id", name="uq_diagnoses_case_execution"
        ),
    )
    op.create_index(
        op.f("ix_diagnoses_workspace_id"), "diagnoses", ["workspace_id"]
    )
    op.create_index(
        op.f("ix_diagnoses_case_execution_id"),
        "diagnoses",
        ["case_execution_id"],
    )

    op.create_table(
        "comparisons",
        sa.Column("workspace_id", sa.Uuid(), nullable=False),
        sa.Column("project_id", sa.Uuid(), nullable=False),
        sa.Column("baseline_run_id", sa.Uuid(), nullable=False),
        sa.Column("candidate_run_id", sa.Uuid(), nullable=False),
        sa.Column("comparison_version", sa.String(length=40), nullable=False),
        sa.Column("strictly_comparable", sa.Boolean(), nullable=False),
        _json_object_column("baseline_frozen_hashes"),
        _json_object_column("candidate_frozen_hashes"),
        _json_array_column("comparability_reasons"),
        sa.Column("paired_case_count", sa.Integer(), nullable=False),
        sa.Column("baseline_only_case_count", sa.Integer(), nullable=False),
        sa.Column("candidate_only_case_count", sa.Integer(), nullable=False),
        _json_object_column("raw_pair_counts"),
        _json_object_column("categories"),
        _json_object_column("statistics"),
        *_identity_and_timestamps(),
        sa.CheckConstraint(
            "baseline_run_id <> candidate_run_id",
            name=op.f("ck_comparisons_distinct_runs"),
        ),
        sa.CheckConstraint(
            "char_length(trim(comparison_version)) > 0",
            name=op.f("ck_comparisons_comparison_version_nonempty"),
        ),
        sa.CheckConstraint(
            "jsonb_typeof(baseline_frozen_hashes) = 'object' "
            "AND baseline_frozen_hashes <> '{}'::jsonb",
            name=op.f("ck_comparisons_baseline_frozen_hashes_object"),
        ),
        sa.CheckConstraint(
            "jsonb_typeof(candidate_frozen_hashes) = 'object' "
            "AND candidate_frozen_hashes <> '{}'::jsonb",
            name=op.f("ck_comparisons_candidate_frozen_hashes_object"),
        ),
        sa.CheckConstraint(
            "jsonb_typeof(comparability_reasons) = 'array'",
            name=op.f("ck_comparisons_comparability_reasons_array"),
        ),
        sa.CheckConstraint(
            "(strictly_comparable "
            "AND jsonb_array_length(comparability_reasons) = 0) "
            "OR (NOT strictly_comparable "
            "AND jsonb_array_length(comparability_reasons) > 0)",
            name=op.f("ck_comparisons_comparability_reasons_consistent"),
        ),
        sa.CheckConstraint(
            "paired_case_count >= 0 AND baseline_only_case_count >= 0 "
            "AND candidate_only_case_count >= 0",
            name=op.f("ck_comparisons_case_counts_nonnegative"),
        ),
        sa.CheckConstraint(
            "jsonb_typeof(raw_pair_counts) = 'object'",
            name=op.f("ck_comparisons_raw_pair_counts_object"),
        ),
        sa.CheckConstraint(
            "jsonb_typeof(categories) = 'object'",
            name=op.f("ck_comparisons_categories_object"),
        ),
        sa.CheckConstraint(
            "jsonb_typeof(statistics) = 'object'",
            name=op.f("ck_comparisons_statistics_object"),
        ),
        sa.ForeignKeyConstraint(
            ["workspace_id"],
            ["workspaces.id"],
            name=op.f("fk_comparisons_workspace_id_workspaces"),
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["project_id"],
            ["projects.id"],
            name=op.f("fk_comparisons_project_id_projects"),
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["baseline_run_id"],
            ["evaluation_runs.id"],
            name=op.f("fk_comparisons_baseline_run_id_evaluation_runs"),
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["candidate_run_id"],
            ["evaluation_runs.id"],
            name=op.f("fk_comparisons_candidate_run_id_evaluation_runs"),
            ondelete="RESTRICT",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_comparisons")),
        sa.UniqueConstraint(
            "baseline_run_id",
            "candidate_run_id",
            name="uq_comparisons_baseline_candidate",
        ),
    )
    for column_name in (
        "workspace_id",
        "project_id",
        "baseline_run_id",
        "candidate_run_id",
    ):
        op.create_index(
            op.f(f"ix_comparisons_{column_name}"),
            "comparisons",
            [column_name],
        )

    op.create_table(
        "reports",
        sa.Column("workspace_id", sa.Uuid(), nullable=False),
        sa.Column("run_id", sa.Uuid(), nullable=False),
        sa.Column("comparison_id", sa.Uuid(), nullable=True),
        sa.Column("decision", sa.String(length=24), nullable=False),
        sa.Column("confidence", sa.String(length=16), nullable=False),
        _json_array_column("gate_reasons"),
        _json_object_column("scope"),
        _json_object_column("metrics"),
        _json_object_column("risk_summary"),
        _json_object_column("paired_changes"),
        _json_object_column("judge_calibration"),
        _json_object_column("methodology"),
        _json_array_column("limitations"),
        _json_object_column("artifact_hashes"),
        sa.Column("json_artifact_id", sa.Uuid(), nullable=False),
        sa.Column("html_artifact_id", sa.Uuid(), nullable=False),
        sa.Column("csv_artifact_id", sa.Uuid(), nullable=True),
        sa.Column("checksum", sa.String(length=64), nullable=False),
        sa.Column("report_version", sa.String(length=40), nullable=False),
        *_identity_and_timestamps(),
        sa.CheckConstraint(
            "decision IN ('GO','NO_GO','NEEDS_REVIEW')",
            name=op.f("ck_reports_decision_allowed"),
        ),
        sa.CheckConstraint(
            "confidence IN ('HIGH','MEDIUM','LOW')",
            name=op.f("ck_reports_confidence_allowed"),
        ),
        sa.CheckConstraint(
            "jsonb_typeof(gate_reasons) = 'array'",
            name=op.f("ck_reports_gate_reasons_array"),
        ),
        sa.CheckConstraint(
            "(decision = 'GO' AND jsonb_array_length(gate_reasons) = 0) "
            "OR (decision <> 'GO' AND jsonb_array_length(gate_reasons) > 0)",
            name=op.f("ck_reports_decision_reasons_consistent"),
        ),
        sa.CheckConstraint(
            "jsonb_typeof(scope) = 'object'",
            name=op.f("ck_reports_scope_object"),
        ),
        sa.CheckConstraint(
            "jsonb_typeof(metrics) = 'object'",
            name=op.f("ck_reports_metrics_object"),
        ),
        sa.CheckConstraint(
            "jsonb_typeof(risk_summary) = 'object'",
            name=op.f("ck_reports_risk_summary_object"),
        ),
        sa.CheckConstraint(
            "jsonb_typeof(paired_changes) = 'object'",
            name=op.f("ck_reports_paired_changes_object"),
        ),
        sa.CheckConstraint(
            "jsonb_typeof(judge_calibration) = 'object'",
            name=op.f("ck_reports_judge_calibration_object"),
        ),
        sa.CheckConstraint(
            "jsonb_typeof(methodology) = 'object'",
            name=op.f("ck_reports_methodology_object"),
        ),
        sa.CheckConstraint(
            "jsonb_typeof(limitations) = 'array'",
            name=op.f("ck_reports_limitations_array"),
        ),
        sa.CheckConstraint(
            "jsonb_typeof(artifact_hashes) = 'object' "
            "AND artifact_hashes <> '{}'::jsonb",
            name=op.f("ck_reports_artifact_hashes_object"),
        ),
        sa.CheckConstraint(
            "checksum ~ '^[0-9a-f]{64}$'",
            name=op.f("ck_reports_checksum_format"),
        ),
        sa.CheckConstraint(
            "char_length(trim(report_version)) > 0",
            name=op.f("ck_reports_report_version_nonempty"),
        ),
        sa.CheckConstraint(
            "json_artifact_id <> html_artifact_id "
            "AND (csv_artifact_id IS NULL OR ("
            "csv_artifact_id <> json_artifact_id "
            "AND csv_artifact_id <> html_artifact_id))",
            name=op.f("ck_reports_artifact_ids_distinct"),
        ),
        sa.ForeignKeyConstraint(
            ["workspace_id"],
            ["workspaces.id"],
            name=op.f("fk_reports_workspace_id_workspaces"),
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["run_id"],
            ["evaluation_runs.id"],
            name=op.f("fk_reports_run_id_evaluation_runs"),
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["comparison_id"],
            ["comparisons.id"],
            name=op.f("fk_reports_comparison_id_comparisons"),
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["json_artifact_id"],
            ["artifacts.id"],
            name=op.f("fk_reports_json_artifact_id_artifacts"),
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["html_artifact_id"],
            ["artifacts.id"],
            name=op.f("fk_reports_html_artifact_id_artifacts"),
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["csv_artifact_id"],
            ["artifacts.id"],
            name=op.f("fk_reports_csv_artifact_id_artifacts"),
            ondelete="RESTRICT",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_reports")),
        sa.UniqueConstraint("run_id", name="uq_reports_run"),
    )
    for column_name in ("workspace_id", "run_id", "comparison_id"):
        op.create_index(
            op.f(f"ix_reports_{column_name}"), "reports", [column_name]
        )

    op.create_table(
        "report_shares",
        sa.Column("workspace_id", sa.Uuid(), nullable=False),
        sa.Column("report_id", sa.Uuid(), nullable=False),
        sa.Column("token_sha256", sa.String(length=64), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("revoked_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_by", sa.String(length=200), nullable=False),
        sa.Column("created_request_id", sa.String(length=200), nullable=True),
        sa.Column("revoked_by", sa.String(length=200), nullable=True),
        sa.Column("revoke_reason", sa.Text(), nullable=True),
        sa.Column("last_accessed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("access_count", sa.Integer(), server_default="0", nullable=False),
        _json_object_column("metadata"),
        *_identity_and_timestamps(),
        sa.CheckConstraint(
            "token_sha256 ~ '^[0-9a-f]{64}$'",
            name=op.f("ck_report_shares_token_sha256_format"),
        ),
        sa.CheckConstraint(
            "expires_at > created_at",
            name=op.f("ck_report_shares_expiry_after_creation"),
        ),
        sa.CheckConstraint(
            "(revoked_at IS NULL AND revoked_by IS NULL AND revoke_reason IS NULL) "
            "OR (revoked_at IS NOT NULL AND revoked_at >= created_at "
            "AND char_length(trim(revoked_by)) > 0 "
            "AND char_length(trim(revoke_reason)) > 0)",
            name=op.f("ck_report_shares_revocation_metadata_consistent"),
        ),
        sa.CheckConstraint(
            "char_length(trim(created_by)) > 0",
            name=op.f("ck_report_shares_created_by_nonempty"),
        ),
        sa.CheckConstraint(
            "access_count >= 0",
            name=op.f("ck_report_shares_access_count_nonnegative"),
        ),
        sa.CheckConstraint(
            "jsonb_typeof(metadata) = 'object'",
            name=op.f("ck_report_shares_metadata_object"),
        ),
        sa.ForeignKeyConstraint(
            ["workspace_id"],
            ["workspaces.id"],
            name=op.f("fk_report_shares_workspace_id_workspaces"),
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["report_id"],
            ["reports.id"],
            name=op.f("fk_report_shares_report_id_reports"),
            ondelete="RESTRICT",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_report_shares")),
        sa.UniqueConstraint(
            "token_sha256", name=op.f("uq_report_shares_token_sha256")
        ),
    )
    op.create_index(
        op.f("ix_report_shares_workspace_id"),
        "report_shares",
        ["workspace_id"],
    )
    op.create_index(
        op.f("ix_report_shares_report_id"), "report_shares", ["report_id"]
    )
    op.create_index(
        op.f("ix_report_shares_created_request_id"),
        "report_shares",
        ["created_request_id"],
    )
    op.create_index(
        "ix_report_shares_expires_at", "report_shares", ["expires_at"]
    )

    op.execute(
        """
        CREATE FUNCTION agentproof_validate_day5_scope()
        RETURNS trigger AS $$
        DECLARE
            expected_workspace uuid;
            baseline_project uuid;
            candidate_project uuid;
            candidate_baseline uuid;
            run_baseline uuid;
            comparison_workspace uuid;
            comparison_baseline uuid;
            comparison_candidate uuid;
            matching_artifacts integer;
            expected_artifacts integer;
        BEGIN
            CASE TG_TABLE_NAME
                WHEN 'diagnoses' THEN
                    SELECT p.workspace_id
                    INTO expected_workspace
                    FROM case_executions ce
                    JOIN evaluation_runs r ON r.id = ce.run_id
                    JOIN projects p ON p.id = r.project_id
                    WHERE ce.id = NEW.case_execution_id;

                    IF NEW.workspace_id IS DISTINCT FROM expected_workspace THEN
                        RAISE EXCEPTION USING
                            ERRCODE = 'check_violation',
                            MESSAGE = 'diagnosis workspace does not match its CaseExecution';
                    END IF;

                WHEN 'comparisons' THEN
                    SELECT r.project_id, p.workspace_id
                    INTO baseline_project, expected_workspace
                    FROM evaluation_runs r
                    JOIN projects p ON p.id = r.project_id
                    WHERE r.id = NEW.baseline_run_id;

                    SELECT r.project_id, r.baseline_run_id
                    INTO candidate_project, candidate_baseline
                    FROM evaluation_runs r
                    WHERE r.id = NEW.candidate_run_id;

                    IF NEW.workspace_id IS DISTINCT FROM expected_workspace
                       OR NEW.project_id IS DISTINCT FROM baseline_project
                       OR candidate_project IS DISTINCT FROM baseline_project THEN
                        RAISE EXCEPTION USING
                            ERRCODE = 'check_violation',
                            MESSAGE = 'comparison Runs must belong to the same Project and Workspace';
                    END IF;
                    IF candidate_baseline IS DISTINCT FROM NEW.baseline_run_id THEN
                        RAISE EXCEPTION USING
                            ERRCODE = 'check_violation',
                            MESSAGE = 'comparison baseline must match the Candidate Run snapshot';
                    END IF;

                WHEN 'reports' THEN
                    SELECT p.workspace_id, r.baseline_run_id
                    INTO expected_workspace, run_baseline
                    FROM evaluation_runs r
                    JOIN projects p ON p.id = r.project_id
                    WHERE r.id = NEW.run_id;

                    IF NEW.workspace_id IS DISTINCT FROM expected_workspace THEN
                        RAISE EXCEPTION USING
                            ERRCODE = 'check_violation',
                            MESSAGE = 'report workspace does not match its Run';
                    END IF;

                    expected_artifacts := 2 + CASE
                        WHEN NEW.csv_artifact_id IS NULL THEN 0 ELSE 1
                    END;
                    SELECT count(*)
                    INTO matching_artifacts
                    FROM artifacts a
                    WHERE a.id IN (
                        NEW.json_artifact_id,
                        NEW.html_artifact_id,
                        NEW.csv_artifact_id
                    )
                    AND a.workspace_id = NEW.workspace_id;
                    IF matching_artifacts <> expected_artifacts THEN
                        RAISE EXCEPTION USING
                            ERRCODE = 'check_violation',
                            MESSAGE = 'report Artifacts must belong to the report Workspace';
                    END IF;

                    IF run_baseline IS NULL AND NEW.comparison_id IS NOT NULL THEN
                        RAISE EXCEPTION USING
                            ERRCODE = 'check_violation',
                            MESSAGE = 'a single-Run report cannot reference a Comparison';
                    ELSIF run_baseline IS NOT NULL AND NEW.comparison_id IS NULL THEN
                        RAISE EXCEPTION USING
                            ERRCODE = 'check_violation',
                            MESSAGE = 'a baseline Run report requires its Comparison';
                    ELSIF NEW.comparison_id IS NOT NULL THEN
                        SELECT c.workspace_id, c.baseline_run_id, c.candidate_run_id
                        INTO comparison_workspace, comparison_baseline, comparison_candidate
                        FROM comparisons c
                        WHERE c.id = NEW.comparison_id;
                        IF comparison_workspace IS DISTINCT FROM NEW.workspace_id
                           OR comparison_baseline IS DISTINCT FROM run_baseline
                           OR comparison_candidate IS DISTINCT FROM NEW.run_id THEN
                            RAISE EXCEPTION USING
                                ERRCODE = 'check_violation',
                                MESSAGE = 'report Comparison does not match its Run snapshot';
                        END IF;
                    END IF;

                WHEN 'report_shares' THEN
                    SELECT r.workspace_id
                    INTO expected_workspace
                    FROM reports r
                    WHERE r.id = NEW.report_id;
                    IF NEW.workspace_id IS DISTINCT FROM expected_workspace THEN
                        RAISE EXCEPTION USING
                            ERRCODE = 'check_violation',
                            MESSAGE = 'report share workspace does not match its Report';
                    END IF;
            END CASE;
            RETURN NEW;
        END;
        $$ LANGUAGE plpgsql
        """
    )
    for table_name in ("diagnoses", "comparisons", "reports", "report_shares"):
        op.execute(
            f"""
            CREATE TRIGGER trg_{table_name}_day5_scope
            BEFORE INSERT OR UPDATE ON {table_name}
            FOR EACH ROW
            EXECUTE FUNCTION agentproof_validate_day5_scope()
            """
        )

    op.execute(
        """
        CREATE FUNCTION agentproof_reject_day5_append_only_mutation()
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
    for table_name in ("diagnoses", "comparisons", "reports"):
        op.execute(
            f"""
            CREATE TRIGGER trg_{table_name}_day5_append_only
            BEFORE UPDATE OR DELETE ON {table_name}
            FOR EACH ROW
            EXECUTE FUNCTION agentproof_reject_day5_append_only_mutation()
            """
        )


def downgrade() -> None:
    for table_name in ("reports", "comparisons", "diagnoses"):
        op.execute(
            f"DROP TRIGGER IF EXISTS trg_{table_name}_day5_append_only "
            f"ON {table_name}"
        )
    for table_name in ("report_shares", "reports", "comparisons", "diagnoses"):
        op.execute(
            f"DROP TRIGGER IF EXISTS trg_{table_name}_day5_scope ON {table_name}"
        )
    op.execute("DROP FUNCTION IF EXISTS agentproof_reject_day5_append_only_mutation()")
    op.execute("DROP FUNCTION IF EXISTS agentproof_validate_day5_scope()")

    op.drop_index("ix_report_shares_expires_at", table_name="report_shares")
    op.drop_index(
        op.f("ix_report_shares_created_request_id"), table_name="report_shares"
    )
    op.drop_index(op.f("ix_report_shares_report_id"), table_name="report_shares")
    op.drop_index(
        op.f("ix_report_shares_workspace_id"), table_name="report_shares"
    )
    op.drop_table("report_shares")

    for column_name in ("comparison_id", "run_id", "workspace_id"):
        op.drop_index(
            op.f(f"ix_reports_{column_name}"), table_name="reports"
        )
    op.drop_table("reports")

    for column_name in (
        "candidate_run_id",
        "baseline_run_id",
        "project_id",
        "workspace_id",
    ):
        op.drop_index(
            op.f(f"ix_comparisons_{column_name}"), table_name="comparisons"
        )
    op.drop_table("comparisons")

    op.drop_index(
        op.f("ix_diagnoses_case_execution_id"), table_name="diagnoses"
    )
    op.drop_index(op.f("ix_diagnoses_workspace_id"), table_name="diagnoses")
    op.drop_table("diagnoses")
