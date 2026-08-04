"""reconcile early Day 3 development schemas

Revision ID: 6b7d2c9e4a10
Revises: 3f4e9a1c2d7b
Create Date: 2026-08-05 01:30:00

This migration is intentionally defensive.  During Day 3 development an
intermediate copy of revision ``3f4e9a1c2d7b`` was applied to local Compose
volumes before its final schema was frozen.  Fresh databases already contain
the final shape; existing development volumes are reconciled in place.
"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql


revision: str = "6b7d2c9e4a10"
down_revision: Union[str, None] = "3f4e9a1c2d7b"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def _columns(table_name: str) -> set[str]:
    inspector = sa.inspect(op.get_bind())
    return {str(column["name"]) for column in inspector.get_columns(table_name)}


def _constraints(table_name: str) -> set[str]:
    inspector = sa.inspect(op.get_bind())
    names = {
        str(item["name"])
        for item in inspector.get_unique_constraints(table_name)
        if item.get("name")
    }
    names.update(
        str(item["name"])
        for item in inspector.get_check_constraints(table_name)
        if item.get("name")
    )
    return names


def upgrade() -> None:
    case_columns = _columns("case_executions")
    if "canonical_result" not in case_columns:
        op.add_column(
            "case_executions",
            sa.Column(
                "canonical_result",
                postgresql.JSONB(astext_type=sa.Text()),
                server_default=sa.text("'{}'::jsonb"),
                nullable=False,
            ),
        )
        op.alter_column("case_executions", "canonical_result", server_default=None)

    # Older workers temporarily persisted a provisional outcome at CAPTURED.
    # Preserve that evidence in canonical_result, then restore the state/result
    # separation required by the explicit Case state machine.
    op.execute(
        """
        UPDATE case_executions
        SET canonical_result = jsonb_set(
                COALESCE(canonical_result, '{}'::jsonb),
                '{provisional_outcome}',
                to_jsonb(outcome::text),
                true
            ),
            outcome = NULL
        WHERE processing_state <> 'TERMINAL'
          AND outcome IS NOT NULL
        """
    )
    op.execute(
        """
        UPDATE case_executions
        SET outcome = 'EVALUATOR_ERROR',
            error_code = COALESCE(error_code, 'LEGACY_TERMINAL_OUTCOME_MISSING'),
            error_detail = COALESCE(
                error_detail,
                'legacy terminal execution had no business outcome'
            )
        WHERE processing_state = 'TERMINAL'
          AND outcome IS NULL
        """
    )

    case_constraints = _constraints("case_executions")
    if "ck_case_executions_terminal_outcome_consistent" not in case_constraints:
        op.create_check_constraint(
            op.f("ck_case_executions_terminal_outcome_consistent"),
            "case_executions",
            "(processing_state = 'TERMINAL') = (outcome IS NOT NULL)",
        )

    trace_columns = _columns("trace_events")
    if "event_id" not in trace_columns:
        op.add_column(
            "trace_events",
            sa.Column("event_id", sa.Uuid(), nullable=True),
        )
        op.execute(
            """
            UPDATE trace_events
            SET event_id = md5(id::text || '-trace-event')::uuid
            WHERE event_id IS NULL
            """
        )
        op.alter_column("trace_events", "event_id", nullable=False)

    trace_constraints = _constraints("trace_events")
    if "uq_trace_events_trace_seq" in trace_constraints:
        op.drop_constraint(
            op.f("uq_trace_events_trace_seq"), "trace_events", type_="unique"
        )
        trace_constraints.remove("uq_trace_events_trace_seq")
    if "ck_trace_events_seq_nonnegative" in trace_constraints:
        op.drop_constraint(
            op.f("ck_trace_events_seq_nonnegative"), "trace_events", type_="check"
        )
        trace_constraints.remove("ck_trace_events_seq_nonnegative")
    if "uq_trace_events_execution_event" not in trace_constraints:
        op.create_unique_constraint(
            op.f("uq_trace_events_execution_event"),
            "trace_events",
            ["case_execution_id", "event_id"],
        )
    if "uq_trace_events_execution_trace_seq" not in trace_constraints:
        op.create_unique_constraint(
            op.f("uq_trace_events_execution_trace_seq"),
            "trace_events",
            ["case_execution_id", "trace_id", "seq"],
        )
    if "ck_trace_events_seq_positive" not in trace_constraints:
        op.create_check_constraint(
            op.f("ck_trace_events_seq_positive"),
            "trace_events",
            "seq >= 1",
        )


def downgrade() -> None:
    # The declared parent revision already contains this final schema on fresh
    # installations.  Removing reconciled columns here would make that parent
    # internally inconsistent.  A further downgrade through 3f drops the Day 3
    # tables in full, so no special destructive action is needed here.
    pass
