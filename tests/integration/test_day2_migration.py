from __future__ import annotations

import json
import os
import uuid

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, text


@pytest.mark.integration
def test_day1_data_is_backfilled_and_day2_states_can_downgrade() -> None:
    database_url = os.environ["DATABASE_URL"]
    config = Config("alembic.ini")
    config.set_main_option("sqlalchemy.url", database_url)
    engine = create_engine(database_url)
    workspace_id = uuid.uuid4()
    project_id = uuid.uuid4()
    spec_id = uuid.uuid4()
    capability_id = uuid.uuid4()

    try:
        command.downgrade(config, "54eb261b35c3")
        structured = {
            "capabilities": [
                {
                    "capability_id": "CAP-LEGACY-NAME",
                    "name": "旧版能力名称",
                }
            ]
        }
        with engine.begin() as connection:
            connection.execute(
                text("INSERT INTO workspaces (id, name) VALUES (:id, :name)"),
                {"id": workspace_id, "name": f"legacy-{workspace_id}"},
            )
            connection.execute(
                text(
                    """
                    INSERT INTO projects (
                        id, workspace_id, name, description, application_purpose,
                        target_users, core_tasks, default_gate_policy
                    ) VALUES (
                        :id, :workspace_id, :name, '', '',
                        CAST('[]' AS jsonb), CAST('[]' AS jsonb), CAST('{}' AS jsonb)
                    )
                    """
                ),
                {"id": project_id, "workspace_id": workspace_id, "name": "legacy-project"},
            )
            connection.execute(
                text(
                    """
                    INSERT INTO spec_versions (
                        id, project_id, version_no, status, structured_spec, checksum
                    ) VALUES (
                        :id, :project_id, 1, 'DRAFT', CAST(:structured AS jsonb), :checksum
                    )
                    """
                ),
                {
                    "id": spec_id,
                    "project_id": project_id,
                    "structured": json.dumps(structured, ensure_ascii=False),
                    "checksum": "0" * 64,
                },
            )
            connection.execute(
                text(
                    """
                    INSERT INTO capabilities (
                        id, spec_version_id, stable_id, description, risk, priority, source_ref
                    ) VALUES (
                        :id, :spec_id, 'CAP-LEGACY-NAME', 'legacy', 'legacy-risk', 'HIGH', NULL
                    )
                    """
                ),
                {"id": capability_id, "spec_id": spec_id},
            )

        command.upgrade(config, "head")
        with engine.begin() as connection:
            assert connection.scalar(
                text("SELECT name FROM capabilities WHERE id = :id"), {"id": capability_id}
            ) == "旧版能力名称"
            connection.execute(
                text("UPDATE spec_versions SET status = 'CONFIRMED' WHERE id = :id"),
                {"id": spec_id},
            )

        command.downgrade(config, "54eb261b35c3")
        with engine.begin() as connection:
            assert connection.scalar(
                text("SELECT status FROM spec_versions WHERE id = :id"), {"id": spec_id}
            ) == "DRAFT"
    finally:
        command.upgrade(config, "head")
        engine.dispose()

