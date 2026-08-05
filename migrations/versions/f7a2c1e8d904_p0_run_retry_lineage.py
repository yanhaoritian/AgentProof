"""add immutable run retry lineage

Revision ID: f7a2c1e8d904
Revises: e4b8c9d2a701
Create Date: 2026-08-05 22:00:00
"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "f7a2c1e8d904"
down_revision: Union[str, None] = "e4b8c9d2a701"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column(
        "evaluation_runs",
        sa.Column("retry_of_run_id", sa.Uuid(), nullable=True),
    )
    op.create_foreign_key(
        op.f("fk_evaluation_runs_retry_of_run_id_evaluation_runs"),
        "evaluation_runs",
        "evaluation_runs",
        ["retry_of_run_id"],
        ["id"],
        ondelete="RESTRICT",
    )
    op.create_unique_constraint(
        op.f("uq_evaluation_runs_retry_of_run_id"),
        "evaluation_runs",
        ["retry_of_run_id"],
    )
    op.create_check_constraint(
        "retry_not_self",
        "evaluation_runs",
        "retry_of_run_id IS NULL OR retry_of_run_id <> id",
    )


def downgrade() -> None:
    op.drop_constraint(
        op.f("ck_evaluation_runs_retry_not_self"),
        "evaluation_runs",
        type_="check",
    )
    op.drop_constraint(
        op.f("uq_evaluation_runs_retry_of_run_id"),
        "evaluation_runs",
        type_="unique",
    )
    op.drop_constraint(
        op.f("fk_evaluation_runs_retry_of_run_id_evaluation_runs"),
        "evaluation_runs",
        type_="foreignkey",
    )
    op.drop_column("evaluation_runs", "retry_of_run_id")
