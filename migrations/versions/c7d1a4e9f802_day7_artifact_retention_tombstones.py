"""day7 artifact retention tombstones

Revision ID: c7d1a4e9f802
Revises: b6a8f3c2d915
Create Date: 2026-08-05 16:00:00
"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "c7d1a4e9f802"
down_revision: Union[str, None] = "b6a8f3c2d915"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column(
        "artifacts",
        sa.Column(
            "content_expires_at",
            sa.DateTime(timezone=True),
            nullable=True,
        ),
    )
    op.add_column(
        "artifacts",
        sa.Column("content_deleted_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.add_column(
        "artifacts",
        sa.Column("content_deleted_by", sa.String(length=200), nullable=True),
    )
    op.add_column(
        "artifacts",
        sa.Column("content_deletion_reason", sa.String(length=50), nullable=True),
    )
    op.execute(
        "UPDATE artifacts "
        "SET content_expires_at = created_at + interval '30 days' "
        "WHERE content_expires_at IS NULL"
    )
    op.alter_column(
        "artifacts",
        "content_expires_at",
        nullable=False,
        server_default=sa.text("(now() + interval '30 days')"),
    )

    op.drop_constraint("uq_artifacts_content", "artifacts", type_="unique")
    op.create_index(
        "uq_artifacts_live_content",
        "artifacts",
        ["workspace_id", "kind", "sha256"],
        unique=True,
        postgresql_where=sa.text("content_deleted_at IS NULL"),
    )
    op.create_index(
        "ix_artifacts_retention_due",
        "artifacts",
        ["content_expires_at"],
        unique=False,
        postgresql_where=sa.text("content_deleted_at IS NULL"),
    )
    op.create_check_constraint(
        "content_tombstone_complete",
        "artifacts",
        "(content_deleted_at IS NULL AND content_deleted_by IS NULL "
        "AND content_deletion_reason IS NULL) OR "
        "(content_deleted_at IS NOT NULL AND content_deleted_by IS NOT NULL "
        "AND content_deletion_reason IS NOT NULL)",
    )


def downgrade() -> None:
    op.drop_constraint(
        "content_tombstone_complete",
        "artifacts",
        type_="check",
    )
    op.drop_index("ix_artifacts_retention_due", table_name="artifacts")
    op.drop_index("uq_artifacts_live_content", table_name="artifacts")
    op.create_unique_constraint(
        "uq_artifacts_content",
        "artifacts",
        ["workspace_id", "kind", "sha256"],
    )
    op.drop_column("artifacts", "content_deletion_reason")
    op.drop_column("artifacts", "content_deleted_by")
    op.drop_column("artifacts", "content_deleted_at")
    op.drop_column("artifacts", "content_expires_at")
