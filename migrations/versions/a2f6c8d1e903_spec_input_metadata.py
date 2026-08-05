"""persist immutable Spec input metadata

Revision ID: a2f6c8d1e903
Revises: f7a2c1e8d904
Create Date: 2026-08-05 23:00:00
"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql


revision: str = "a2f6c8d1e903"
down_revision: Union[str, None] = "f7a2c1e8d904"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column(
        "spec_versions",
        sa.Column(
            "input_metadata",
            postgresql.JSONB(astext_type=sa.Text()),
            nullable=False,
            server_default=sa.text("'{}'::jsonb"),
        ),
    )
    op.create_check_constraint(
        "input_metadata_object",
        "spec_versions",
        "jsonb_typeof(input_metadata) = 'object'",
    )


def downgrade() -> None:
    op.drop_constraint(
        op.f("ck_spec_versions_input_metadata_object"),
        "spec_versions",
        type_="check",
    )
    op.drop_column("spec_versions", "input_metadata")
