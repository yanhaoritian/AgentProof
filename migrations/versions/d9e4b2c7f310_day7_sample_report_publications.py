"""day7 trusted sample report publications

Revision ID: d9e4b2c7f310
Revises: c7d1a4e9f802
Create Date: 2026-08-05 18:00:00
"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql


revision: str = "d9e4b2c7f310"
down_revision: Union[str, None] = "c7d1a4e9f802"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "sample_report_publications",
        sa.Column("workspace_id", sa.Uuid(), nullable=False),
        sa.Column("report_id", sa.Uuid(), nullable=False),
        sa.Column("comparison_id", sa.Uuid(), nullable=False),
        sa.Column("baseline_run_id", sa.Uuid(), nullable=False),
        sa.Column("candidate_run_id", sa.Uuid(), nullable=False),
        sa.Column("manifest", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("manifest_sha256", sa.String(length=64), nullable=False),
        sa.Column("published_by", sa.String(length=200), nullable=False),
        sa.Column(
            "published_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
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
            "jsonb_typeof(manifest) = 'object' "
            "AND manifest <> '{}'::jsonb "
            "AND manifest->>'schema_version' = "
            "'agentproof.sample-report-publication.v1'",
            name=op.f("ck_sample_report_publications_manifest_contract"),
        ),
        sa.CheckConstraint(
            "manifest_sha256 ~ '^[0-9a-f]{64}$'",
            name=op.f("ck_sample_report_publications_manifest_sha256_format"),
        ),
        sa.CheckConstraint(
            "char_length(trim(published_by)) > 0",
            name=op.f("ck_sample_report_publications_published_by_nonempty"),
        ),
        sa.ForeignKeyConstraint(
            ["baseline_run_id"],
            ["evaluation_runs.id"],
            name=op.f(
                "fk_sample_report_publications_baseline_run_id_evaluation_runs"
            ),
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["candidate_run_id"],
            ["evaluation_runs.id"],
            name=op.f(
                "fk_sample_report_publications_candidate_run_id_evaluation_runs"
            ),
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["comparison_id"],
            ["comparisons.id"],
            name=op.f("fk_sample_report_publications_comparison_id_comparisons"),
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["report_id"],
            ["reports.id"],
            name=op.f("fk_sample_report_publications_report_id_reports"),
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["workspace_id"],
            ["workspaces.id"],
            name=op.f("fk_sample_report_publications_workspace_id_workspaces"),
            ondelete="RESTRICT",
        ),
        sa.PrimaryKeyConstraint(
            "id", name=op.f("pk_sample_report_publications")
        ),
        sa.UniqueConstraint(
            "report_id", name=op.f("uq_sample_report_publications_report_id")
        ),
    )
    for column_name in (
        "workspace_id",
        "comparison_id",
        "baseline_run_id",
        "candidate_run_id",
        "published_at",
    ):
        op.create_index(
            op.f(f"ix_sample_report_publications_{column_name}"),
            "sample_report_publications",
            [column_name],
            unique=False,
        )

    op.execute(
        """
        CREATE FUNCTION agentproof_validate_sample_publication_scope()
        RETURNS trigger AS $$
        DECLARE
            report_workspace uuid;
            report_run uuid;
            report_comparison uuid;
            candidate_project uuid;
            candidate_baseline uuid;
            baseline_project uuid;
            comparison_workspace uuid;
            comparison_project uuid;
            comparison_baseline uuid;
            comparison_candidate uuid;
        BEGIN
            SELECT r.workspace_id, r.run_id, r.comparison_id
            INTO report_workspace, report_run, report_comparison
            FROM reports r
            WHERE r.id = NEW.report_id;

            SELECT r.project_id, r.baseline_run_id
            INTO candidate_project, candidate_baseline
            FROM evaluation_runs r
            WHERE r.id = NEW.candidate_run_id;

            SELECT r.project_id
            INTO baseline_project
            FROM evaluation_runs r
            WHERE r.id = NEW.baseline_run_id;

            SELECT c.workspace_id, c.project_id, c.baseline_run_id, c.candidate_run_id
            INTO comparison_workspace, comparison_project,
                 comparison_baseline, comparison_candidate
            FROM comparisons c
            WHERE c.id = NEW.comparison_id;

            IF report_workspace IS NULL
               OR candidate_project IS NULL
               OR baseline_project IS NULL
               OR comparison_workspace IS NULL
               OR NEW.workspace_id IS DISTINCT FROM report_workspace
               OR report_run IS DISTINCT FROM NEW.candidate_run_id
               OR report_comparison IS DISTINCT FROM NEW.comparison_id
               OR candidate_baseline IS DISTINCT FROM NEW.baseline_run_id
               OR candidate_project IS DISTINCT FROM baseline_project
               OR comparison_workspace IS DISTINCT FROM NEW.workspace_id
               OR comparison_project IS DISTINCT FROM candidate_project
               OR comparison_baseline IS DISTINCT FROM NEW.baseline_run_id
               OR comparison_candidate IS DISTINCT FROM NEW.candidate_run_id THEN
                RAISE EXCEPTION USING
                    ERRCODE = 'check_violation',
                    MESSAGE = 'sample publication does not match its report comparison chain';
            END IF;
            RETURN NEW;
        END;
        $$ LANGUAGE plpgsql
        """
    )
    op.execute(
        """
        CREATE TRIGGER trg_sample_report_publications_scope
        BEFORE INSERT OR UPDATE ON sample_report_publications
        FOR EACH ROW
        EXECUTE FUNCTION agentproof_validate_sample_publication_scope()
        """
    )
    op.execute(
        """
        CREATE FUNCTION agentproof_reject_sample_publication_mutation()
        RETURNS trigger AS $$
        BEGIN
            RAISE EXCEPTION USING
                ERRCODE = 'check_violation',
                MESSAGE = 'sample report publications are append-only';
            RETURN OLD;
        END;
        $$ LANGUAGE plpgsql
        """
    )
    op.execute(
        """
        CREATE TRIGGER trg_sample_report_publications_append_only
        BEFORE UPDATE OR DELETE ON sample_report_publications
        FOR EACH ROW
        EXECUTE FUNCTION agentproof_reject_sample_publication_mutation()
        """
    )


def downgrade() -> None:
    op.execute(
        "DROP TRIGGER IF EXISTS trg_sample_report_publications_append_only "
        "ON sample_report_publications"
    )
    op.execute(
        "DROP TRIGGER IF EXISTS trg_sample_report_publications_scope "
        "ON sample_report_publications"
    )
    op.execute("DROP FUNCTION IF EXISTS agentproof_reject_sample_publication_mutation()")
    op.execute("DROP FUNCTION IF EXISTS agentproof_validate_sample_publication_scope()")
    op.drop_table("sample_report_publications")
