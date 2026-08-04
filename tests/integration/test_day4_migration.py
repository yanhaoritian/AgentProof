from __future__ import annotations

import json
import os
import uuid
from typing import Any

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import Connection, create_engine, inspect, text
from sqlalchemy.exc import IntegrityError


DAY3_HEAD = "6b7d2c9e4a10"


def _alembic_config() -> Config:
    config = Config("alembic.ini")
    config.set_main_option("sqlalchemy.url", os.environ["DATABASE_URL"])
    return config


def _seed_case_execution(connection: Connection, *, label: str) -> uuid.UUID:
    workspace_id = uuid.uuid4()
    project_id = uuid.uuid4()
    target_id = uuid.uuid4()
    target_version_id = uuid.uuid4()
    spec_id = uuid.uuid4()
    rubric_id = uuid.uuid4()
    golden_id = uuid.uuid4()
    case_id = uuid.uuid4()
    run_id = uuid.uuid4()
    execution_id = uuid.uuid4()

    connection.execute(
        text("INSERT INTO workspaces (id, name) VALUES (:id, :name)"),
        {"id": workspace_id, "name": f"day4-{label}-{workspace_id}"},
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
        {"id": project_id, "workspace_id": workspace_id, "name": f"project-{label}"},
    )
    connection.execute(
        text(
            """
            INSERT INTO targets (id, project_id, name, adapter_type)
            VALUES (:id, :project_id, :name, 'DEMO')
            """
        ),
        {"id": target_id, "project_id": project_id, "name": f"target-{label}"},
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
        {"id": target_version_id, "target_id": target_id},
    )
    connection.execute(
        text(
            """
            INSERT INTO spec_versions (
                id, project_id, version_no, status, structured_spec, checksum
            ) VALUES (:id, :project_id, 1, 'CONFIRMED', '{}'::jsonb, :checksum)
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
                1, 'golden-v1', 'APPROVED', :checksum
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
                :id, :golden_id, :stable_key, 'p0-1.0.0', 'DEMO', 'rag',
                '{}'::jsonb, '{}'::jsonb, '{}'::jsonb, '[]'::jsonb,
                '[]'::jsonb, 'CRITICAL', '[]'::jsonb, '[]'::jsonb,
                '{}'::jsonb, 'REVIEWED'
            )
            """
        ),
        {"id": case_id, "golden_id": golden_id, "stable_key": f"day4_{label}"},
    )
    connection.execute(
        text(
            """
            INSERT INTO evaluation_runs (
                id, project_id, golden_set_version_id, target_version_id,
                state, mode, limits, gate_policy, frozen_snapshot, summary
            ) VALUES (
                :id, :project_id, :golden_id, :target_version_id,
                'CHECKING', 'DEMO', '{}'::jsonb, '{}'::jsonb, '{}'::jsonb, '{}'::jsonb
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
            INSERT INTO case_executions (
                id, run_id, test_case_id, processing_state, outcome,
                canonical_result, tool_calls, retrieved_documents, usage,
                delivery_status
            ) VALUES (
                :id, :run_id, :case_id, 'CAPTURED', NULL,
                '{}'::jsonb, '[]'::jsonb, '[]'::jsonb, '{}'::jsonb,
                'DELIVERED'
            )
            """
        ),
        {"id": execution_id, "run_id": run_id, "case_id": case_id},
    )
    return execution_id


def _checker_values(case_execution_id: uuid.UUID, **overrides: Any) -> dict[str, Any]:
    values: dict[str, Any] = {
        "id": uuid.uuid4(),
        "case_execution_id": case_execution_id,
        "checker_key": "critical_citation",
        "checker_type": "citation_exists",
        "checker_version": "builtin-v1",
        "status": "PASS",
        "severity": "CRITICAL",
        "score": 1.0,
        "reason_code": "CITATION_EXISTS",
        "metrics": json.dumps({"checked": 1}),
        "evidence_event_ids": json.dumps([str(uuid.uuid4())]),
        "evidence_source_ids": json.dumps(["DOC-001#CHUNK-001"]),
    }
    values.update(overrides)
    return values


def _insert_checker(connection: Connection, values: dict[str, Any]) -> None:
    connection.execute(
        text(
            """
            INSERT INTO checker_results (
                id, case_execution_id, checker_key, checker_type, checker_version,
                status, severity, score, reason_code, metrics,
                evidence_event_ids, evidence_source_ids
            ) VALUES (
                :id, :case_execution_id, :checker_key, :checker_type, :checker_version,
                :status, :severity, :score, :reason_code, CAST(:metrics AS jsonb),
                CAST(:evidence_event_ids AS jsonb), CAST(:evidence_source_ids AS jsonb)
            )
            """
        ),
        values,
    )


def _judge_values(case_execution_id: uuid.UUID, **overrides: Any) -> dict[str, Any]:
    decision = {
        "criterion_id": "semantic_faithfulness",
        "score": 4,
        "verdict": "pass",
        "evidence_event_ids": [],
        "evidence_source_ids": ["DOC-001#CHUNK-001"],
        "confidence": 0.95,
        "reason_summary": "候选回答与冻结证据一致。",
    }
    values: dict[str, Any] = {
        "id": uuid.uuid4(),
        "case_execution_id": case_execution_id,
        "criterion_id": "semantic_faithfulness",
        "status": "SUCCEEDED",
        "verdict": "pass",
        "score": 4,
        "confidence": 0.95,
        "reason_summary": "候选回答与冻结证据一致。",
        "evidence_event_ids": json.dumps([]),
        "evidence_source_ids": json.dumps(["DOC-001#CHUNK-001"]),
        "provider": "template",
        "model": "offline-v1",
        "model_parameters": json.dumps({"temperature": 0.0}),
        "prompt_sha256": "a" * 64,
        "raw_result": json.dumps(decision),
        "structured_result": json.dumps(decision),
        "usage": json.dumps({"input_tokens": 0, "output_tokens": 0}),
        "attempts": 1,
        "evaluator_fingerprint": "b" * 64,
        "cache_key": "c" * 64,
        "requires_human_review": False,
        "evaluator_error_code": None,
        "evaluator_error_detail": None,
    }
    values.update(overrides)
    return values


def _insert_judge(connection: Connection, values: dict[str, Any]) -> None:
    connection.execute(
        text(
            """
            INSERT INTO judge_results (
                id, case_execution_id, criterion_id, status, verdict, score,
                confidence, reason_summary, evidence_event_ids, evidence_source_ids,
                provider, model, model_parameters, prompt_sha256, raw_result,
                structured_result, usage, attempts, evaluator_fingerprint,
                cache_key, requires_human_review, evaluator_error_code,
                evaluator_error_detail
            ) VALUES (
                :id, :case_execution_id, :criterion_id, :status, :verdict, :score,
                :confidence, :reason_summary, CAST(:evidence_event_ids AS jsonb),
                CAST(:evidence_source_ids AS jsonb), :provider, :model,
                CAST(:model_parameters AS jsonb), :prompt_sha256,
                CAST(:raw_result AS jsonb), CAST(:structured_result AS jsonb),
                CAST(:usage AS jsonb), :attempts, :evaluator_fingerprint,
                :cache_key, :requires_human_review, :evaluator_error_code,
                :evaluator_error_detail
            )
            """
        ),
        values,
    )


@pytest.mark.integration
def test_day4_clean_upgrade_creates_result_tables_and_named_constraints() -> None:
    config = _alembic_config()
    engine = create_engine(os.environ["DATABASE_URL"])

    try:
        command.downgrade(config, DAY3_HEAD)
        with engine.begin() as connection:
            tables = set(inspect(connection).get_table_names())
            assert {"checker_results", "judge_results", "human_reviews"}.isdisjoint(tables)

        command.upgrade(config, "head")
        with engine.begin() as connection:
            inspector = inspect(connection)
            tables = set(inspector.get_table_names())
            assert {"checker_results", "judge_results", "human_reviews"} <= tables

            checker_uniques = {
                item["name"] for item in inspector.get_unique_constraints("checker_results")
            }
            judge_uniques = {
                item["name"] for item in inspector.get_unique_constraints("judge_results")
            }
            assert "uq_checker_results_execution_version_key" in checker_uniques
            assert "uq_judge_results_execution_cache_key" in judge_uniques
            assert "uq_judge_results_execution_criterion_evaluator" in judge_uniques

            for table_name in ("checker_results", "judge_results", "human_reviews"):
                foreign_keys = inspector.get_foreign_keys(table_name)
                assert any(
                    item["constrained_columns"] == ["case_execution_id"]
                    and item["referred_table"] == "case_executions"
                    for item in foreign_keys
                )
                indexes = {item["name"] for item in inspector.get_indexes(table_name)}
                assert f"ix_{table_name}_case_execution_id" in indexes
    finally:
        command.upgrade(config, "head")
        engine.dispose()


@pytest.mark.integration
def test_day4_result_constraints_cache_scope_and_append_only_records() -> None:
    engine = create_engine(os.environ["DATABASE_URL"])
    with engine.begin() as connection:
        execution_id = _seed_case_execution(connection, label="primary")
        other_execution_id = _seed_case_execution(connection, label="cache-reuse")
        checker = _checker_values(execution_id)
        judge = _judge_values(execution_id)
        _insert_checker(connection, checker)
        _insert_judge(connection, judge)
        connection.execute(
            text(
                """
                INSERT INTO human_reviews (
                    id, case_execution_id, automatic_source, original_verdict,
                    original_result, decision, operator_id, reason, review_round,
                    evidence_event_ids, evidence_source_ids
                ) VALUES (
                    :id, :case_execution_id, 'COMBINED', 'PASS',
                    CAST(:original_result AS jsonb), 'AGREE', :operator_id,
                    :reason, 1, CAST(:event_ids AS jsonb), CAST(:source_ids AS jsonb)
                )
                """
            ),
            {
                "id": uuid.uuid4(),
                "case_execution_id": execution_id,
                "original_result": json.dumps(
                    {"checker_result_id": str(checker["id"]), "judge_result_id": str(judge["id"])}
                ),
                "operator_id": "reviewer-day4",
                "reason": "自动判定与冻结证据一致。",
                "event_ids": checker["evidence_event_ids"],
                "source_ids": judge["evidence_source_ids"],
            },
        )

        # A cache key identifies identical Judge input/configuration. It is
        # unique per CaseExecution but intentionally reusable by another Case.
        cached_copy = _judge_values(
            other_execution_id,
            cache_key=judge["cache_key"],
            evaluator_fingerprint=judge["evaluator_fingerprint"],
        )
        _insert_judge(connection, cached_copy)

    invalid_checkers = (
        _checker_values(execution_id, status="UNKNOWN", checker_key="bad_status"),
        _checker_values(execution_id, score=1.5, checker_key="bad_score"),
        _checker_values(
            execution_id,
            evidence_event_ids=json.dumps({"not": "an-array"}),
            checker_key="bad_evidence",
        ),
    )
    for invalid in invalid_checkers:
        with pytest.raises(IntegrityError):
            with engine.begin() as connection:
                _insert_checker(connection, invalid)

    invalid_judges = (
        _judge_values(
            execution_id,
            id=uuid.uuid4(),
            criterion_id="bad_score",
            cache_key="d" * 64,
            score=5,
        ),
        _judge_values(
            execution_id,
            id=uuid.uuid4(),
            criterion_id="bad_state",
            cache_key="e" * 64,
            status="UNKNOWN",
        ),
        _judge_values(
            execution_id,
            id=uuid.uuid4(),
            criterion_id="missing_evidence",
            cache_key="f" * 64,
            evidence_event_ids=json.dumps([]),
            evidence_source_ids=json.dumps([]),
        ),
        _judge_values(
            execution_id,
            id=uuid.uuid4(),
            criterion_id="unreviewed_evaluator_error",
            cache_key="0" * 64,
            status="EVALUATOR_ERROR",
            verdict="abstain",
            score=0,
            confidence=0.0,
            evidence_event_ids=json.dumps([]),
            evidence_source_ids=json.dumps([]),
            evaluator_error_code="INVALID_JUDGE_OUTPUT",
            requires_human_review=False,
        ),
    )
    for invalid in invalid_judges:
        with pytest.raises(IntegrityError):
            with engine.begin() as connection:
                _insert_judge(connection, invalid)

    duplicate_cache = _judge_values(
        execution_id,
        id=uuid.uuid4(),
        criterion_id="semantic_completeness",
        cache_key=judge["cache_key"],
    )
    with pytest.raises(IntegrityError):
        with engine.begin() as connection:
            _insert_judge(connection, duplicate_cache)

    with pytest.raises(IntegrityError):
        with engine.begin() as connection:
            connection.execute(
                text("UPDATE checker_results SET status = 'FAIL' WHERE id = :id"),
                {"id": checker["id"]},
            )
    with pytest.raises(IntegrityError):
        with engine.begin() as connection:
            connection.execute(
                text("UPDATE judge_results SET score = 0 WHERE id = :id"),
                {"id": judge["id"]},
            )
    with pytest.raises(IntegrityError):
        with engine.begin() as connection:
            connection.execute(
                text(
                    "UPDATE human_reviews SET decision = 'UNCERTAIN' "
                    "WHERE case_execution_id = :case_execution_id"
                ),
                {"case_execution_id": execution_id},
            )

    with pytest.raises(IntegrityError):
        with engine.begin() as connection:
            connection.execute(
                text(
                    """
                    INSERT INTO human_reviews (
                        id, case_execution_id, automatic_source, original_verdict,
                        original_result, decision, operator_id, reason, review_round
                    ) VALUES (
                        :id, :case_execution_id, 'RULE', 'FAIL', '{}'::jsonb,
                        'MAYBE', 'reviewer-invalid', 'invalid decision', 1
                    )
                    """
                ),
                {"id": uuid.uuid4(), "case_execution_id": execution_id},
            )

    with engine.begin() as connection:
        assert connection.scalar(
            text("SELECT status FROM checker_results WHERE id = :id"),
            {"id": checker["id"]},
        ) == "PASS"
        assert connection.scalar(
            text("SELECT score FROM judge_results WHERE id = :id"),
            {"id": judge["id"]},
        ) == 4
        review = connection.execute(
            text(
                "SELECT original_verdict, decision, operator_id, reviewed_at "
                "FROM human_reviews WHERE case_execution_id = :case_execution_id"
            ),
            {"case_execution_id": execution_id},
        ).one()
        assert review.original_verdict == "PASS"
        assert review.decision == "AGREE"
        assert review.operator_id == "reviewer-day4"
        assert review.reviewed_at is not None
    engine.dispose()


@pytest.mark.integration
def test_day4_downgrade_removes_only_day4_tables_and_preserves_day3_data() -> None:
    config = _alembic_config()
    engine = create_engine(os.environ["DATABASE_URL"])

    try:
        command.upgrade(config, "head")
        with engine.begin() as connection:
            execution_id = _seed_case_execution(connection, label="downgrade")
            _insert_checker(connection, _checker_values(execution_id))
            _insert_judge(connection, _judge_values(execution_id))

        command.downgrade(config, DAY3_HEAD)
        with engine.begin() as connection:
            tables = set(inspect(connection).get_table_names())
            assert {"checker_results", "judge_results", "human_reviews"}.isdisjoint(tables)
            assert connection.scalar(
                text("SELECT count(*) FROM case_executions WHERE id = :id"),
                {"id": execution_id},
            ) == 1
    finally:
        command.upgrade(config, "head")
        engine.dispose()
