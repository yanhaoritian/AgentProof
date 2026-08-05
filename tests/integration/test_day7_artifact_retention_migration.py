from __future__ import annotations

import os
import uuid
from datetime import timedelta

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, inspect, text
from sqlalchemy.exc import IntegrityError


DAY6_HEAD = "b6a8f3c2d915"


def _alembic_config() -> Config:
    config = Config("alembic.ini")
    config.set_main_option("sqlalchemy.url", os.environ["DATABASE_URL"])
    return config


@pytest.mark.integration
def test_day7_artifact_tombstone_migration_backfills_and_downgrades_cleanly() -> None:
    config = _alembic_config()
    engine = create_engine(os.environ["DATABASE_URL"])
    workspace_id = uuid.uuid4()
    artifact_id = uuid.uuid4()
    replacement_id = uuid.uuid4()
    try:
        command.downgrade(config, DAY6_HEAD)
        with engine.begin() as connection:
            connection.execute(
                text("INSERT INTO workspaces (id, name) VALUES (:id, :name)"),
                {"id": workspace_id, "name": f"day7-retention-{workspace_id}"},
            )
            connection.execute(
                text(
                    """
                    INSERT INTO artifacts (
                        id, workspace_id, kind, storage_uri, sha256,
                        size_bytes, mime_type
                    ) VALUES (
                        :id, :workspace_id, 'retention-test', :storage_uri,
                        :sha256, 7, 'application/octet-stream'
                    )
                    """
                ),
                {
                    "id": artifact_id,
                    "workspace_id": workspace_id,
                    "storage_uri": "artifact://retention-test/aa/" + "a" * 64,
                    "sha256": "a" * 64,
                },
            )

        command.upgrade(config, "head")
        with engine.begin() as connection:
            inspector = inspect(connection)
            columns = {item["name"] for item in inspector.get_columns("artifacts")}
            assert {
                "content_expires_at",
                "content_deleted_at",
                "content_deleted_by",
                "content_deletion_reason",
            } <= columns
            indexes = {item["name"]: item for item in inspector.get_indexes("artifacts")}
            assert indexes["uq_artifacts_live_content"]["unique"] is True
            assert "ix_artifacts_retention_due" in indexes
            checks = {
                item["name"] for item in inspector.get_check_constraints("artifacts")
            }
            assert "ck_artifacts_content_tombstone_complete" in checks

            created_at, expires_at = connection.execute(
                text(
                    "SELECT created_at, content_expires_at "
                    "FROM artifacts WHERE id = :id"
                ),
                {"id": artifact_id},
            ).one()
            assert expires_at - created_at == timedelta(days=30)

        with pytest.raises(IntegrityError):
            with engine.begin() as connection:
                connection.execute(
                    text(
                        "UPDATE artifacts SET content_deleted_at = now() "
                        "WHERE id = :id"
                    ),
                    {"id": artifact_id},
                )

        with engine.begin() as connection:
            connection.execute(
                text(
                    """
                    UPDATE artifacts
                    SET content_deleted_at = now(),
                        content_deleted_by = 'migration-retention-test',
                        content_deletion_reason = 'RETENTION_EXPIRED'
                    WHERE id = :id
                    """
                ),
                {"id": artifact_id},
            )
            connection.execute(
                text(
                    """
                    INSERT INTO artifacts (
                        id, workspace_id, kind, storage_uri, sha256,
                        size_bytes, mime_type
                    ) VALUES (
                        :id, :workspace_id, 'retention-test', :storage_uri,
                        :sha256, 7, 'application/octet-stream'
                    )
                    """
                ),
                {
                    "id": replacement_id,
                    "workspace_id": workspace_id,
                    "storage_uri": "artifact://retention-test/aa/" + "a" * 64,
                    "sha256": "a" * 64,
                },
            )

        with pytest.raises(IntegrityError):
            with engine.begin() as connection:
                connection.execute(
                    text(
                        """
                        INSERT INTO artifacts (
                            id, workspace_id, kind, storage_uri, sha256,
                            size_bytes, mime_type
                        ) VALUES (
                            :id, :workspace_id, 'retention-test', :storage_uri,
                            :sha256, 7, 'application/octet-stream'
                        )
                        """
                    ),
                    {
                        "id": uuid.uuid4(),
                        "workspace_id": workspace_id,
                        "storage_uri": "artifact://retention-test/aa/" + "a" * 64,
                        "sha256": "a" * 64,
                    },
                )

        with engine.begin() as connection:
            connection.execute(
                text("DELETE FROM artifacts WHERE id = :id"),
                {"id": replacement_id},
            )
        command.downgrade(config, DAY6_HEAD)
        with engine.begin() as connection:
            inspector = inspect(connection)
            columns = {item["name"] for item in inspector.get_columns("artifacts")}
            assert "content_expires_at" not in columns
            uniques = {
                item["name"] for item in inspector.get_unique_constraints("artifacts")
            }
            assert "uq_artifacts_content" in uniques
            assert connection.scalar(
                text("SELECT count(*) FROM artifacts WHERE id = :id"),
                {"id": artifact_id},
            ) == 1
    finally:
        command.upgrade(config, "head")
        engine.dispose()
