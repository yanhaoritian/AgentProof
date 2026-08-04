from __future__ import annotations

import os
import uuid

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, inspect, text


@pytest.mark.integration
def test_day2_demo_target_is_ready_after_day3_upgrade_and_schema_downgrades() -> None:
    database_url = os.environ["DATABASE_URL"]
    config = Config("alembic.ini")
    config.set_main_option("sqlalchemy.url", database_url)
    engine = create_engine(database_url)
    workspace_id = uuid.uuid4()
    project_id = uuid.uuid4()
    target_id = uuid.uuid4()
    target_version_id = uuid.uuid4()
    spec_id = uuid.uuid4()
    rubric_id = uuid.uuid4()
    golden_id = uuid.uuid4()
    case_id = uuid.uuid4()
    run_id = uuid.uuid4()
    job_id = uuid.uuid4()

    try:
        command.downgrade(config, "18ba20a1083f")
        with engine.begin() as connection:
            connection.execute(
                text("INSERT INTO workspaces (id, name) VALUES (:id, :name)"),
                {"id": workspace_id, "name": f"day2-{workspace_id}"},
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
                {"id": project_id, "workspace_id": workspace_id, "name": "day2-demo"},
            )
            connection.execute(
                text(
                    "INSERT INTO targets (id, project_id, name, adapter_type) "
                    "VALUES (:id, :project_id, 'legacy demo', 'DEMO')"
                ),
                {"id": target_id, "project_id": project_id},
            )
            connection.execute(
                text(
                    """
                    INSERT INTO target_versions (
                        id, target_id, version_no, name, config,
                        build_sha, secret_ref, endpoint_fingerprint
                    ) VALUES (
                        :id, :target_id, 1, 'legacy-v1', CAST('{}' AS jsonb),
                        NULL, NULL, NULL
                    )
                    """
                ),
                {"id": target_version_id, "target_id": target_id},
            )
            connection.execute(
                text(
                    """
                    INSERT INTO spec_versions (
                        id, project_id, version_no, status, structured_spec, checksum
                    ) VALUES (:id, :project_id, 1, 'DRAFT', '{}'::jsonb, :checksum)
                    """
                ),
                {"id": spec_id, "project_id": project_id, "checksum": "1" * 64},
            )
            connection.execute(
                text(
                    """
                    INSERT INTO rubric_versions (
                        id, spec_version_id, version_no, config, checksum
                    ) VALUES (:id, :spec_id, 1, '{}'::jsonb, :checksum)
                    """
                ),
                {"id": rubric_id, "spec_id": spec_id, "checksum": "2" * 64},
            )
            connection.execute(
                text(
                    """
                    INSERT INTO golden_set_versions (
                        id, project_id, spec_version_id, rubric_version_id,
                        version_no, name, state, checksum
                    ) VALUES (
                        :id, :project_id, :spec_id, :rubric_id,
                        1, 'legacy-golden', 'APPROVED', :checksum
                    )
                    """
                ),
                {
                    "id": golden_id,
                    "project_id": project_id,
                    "spec_id": spec_id,
                    "rubric_id": rubric_id,
                    "checksum": "3" * 64,
                },
            )
            connection.execute(
                text(
                    """
                    INSERT INTO test_cases (
                        id, golden_set_version_id, stable_key, suite_version,
                        mode, case_type, task, fixtures, expected, checker_plan,
                        rubric, severity, labels, requirement_ids, provenance, review_status
                    ) VALUES (
                        :id, :golden_id, 'legacy_case', 'v1', 'DEMO', 'rag',
                        '{}'::jsonb, '{}'::jsonb, '{}'::jsonb, '[]'::jsonb,
                        '[]'::jsonb, 'HIGH', '[]'::jsonb, '[]'::jsonb,
                        '{}'::jsonb, 'REVIEWED'
                    )
                    """
                ),
                {"id": case_id, "golden_id": golden_id},
            )
            connection.execute(
                text(
                    """
                    INSERT INTO evaluation_runs (
                        id, project_id, golden_set_version_id, target_version_id,
                        state, mode, limits, gate_policy, frozen_snapshot, summary
                    ) VALUES (
                        :id, :project_id, :golden_id, :target_version_id,
                        'QUEUED', 'DEMO', '{}'::jsonb, '{}'::jsonb, '{}'::jsonb, '{}'::jsonb
                    )
                    """
                ),
                {
                    "id": run_id,
                    "project_id": project_id,
                    "golden_id": golden_id,
                    "target_version_id": target_version_id,
                },
            )
            connection.execute(
                text(
                    """
                    INSERT INTO jobs (
                        id, workspace_id, run_id, kind, payload_json, state,
                        dedupe_key, priority, attempt_count, max_attempts
                    ) VALUES (
                        :id, :workspace_id, :run_id, 'execute_case',
                        jsonb_build_object(
                            'run_id', CAST(:run_text AS text),
                            'test_case_id', CAST(:case_text AS text),
                            'stable_key', 'legacy_case',
                            'stage_version', 'execute_case-day1-v1'
                        ),
                        'READY', :dedupe_key, 100, 0, 2
                    )
                    """
                ),
                {
                    "id": job_id,
                    "workspace_id": workspace_id,
                    "run_id": run_id,
                    "run_text": str(run_id),
                    "case_text": str(case_id),
                    "dedupe_key": "4" * 64,
                },
            )

        command.upgrade(config, "head")
        with engine.begin() as connection:
            row = connection.execute(
                text(
                    "SELECT state, last_validation, validated_at "
                    "FROM target_versions WHERE id = :id"
                ),
                {"id": target_version_id},
            ).one()
            assert row.state == "READY"
            assert row.last_validation == {"migrated_bundled_demo": True}
            assert row.validated_at is not None
            tables = set(inspect(connection).get_table_names())
            assert {"case_executions", "execution_attempts", "trace_events", "run_events"} <= tables
            execution = connection.execute(
                text(
                    "SELECT id, processing_state FROM case_executions "
                    "WHERE run_id = :run_id AND test_case_id = :case_id"
                ),
                {"run_id": run_id, "case_id": case_id},
            ).one()
            assert execution.processing_state == "PENDING"
            payload = connection.scalar(
                text("SELECT payload_json FROM jobs WHERE id = :id"), {"id": job_id}
            )
            assert payload["case_execution_id"] == str(execution.id)
            assert payload["stage_version"] == "execute_case-day3-v1"

        command.downgrade(config, "18ba20a1083f")
        with engine.begin() as connection:
            columns = {item["name"] for item in inspect(connection).get_columns("target_versions")}
            assert "state" not in columns
            assert "last_validation" not in columns
            tables = set(inspect(connection).get_table_names())
            assert "case_executions" not in tables
    finally:
        command.upgrade(config, "head")
        engine.dispose()


@pytest.mark.integration
def test_day3_reconciliation_repairs_an_early_development_schema() -> None:
    database_url = os.environ["DATABASE_URL"]
    config = Config("alembic.ini")
    config.set_main_option("sqlalchemy.url", database_url)
    engine = create_engine(database_url)

    try:
        command.upgrade(config, "head")
        command.downgrade(config, "3f4e9a1c2d7b")
        with engine.begin() as connection:
            connection.execute(
                text(
                    "ALTER TABLE case_executions "
                    "DROP CONSTRAINT IF EXISTS ck_case_executions_terminal_outcome_consistent"
                )
            )
            connection.execute(
                text("ALTER TABLE case_executions DROP COLUMN canonical_result")
            )
            connection.execute(
                text(
                    "ALTER TABLE trace_events "
                    "DROP CONSTRAINT IF EXISTS uq_trace_events_execution_event"
                )
            )
            connection.execute(
                text(
                    "ALTER TABLE trace_events "
                    "DROP CONSTRAINT IF EXISTS uq_trace_events_execution_trace_seq"
                )
            )
            connection.execute(
                text(
                    "ALTER TABLE trace_events "
                    "DROP CONSTRAINT IF EXISTS ck_trace_events_seq_positive"
                )
            )
            connection.execute(text("ALTER TABLE trace_events DROP COLUMN event_id"))
            connection.execute(
                text(
                    "ALTER TABLE trace_events ADD CONSTRAINT uq_trace_events_trace_seq "
                    "UNIQUE (trace_id, seq)"
                )
            )
            connection.execute(
                text(
                    "ALTER TABLE trace_events ADD CONSTRAINT "
                    "ck_trace_events_seq_nonnegative CHECK (seq >= 0)"
                )
            )

        command.upgrade(config, "head")
        with engine.begin() as connection:
            case_columns = {
                item["name"]
                for item in inspect(connection).get_columns("case_executions")
            }
            trace_columns = {
                item["name"]
                for item in inspect(connection).get_columns("trace_events")
            }
            case_checks = {
                item["name"]
                for item in inspect(connection).get_check_constraints(
                    "case_executions"
                )
            }
            trace_checks = {
                item["name"]
                for item in inspect(connection).get_check_constraints("trace_events")
            }
            trace_uniques = {
                item["name"]
                for item in inspect(connection).get_unique_constraints("trace_events")
            }
            assert "canonical_result" in case_columns
            assert "event_id" in trace_columns
            assert "ck_case_executions_terminal_outcome_consistent" in case_checks
            assert "ck_trace_events_seq_positive" in trace_checks
            assert "ck_trace_events_seq_nonnegative" not in trace_checks
            assert "uq_trace_events_execution_event" in trace_uniques
            assert "uq_trace_events_execution_trace_seq" in trace_uniques
            assert "uq_trace_events_trace_seq" not in trace_uniques
    finally:
        command.upgrade(config, "head")
        engine.dispose()
