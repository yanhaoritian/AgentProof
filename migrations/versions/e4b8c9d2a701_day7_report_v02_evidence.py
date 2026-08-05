"""day7 report v0.2 evidence fields

Revision ID: e4b8c9d2a701
Revises: d9e4b2c7f310
Create Date: 2026-08-05 20:00:00
"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql


revision: str = "e4b8c9d2a701"
down_revision: Union[str, None] = "d9e4b2c7f310"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column(
        "reports",
        sa.Column(
            "version_snapshot",
            postgresql.JSONB(astext_type=sa.Text()),
            nullable=True,
        ),
    )
    op.add_column(
        "reports",
        sa.Column(
            "baseline_version_snapshot",
            postgresql.JSONB(astext_type=sa.Text()),
            nullable=True,
        ),
    )
    op.add_column(
        "reports",
        sa.Column(
            "resource_statistics",
            postgresql.JSONB(astext_type=sa.Text()),
            nullable=True,
        ),
    )
    op.create_check_constraint(
        "versioned_report_extensions_consistent",
        "reports",
        "(report_version = '0.1' AND version_snapshot IS NULL "
        "AND baseline_version_snapshot IS NULL "
        "AND resource_statistics IS NULL) OR "
        "(report_version = '0.2' "
        "AND jsonb_typeof(version_snapshot) = 'object' "
        "AND ((comparison_id IS NULL AND baseline_version_snapshot IS NULL) "
        "OR (comparison_id IS NOT NULL "
        "AND jsonb_typeof(baseline_version_snapshot) = 'object')) "
        "AND jsonb_typeof(resource_statistics) = 'object')",
    )


def downgrade() -> None:
    op.drop_constraint(
        "versioned_report_extensions_consistent",
        "reports",
        type_="check",
    )
    op.drop_column("reports", "resource_statistics", if_exists=True)
    op.drop_column("reports", "baseline_version_snapshot", if_exists=True)
    op.drop_column("reports", "version_snapshot", if_exists=True)
