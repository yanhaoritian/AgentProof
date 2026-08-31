"""Add immutable source audit inputs and append-only model call receipts.

Revision ID: c7f2a9d4e601
Revises: b4d9e7a1c206
"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = "c7f2a9d4e601"
down_revision = "b4d9e7a1c206"
branch_labels = None
depends_on = None

OLD_KINDS = "'normalize_spec','generate_cases','execute_case','run_checkers','run_judge','diagnose_case','aggregate_run','compare_versions','render_report'"


def _identity_columns():
    return [
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
    ]


def upgrade() -> None:
    op.create_table(
        "source_audits",
        *_identity_columns(),
        sa.Column("workspace_id", sa.Uuid(), sa.ForeignKey("workspaces.id", ondelete="RESTRICT"), nullable=False),
        sa.Column("project_id", sa.Uuid(), sa.ForeignKey("projects.id", ondelete="RESTRICT"), nullable=False),
        sa.Column("snapshot_artifact_id", sa.Uuid(), sa.ForeignKey("artifacts.id", ondelete="RESTRICT"), nullable=False),
        sa.Column("archive_sha256", sa.String(64), nullable=False),
        sa.Column("status", sa.String(24), nullable=False),
        sa.Column("consent_version", sa.String(40), nullable=False),
        sa.Column("consent_actor", sa.String(200), nullable=False),
        sa.Column("evaluator_descriptor", postgresql.JSONB(), nullable=False),
        sa.Column("limits", postgresql.JSONB(), nullable=False),
        sa.Column("completed_rounds", sa.Integer(), nullable=False),
        sa.Column("budget_reserved_units", sa.Integer(), nullable=False),
        sa.Column("reviewed_chunks", sa.Integer(), nullable=False),
        sa.Column("total_chunks", sa.Integer(), nullable=False),
        sa.Column("deadline_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("checkpoint_artifact_id", sa.Uuid(), sa.ForeignKey("artifacts.id", ondelete="RESTRICT")),
        sa.Column("report_artifact_id", sa.Uuid(), sa.ForeignKey("artifacts.id", ondelete="RESTRICT")),
        sa.Column("stop_reason", sa.String(80)),
        sa.CheckConstraint("status IN ('QUEUED','READING','REVIEWING','REPORTING','COMPLETED','CANCELLED','FAILED')", name="status_allowed"),
        sa.CheckConstraint("completed_rounds >= 0 AND budget_reserved_units >= 0 AND reviewed_chunks >= 0 AND reviewed_chunks <= total_chunks", name="progress_valid"),
        sa.CheckConstraint("status <> 'COMPLETED' OR report_artifact_id IS NOT NULL", name="completed_report_required"),
    )
    for column in ("workspace_id", "project_id"):
        op.create_index(f"ix_source_audits_{column}", "source_audits", [column])
    op.create_table(
        "source_audit_rounds",
        *_identity_columns(),
        sa.Column("audit_id", sa.Uuid(), sa.ForeignKey("source_audits.id", ondelete="RESTRICT"), nullable=False),
        sa.Column("round_no", sa.Integer(), nullable=False),
        sa.Column("event_kind", sa.String(16), nullable=False),
        sa.Column("phase", sa.String(16), nullable=False),
        sa.Column("request_sha256", sa.String(64), nullable=False),
        sa.Column("evidence_ids", postgresql.JSONB(), nullable=False),
        sa.Column("reserved_units", sa.Integer(), nullable=False),
        sa.Column("result_artifact_id", sa.Uuid(), sa.ForeignKey("artifacts.id", ondelete="RESTRICT")),
        sa.UniqueConstraint("audit_id", "round_no", "event_kind", name="uq_source_audit_round_event"),
        sa.CheckConstraint("round_no >= 1 AND reserved_units > 0", name="limits_valid"),
        sa.CheckConstraint("phase IN ('reading','reviewing')", name="phase_allowed"),
        sa.CheckConstraint("(event_kind = 'reserved' AND result_artifact_id IS NULL) OR (event_kind = 'completed' AND result_artifact_id IS NOT NULL)", name="event_valid"),
    )
    op.create_index("ix_source_audit_rounds_audit_id", "source_audit_rounds", ["audit_id"])
    op.drop_constraint(op.f("ck_jobs_kind_allowed"), "jobs", type_="check")
    op.create_check_constraint("kind_allowed", "jobs", f"kind IN ({OLD_KINDS},'audit_source')")
    op.execute("""
        CREATE FUNCTION agentproof_source_audit_guard() RETURNS trigger AS $$
        BEGIN
            IF TG_OP = 'DELETE' THEN
                RAISE EXCEPTION 'source audit records cannot be deleted';
            END IF;
            IF TG_TABLE_NAME = 'source_audit_rounds' THEN
                IF TG_OP = 'UPDATE' THEN
                    RAISE EXCEPTION 'source call receipts are append only';
                END IF;
                IF NEW.result_artifact_id IS NOT NULL AND NOT EXISTS (
                    SELECT 1 FROM artifacts a JOIN source_audits s ON s.id = NEW.audit_id
                    WHERE a.id = NEW.result_artifact_id AND a.workspace_id = s.workspace_id
                      AND a.kind = 'source_round'
                ) THEN RAISE EXCEPTION 'source round artifact scope mismatch'; END IF;
                IF NEW.event_kind = 'completed' AND NOT EXISTS (
                    SELECT 1 FROM source_audit_rounds r
                    WHERE r.audit_id = NEW.audit_id AND r.round_no = NEW.round_no
                      AND r.event_kind = 'reserved' AND r.phase = NEW.phase
                      AND r.request_sha256 = NEW.request_sha256
                      AND r.evidence_ids = NEW.evidence_ids AND r.reserved_units = NEW.reserved_units
                ) THEN RAISE EXCEPTION 'source call reservation mismatch'; END IF;
                RETURN NEW;
            END IF;
            IF TG_OP = 'UPDATE' THEN
                IF (to_jsonb(NEW) - ARRAY['status','completed_rounds','budget_reserved_units',
                    'reviewed_chunks','checkpoint_artifact_id','report_artifact_id','stop_reason','updated_at'])
                    IS DISTINCT FROM
                   (to_jsonb(OLD) - ARRAY['status','completed_rounds','budget_reserved_units',
                    'reviewed_chunks','checkpoint_artifact_id','report_artifact_id','stop_reason','updated_at'])
                THEN RAISE EXCEPTION 'source audit inputs are frozen'; END IF;
                IF OLD.status IN ('COMPLETED','CANCELLED','FAILED') THEN
                    RAISE EXCEPTION 'terminal source audits are immutable';
                END IF;
            END IF;
            IF NOT EXISTS (SELECT 1 FROM projects p WHERE p.id = NEW.project_id AND p.workspace_id = NEW.workspace_id)
              OR NOT EXISTS (SELECT 1 FROM artifacts a WHERE a.id = NEW.snapshot_artifact_id
                  AND a.workspace_id = NEW.workspace_id AND a.kind = 'source_snapshot')
            THEN RAISE EXCEPTION 'source input scope mismatch'; END IF;
            IF NEW.checkpoint_artifact_id IS NOT NULL AND NOT EXISTS (
                SELECT 1 FROM artifacts a WHERE a.id = NEW.checkpoint_artifact_id
                    AND a.workspace_id = NEW.workspace_id AND a.kind = 'source_round'
            ) THEN RAISE EXCEPTION 'source checkpoint scope mismatch'; END IF;
            IF NEW.report_artifact_id IS NOT NULL AND NOT EXISTS (
                SELECT 1 FROM artifacts a WHERE a.id = NEW.report_artifact_id
                    AND a.workspace_id = NEW.workspace_id AND a.kind = 'source_report'
            ) THEN RAISE EXCEPTION 'source report scope mismatch'; END IF;
            RETURN NEW;
        END;
        $$ LANGUAGE plpgsql;
    """)
    for table in ("source_audits", "source_audit_rounds"):
        op.execute(f"CREATE TRIGGER trg_{table}_guard BEFORE INSERT OR UPDATE OR DELETE ON {table} FOR EACH ROW EXECUTE FUNCTION agentproof_source_audit_guard()")


def downgrade() -> None:
    # Refuse destructive rollback while source jobs exist. The caller must
    # explicitly archive/remove feature data before downgrading a used database.
    op.drop_constraint(op.f("ck_jobs_kind_allowed"), "jobs", type_="check")
    op.create_check_constraint("kind_allowed", "jobs", f"kind IN ({OLD_KINDS})")
    for table in ("source_audit_rounds", "source_audits"):
        op.execute(f"DROP TRIGGER trg_{table}_guard ON {table}")
        op.drop_table(table)
    op.execute("DROP FUNCTION agentproof_source_audit_guard()")
