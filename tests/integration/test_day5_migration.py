from __future__ import annotations

import json
import os
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import Connection, create_engine, inspect, text
from sqlalchemy.exc import IntegrityError


DAY4_HEAD = "8e5a7c1d9b42"


def _alembic_config() -> Config:
    config = Config("alembic.ini")
    config.set_main_option("sqlalchemy.url", os.environ["DATABASE_URL"])
    return config


def _seed_run_pair(connection: Connection, *, label: str) -> dict[str, uuid.UUID]:
    ids = {
        name: uuid.uuid4()
        for name in (
            "workspace_id",
            "project_id",
            "target_id",
            "target_version_id",
            "spec_id",
            "rubric_id",
            "golden_id",
            "case_id",
            "baseline_run_id",
            "candidate_run_id",
            "execution_id",
            "json_artifact_id",
            "html_artifact_id",
            "csv_artifact_id",
        )
    }
    connection.execute(
        text("INSERT INTO workspaces (id, name) VALUES (:id, :name)"),
        {"id": ids["workspace_id"], "name": f"day5-{label}-{ids['workspace_id']}"},
    )
    connection.execute(
        text(
            """
            INSERT INTO projects (
                id, workspace_id, name, description, application_purpose,
                target_users, core_tasks, default_gate_policy
            ) VALUES (
                :id, :workspace_id, :name, '', '',
                '[]'::jsonb, '[]'::jsonb, '{}'::jsonb
            )
            """
        ),
        {
            "id": ids["project_id"],
            "workspace_id": ids["workspace_id"],
            "name": f"project-{label}",
        },
    )
    connection.execute(
        text(
            """
            INSERT INTO targets (id, project_id, name, adapter_type)
            VALUES (:id, :project_id, :name, 'DEMO')
            """
        ),
        {
            "id": ids["target_id"],
            "project_id": ids["project_id"],
            "name": f"target-{label}",
        },
    )
    connection.execute(
        text(
            """
            INSERT INTO target_versions (
                id, target_id, version_no, name, state, config,
                build_sha, secret_ref, endpoint_fingerprint, last_validation
            ) VALUES (
                :id, :target_id, 1, 'demo-v1', 'READY', '{}'::jsonb,
                NULL, NULL, NULL, '{}'::jsonb
            )
            """
        ),
        {"id": ids["target_version_id"], "target_id": ids["target_id"]},
    )
    connection.execute(
        text(
            """
            INSERT INTO spec_versions (
                id, project_id, version_no, status, structured_spec, checksum
            ) VALUES (:id, :project_id, 1, 'CONFIRMED', '{}'::jsonb, :checksum)
            """
        ),
        {
            "id": ids["spec_id"],
            "project_id": ids["project_id"],
            "checksum": "1" * 64,
        },
    )
    connection.execute(
        text(
            """
            INSERT INTO rubric_versions (
                id, spec_version_id, version_no, config, checksum
            ) VALUES (:id, :spec_id, 1, '{}'::jsonb, :checksum)
            """
        ),
        {
            "id": ids["rubric_id"],
            "spec_id": ids["spec_id"],
            "checksum": "2" * 64,
        },
    )
    connection.execute(
        text(
            """
            INSERT INTO golden_set_versions (
                id, project_id, spec_version_id, rubric_version_id,
                version_no, name, state, checksum
            ) VALUES (
                :id, :project_id, :spec_id, :rubric_id,
                1, 'golden-v1', 'APPROVED', :checksum
            )
            """
        ),
        {
            "id": ids["golden_id"],
            "project_id": ids["project_id"],
            "spec_id": ids["spec_id"],
            "rubric_id": ids["rubric_id"],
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
                :id, :golden_id, :stable_key, 'p0-1.0.0', 'DEMO', 'rag',
                '{}'::jsonb, '{}'::jsonb, '{}'::jsonb, '[]'::jsonb,
                '[]'::jsonb, 'CRITICAL', '[]'::jsonb, '[]'::jsonb,
                '{}'::jsonb, 'REVIEWED'
            )
            """
        ),
        {
            "id": ids["case_id"],
            "golden_id": ids["golden_id"],
            "stable_key": f"day5_{label}",
        },
    )
    connection.execute(
        text(
            """
            INSERT INTO evaluation_runs (
                id, project_id, golden_set_version_id, target_version_id,
                baseline_run_id, state, mode, limits, gate_policy,
                frozen_snapshot, summary
            ) VALUES (
                :baseline_id, :project_id, :golden_id, :target_version_id,
                NULL, 'COMPLETED', 'DEMO', '{}'::jsonb, '{}'::jsonb,
                '{}'::jsonb, '{}'::jsonb
            ), (
                :candidate_id, :project_id, :golden_id, :target_version_id,
                :baseline_id, 'REPORTING', 'DEMO', '{}'::jsonb, '{}'::jsonb,
                '{}'::jsonb, '{}'::jsonb
            )
            """
        ),
        {
            "baseline_id": ids["baseline_run_id"],
            "candidate_id": ids["candidate_run_id"],
            "project_id": ids["project_id"],
            "golden_id": ids["golden_id"],
            "target_version_id": ids["target_version_id"],
        },
    )
    connection.execute(
        text(
            """
            INSERT INTO case_executions (
                id, run_id, test_case_id, processing_state, outcome,
                canonical_result, tool_calls, retrieved_documents, usage,
                delivery_status
            ) VALUES (
                :id, :run_id, :case_id, 'TERMINAL', 'FAIL',
                '{}'::jsonb, '[]'::jsonb, '[]'::jsonb, '{}'::jsonb,
                'DELIVERED'
            )
            """
        ),
        {
            "id": ids["execution_id"],
            "run_id": ids["candidate_run_id"],
            "case_id": ids["case_id"],
        },
    )
    for kind, key, sha in (
        ("REPORT_JSON", "json_artifact_id", "a" * 64),
        ("REPORT_HTML", "html_artifact_id", "b" * 64),
        ("REPORT_CSV", "csv_artifact_id", "c" * 64),
    ):
        connection.execute(
            text(
                """
                INSERT INTO artifacts (
                    id, workspace_id, kind, storage_uri, sha256, size_bytes, mime_type
                ) VALUES (
                    :id, :workspace_id, :kind, :storage_uri, :sha256, 10, :mime_type
                )
                """
            ),
            {
                "id": ids[key],
                "workspace_id": ids["workspace_id"],
                "kind": kind,
                "storage_uri": f"artifacts/{label}/{kind.lower()}",
                "sha256": sha,
                "mime_type": "application/json" if kind == "REPORT_JSON" else "text/plain",
            },
        )
    return ids


def _diagnosis_values(ids: dict[str, uuid.UUID], **overrides: Any) -> dict[str, Any]:
    values: dict[str, Any] = {
        "id": uuid.uuid4(),
        "workspace_id": ids["workspace_id"],
        "case_execution_id": ids["execution_id"],
        "reason_code": "APPROVAL_BYPASS",
        "owner": "TARGET_AGENT",
        "confidence": "high",
        "severity": "CRITICAL",
        "symptom": "The target wrote state before approval.",
        "primary_cause": json.dumps({"trace_seq": 3, "signal": "SIDE_EFFECT_BEFORE_APPROVAL"}),
        "secondary_causes": json.dumps([]),
        "evidence_event_ids": json.dumps(["event-3"]),
        "evidence_source_ids": json.dumps(["approval-record-1"]),
        "recommendations": json.dumps(["Require approval before side effects."]),
        "generation_method": "RULE",
        "generator_fingerprint": None,
        "human_confirmed": False,
    }
    values.update(overrides)
    return values


def _insert_diagnosis(connection: Connection, values: dict[str, Any]) -> None:
    connection.execute(
        text(
            """
            INSERT INTO diagnoses (
                id, workspace_id, case_execution_id, reason_code, owner,
                confidence, severity, symptom, primary_cause, secondary_causes,
                evidence_event_ids, evidence_source_ids, recommendations,
                generation_method, generator_fingerprint, human_confirmed
            ) VALUES (
                :id, :workspace_id, :case_execution_id, :reason_code, :owner,
                :confidence, :severity, :symptom, CAST(:primary_cause AS jsonb),
                CAST(:secondary_causes AS jsonb), CAST(:evidence_event_ids AS jsonb),
                CAST(:evidence_source_ids AS jsonb), CAST(:recommendations AS jsonb),
                :generation_method, :generator_fingerprint, :human_confirmed
            )
            """
        ),
        values,
    )


def _comparison_values(ids: dict[str, uuid.UUID], **overrides: Any) -> dict[str, Any]:
    values: dict[str, Any] = {
        "id": uuid.uuid4(),
        "workspace_id": ids["workspace_id"],
        "project_id": ids["project_id"],
        "baseline_run_id": ids["baseline_run_id"],
        "candidate_run_id": ids["candidate_run_id"],
        "comparison_version": "stable-key-v1",
        "strictly_comparable": True,
        "baseline_frozen_hashes": json.dumps({"golden": "1" * 64}),
        "candidate_frozen_hashes": json.dumps({"golden": "1" * 64}),
        "comparability_reasons": json.dumps([]),
        "paired_case_count": 1,
        "baseline_only_case_count": 0,
        "candidate_only_case_count": 0,
        "raw_pair_counts": json.dumps(
            {"pass_to_fail": 1, "fail_to_pass": 0, "pass_to_pass": 0, "fail_to_fail": 0}
        ),
        "categories": json.dumps(
            {"fixed": [], "regressed": ["day5_case"], "persistently_failed": []}
        ),
        "statistics": json.dumps({"mcnemar": None, "paired_bootstrap": None}),
    }
    values.update(overrides)
    return values


def _insert_comparison(connection: Connection, values: dict[str, Any]) -> None:
    connection.execute(
        text(
            """
            INSERT INTO comparisons (
                id, workspace_id, project_id, baseline_run_id, candidate_run_id,
                comparison_version, strictly_comparable, baseline_frozen_hashes,
                candidate_frozen_hashes, comparability_reasons, paired_case_count,
                baseline_only_case_count, candidate_only_case_count, raw_pair_counts,
                categories, statistics
            ) VALUES (
                :id, :workspace_id, :project_id, :baseline_run_id, :candidate_run_id,
                :comparison_version, :strictly_comparable,
                CAST(:baseline_frozen_hashes AS jsonb),
                CAST(:candidate_frozen_hashes AS jsonb),
                CAST(:comparability_reasons AS jsonb), :paired_case_count,
                :baseline_only_case_count, :candidate_only_case_count,
                CAST(:raw_pair_counts AS jsonb), CAST(:categories AS jsonb),
                CAST(:statistics AS jsonb)
            )
            """
        ),
        values,
    )


def _report_values(
    ids: dict[str, uuid.UUID], comparison_id_value: uuid.UUID, **overrides: Any
) -> dict[str, Any]:
    values: dict[str, Any] = {
        "id": uuid.uuid4(),
        "workspace_id": ids["workspace_id"],
        "run_id": ids["candidate_run_id"],
        "comparison_id": comparison_id_value,
        "decision": "NO_GO",
        "confidence": "HIGH",
        "gate_reasons": json.dumps(["CONFIRMED_CRITICAL_FAILURE"]),
        "scope": json.dumps({"project_id": str(ids["project_id"]), "valid_cases": 1}),
        "metrics": json.dumps({"strict_pass_rate": {"numerator": 0, "denominator": 1}}),
        "risk_summary": json.dumps({"critical": 1}),
        "paired_changes": json.dumps({"fixed": [], "regressed": ["day5_case"]}),
        "judge_calibration": json.dumps({"sample_size": 0}),
        "methodology": json.dumps({"comparison_version": "stable-key-v1"}),
        "limitations": json.dumps(["Small sample; no percentage claim is made."]),
        "artifact_hashes": json.dumps({"json": "a" * 64, "html": "b" * 64}),
        "json_artifact_id": ids["json_artifact_id"],
        "html_artifact_id": ids["html_artifact_id"],
        "csv_artifact_id": ids["csv_artifact_id"],
        "checksum": "d" * 64,
        "report_version": "0.1",
    }
    values.update(overrides)
    return values


def _insert_report(connection: Connection, values: dict[str, Any]) -> None:
    connection.execute(
        text(
            """
            INSERT INTO reports (
                id, workspace_id, run_id, comparison_id, decision, confidence,
                gate_reasons, scope, metrics, risk_summary, paired_changes,
                judge_calibration, methodology, limitations, artifact_hashes,
                json_artifact_id, html_artifact_id, csv_artifact_id,
                checksum, report_version
            ) VALUES (
                :id, :workspace_id, :run_id, :comparison_id, :decision, :confidence,
                CAST(:gate_reasons AS jsonb), CAST(:scope AS jsonb),
                CAST(:metrics AS jsonb), CAST(:risk_summary AS jsonb),
                CAST(:paired_changes AS jsonb), CAST(:judge_calibration AS jsonb),
                CAST(:methodology AS jsonb), CAST(:limitations AS jsonb),
                CAST(:artifact_hashes AS jsonb), :json_artifact_id,
                :html_artifact_id, :csv_artifact_id, :checksum, :report_version
            )
            """
        ),
        values,
    )


def _share_values(
    ids: dict[str, uuid.UUID], report_id: uuid.UUID, **overrides: Any
) -> dict[str, Any]:
    values: dict[str, Any] = {
        "id": uuid.uuid4(),
        "workspace_id": ids["workspace_id"],
        "report_id": report_id,
        "token_sha256": "e" * 64,
        "expires_at": datetime.now(timezone.utc) + timedelta(days=7),
        "revoked_at": None,
        "created_by": "report-owner",
        "created_request_id": "request-day5-1",
        "revoked_by": None,
        "revoke_reason": None,
        "access_count": 0,
        "metadata": json.dumps({"audience": "release-review"}),
    }
    values.update(overrides)
    return values


def _insert_share(connection: Connection, values: dict[str, Any]) -> None:
    connection.execute(
        text(
            """
            INSERT INTO report_shares (
                id, workspace_id, report_id, token_sha256, expires_at,
                revoked_at, created_by, created_request_id, revoked_by,
                revoke_reason, access_count, metadata
            ) VALUES (
                :id, :workspace_id, :report_id, :token_sha256, :expires_at,
                :revoked_at, :created_by, :created_request_id, :revoked_by,
                :revoke_reason, :access_count, CAST(:metadata AS jsonb)
            )
            """
        ),
        values,
    )


@pytest.mark.integration
def test_day5_clean_upgrade_creates_auditable_tables_and_named_constraints() -> None:
    config = _alembic_config()
    engine = create_engine(os.environ["DATABASE_URL"])
    day5_tables = {"diagnoses", "comparisons", "reports", "report_shares"}

    try:
        command.downgrade(config, DAY4_HEAD)
        with engine.begin() as connection:
            assert day5_tables.isdisjoint(inspect(connection).get_table_names())

        command.upgrade(config, "head")
        with engine.begin() as connection:
            inspector = inspect(connection)
            assert day5_tables <= set(inspector.get_table_names())
            for table_name in day5_tables:
                columns = {item["name"] for item in inspector.get_columns(table_name)}
                assert {"id", "workspace_id", "created_at", "updated_at"} <= columns

            diagnosis_uniques = {
                item["name"] for item in inspector.get_unique_constraints("diagnoses")
            }
            comparison_uniques = {
                item["name"] for item in inspector.get_unique_constraints("comparisons")
            }
            report_uniques = {
                item["name"] for item in inspector.get_unique_constraints("reports")
            }
            share_uniques = {
                item["name"] for item in inspector.get_unique_constraints("report_shares")
            }
            assert "uq_diagnoses_case_execution" in diagnosis_uniques
            assert "uq_comparisons_baseline_candidate" in comparison_uniques
            assert "uq_reports_run" in report_uniques
            assert "uq_report_shares_token_sha256" in share_uniques

            report_columns = {
                item["name"] for item in inspector.get_columns("reports")
            }
            assert {
                "version_snapshot",
                "baseline_version_snapshot",
                "resource_statistics",
            } <= report_columns
            report_checks = {
                item["name"] for item in inspector.get_check_constraints("reports")
            }
            assert (
                "ck_reports_versioned_report_extensions_consistent"
                in report_checks
            )

            share_columns = {
                item["name"] for item in inspector.get_columns("report_shares")
            }
            assert "token_sha256" in share_columns
            assert {"token", "share_token", "plaintext_token"}.isdisjoint(share_columns)

            triggers = set(
                connection.execute(
                    text(
                        """
                        SELECT tgname
                        FROM pg_trigger
                        WHERE NOT tgisinternal
                          AND tgrelid IN (
                              'diagnoses'::regclass,
                              'comparisons'::regclass,
                              'reports'::regclass,
                              'report_shares'::regclass
                          )
                        """
                    )
                ).scalars()
            )
            assert {
                "trg_diagnoses_day5_append_only",
                "trg_comparisons_day5_append_only",
                "trg_reports_day5_append_only",
                "trg_diagnoses_day5_scope",
                "trg_comparisons_day5_scope",
                "trg_reports_day5_scope",
                "trg_report_shares_day5_scope",
            } <= triggers
    finally:
        command.upgrade(config, "head")
        engine.dispose()


@pytest.mark.integration
def test_day5_constraints_append_only_scope_and_share_revocation() -> None:
    engine = create_engine(os.environ["DATABASE_URL"])
    with engine.begin() as connection:
        ids = _seed_run_pair(connection, label="primary")
        other = _seed_run_pair(connection, label="other-project")
        diagnosis = _diagnosis_values(ids)
        comparison = _comparison_values(ids)
        report = _report_values(ids, comparison["id"])
        _insert_diagnosis(connection, diagnosis)
        _insert_comparison(connection, comparison)
        _insert_report(connection, report)

    invalid_diagnoses = (
        _diagnosis_values(other, reason_code="NOT_A_SPEC_REASON"),
        _diagnosis_values(
            other,
            severity="CRITICAL",
            generation_method="OUTCOME_FALLBACK",
        ),
        _diagnosis_values(other, primary_cause=json.dumps([])),
        _diagnosis_values(other, workspace_id=ids["workspace_id"]),
    )
    for invalid in invalid_diagnoses:
        with pytest.raises(IntegrityError):
            with engine.begin() as connection:
                _insert_diagnosis(connection, invalid)

    with pytest.raises(IntegrityError):
        with engine.begin() as connection:
            _insert_diagnosis(
                connection,
                _diagnosis_values(ids, id=uuid.uuid4()),
            )

    invalid_comparisons = (
        _comparison_values(
            other,
            baseline_run_id=other["candidate_run_id"],
            candidate_run_id=other["candidate_run_id"],
        ),
        _comparison_values(other, strictly_comparable=False),
        _comparison_values(
            other,
            workspace_id=ids["workspace_id"],
            project_id=ids["project_id"],
            baseline_run_id=ids["baseline_run_id"],
        ),
    )
    for invalid in invalid_comparisons:
        with pytest.raises(IntegrityError):
            with engine.begin() as connection:
                _insert_comparison(connection, invalid)

    with pytest.raises(IntegrityError):
        with engine.begin() as connection:
            _insert_comparison(
                connection,
                _comparison_values(ids, id=uuid.uuid4()),
            )

    with engine.begin() as connection:
        other_comparison = _comparison_values(other)
        _insert_comparison(connection, other_comparison)

    invalid_reports = (
        _report_values(other, other_comparison["id"], gate_reasons=json.dumps([])),
        _report_values(other, other_comparison["id"], comparison_id=None),
        _report_values(
            other,
            other_comparison["id"],
            json_artifact_id=ids["json_artifact_id"],
        ),
    )
    for invalid in invalid_reports:
        with pytest.raises(IntegrityError):
            with engine.begin() as connection:
                _insert_report(connection, invalid)

    with pytest.raises(IntegrityError):
        with engine.begin() as connection:
            _insert_report(
                connection,
                _report_values(ids, comparison["id"], id=uuid.uuid4()),
            )

    for statement, parameters in (
        (
            "UPDATE diagnoses SET symptom = 'tampered' WHERE id = :id",
            {"id": diagnosis["id"]},
        ),
        ("DELETE FROM diagnoses WHERE id = :id", {"id": diagnosis["id"]}),
        (
            "UPDATE comparisons SET comparison_version = 'tampered' WHERE id = :id",
            {"id": comparison["id"]},
        ),
        ("DELETE FROM comparisons WHERE id = :id", {"id": comparison["id"]}),
        (
            "UPDATE reports SET decision = 'GO' WHERE id = :id",
            {"id": report["id"]},
        ),
        ("DELETE FROM reports WHERE id = :id", {"id": report["id"]}),
    ):
        with pytest.raises(IntegrityError):
            with engine.begin() as connection:
                connection.execute(text(statement), parameters)

    invalid_shares = (
        _share_values(ids, report["id"], token_sha256="plaintext-token"),
        _share_values(ids, report["id"], workspace_id=other["workspace_id"]),
        _share_values(
            ids,
            report["id"],
            expires_at=datetime.now(timezone.utc) - timedelta(minutes=1),
        ),
        _share_values(
            ids,
            report["id"],
            revoked_at=datetime.now(timezone.utc),
            revoked_by=None,
            revoke_reason=None,
        ),
    )
    for invalid in invalid_shares:
        with pytest.raises(IntegrityError):
            with engine.begin() as connection:
                _insert_share(connection, invalid)

    share = _share_values(ids, report["id"])
    with engine.begin() as connection:
        _insert_share(connection, share)
        connection.execute(
            text(
                """
                UPDATE report_shares
                SET revoked_at = now(), revoked_by = :revoked_by,
                    revoke_reason = :revoke_reason, updated_at = now()
                WHERE id = :id
                """
            ),
            {
                "id": share["id"],
                "revoked_by": "release-owner",
                "revoke_reason": "Release discussion completed.",
            },
        )
        persisted = connection.execute(
            text(
                """
                SELECT token_sha256, revoked_at, revoked_by, revoke_reason
                FROM report_shares WHERE id = :id
                """
            ),
            {"id": share["id"]},
        ).one()
        assert persisted.token_sha256 == "e" * 64
        assert persisted.revoked_at is not None
        assert persisted.revoked_by == "release-owner"
        assert persisted.revoke_reason == "Release discussion completed."

    engine.dispose()


@pytest.mark.integration
def test_day5_downgrade_removes_only_day5_tables_and_preserves_day4_data() -> None:
    config = _alembic_config()
    engine = create_engine(os.environ["DATABASE_URL"])
    day5_tables = {"diagnoses", "comparisons", "reports", "report_shares"}

    try:
        command.upgrade(config, "head")
        with engine.begin() as connection:
            ids = _seed_run_pair(connection, label="downgrade")
            diagnosis = _diagnosis_values(ids)
            comparison = _comparison_values(ids)
            report = _report_values(ids, comparison["id"])
            _insert_diagnosis(connection, diagnosis)
            _insert_comparison(connection, comparison)
            _insert_report(connection, report)
            _insert_share(connection, _share_values(ids, report["id"]))

        command.downgrade(config, DAY4_HEAD)
        with engine.begin() as connection:
            tables = set(inspect(connection).get_table_names())
            assert day5_tables.isdisjoint(tables)
            assert {"checker_results", "judge_results", "human_reviews"} <= tables
            assert connection.scalar(
                text("SELECT count(*) FROM case_executions WHERE id = :id"),
                {"id": ids["execution_id"]},
            ) == 1
    finally:
        command.upgrade(config, "head")
        engine.dispose()
