"""ensure the immutable Spec metadata database default

Revision ID: b4d9e7a1c206
Revises: a2f6c8d1e903
Create Date: 2026-08-05 23:30:00

The preceding revision already creates the column with this default.  This
small forward-only reconciliation also repairs development databases that ran
an earlier draft of that revision before the default became part of the P0
contract.  It is idempotent for databases created from the final history.
"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "b4d9e7a1c206"
down_revision: Union[str, None] = "a2f6c8d1e903"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.alter_column(
        "spec_versions",
        "input_metadata",
        server_default=sa.text("'{}'::jsonb"),
    )


def downgrade() -> None:
    # Revision a2f6c8d1e903 defines the same default.  Downgrading one step
    # must preserve that parent's schema contract, including for databases
    # that once ran the pre-contract draft repaired by this revision.
    op.alter_column(
        "spec_versions",
        "input_metadata",
        server_default=sa.text("'{}'::jsonb"),
    )
