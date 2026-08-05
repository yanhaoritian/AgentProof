from __future__ import annotations

import asyncio
import os
import uuid
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import inspect, select

from agentproof.application.create_run import (
    RETRYABLE_CASE_OUTCOMES,
    RETRYABLE_EFFECTIVE_OUTCOMES,
)
from agentproof.config import Settings
from agentproof.day7_demo import drain_demo_run, run_day7_demo
from agentproof.infrastructure.db.models import (
    AuditLog,
    CaseExecution,
    EvaluationRun,
    Job,
    Report,
    TestCase as CaseModel,
)
from agentproof.infrastructure.db.session import SessionLocal, engine


pytestmark = pytest.mark.integration
TEST_ONLY_REVIEWER_ACTOR_ID = "test-only-retry-reviewer"


def test_retry_unknown_run_is_not_a_precondition_conflict(client: TestClient) -> None:
    unknown_run_id = uuid.uuid4()

    response = client.post(
        f"/v1/runs/{unknown_run_id}/retry",
        headers={"Idempotency-Key": "retry-missing-run"},
    )

    assert response.status_code == 404
    assert response.json() == {"detail": "run not found"}


def test_retry_lineage_column_and_constraints_are_migrated() -> None:
    inspector = inspect(engine)
    columns = {column["name"] for column in inspector.get_columns("evaluation_runs")}
    foreign_keys = {
        key["name"]: key for key in inspector.get_foreign_keys("evaluation_runs")
    }
    unique_constraints = {
        item["name"]: item for item in inspector.get_unique_constraints("evaluation_runs")
    }
    check_constraints = {
        item["name"]: item for item in inspector.get_check_constraints("evaluation_runs")
    }

    assert "retry_of_run_id" in columns
    assert (
        foreign_keys["fk_evaluation_runs_retry_of_run_id_evaluation_runs"][
            "referred_table"
        ]
        == "evaluation_runs"
    )
    assert unique_constraints["uq_evaluation_runs_retry_of_run_id"]["column_names"] == [
        "retry_of_run_id"
    ]
    assert "ck_evaluation_runs_retry_not_self" in check_constraints


def test_retry_creates_one_idempotent_failed_case_child_without_mutating_source(
    client: TestClient,
    tmp_path: Path,
) -> None:
    settings = Settings(
        database_url=os.environ["DATABASE_URL"],
        artifact_root=tmp_path / "artifacts",
        public_base_url="http://agentproof.test",
        agentproof_code_sha="retry-e2e-test-sha",
        agentproof_image_digest="retry-e2e-test-image",
    )
    evidence, _ = asyncio.run(
        run_day7_demo(
            acknowledge_synthetic_fixture_review=True,
            fixture_reviewer_actor_id=TEST_ONLY_REVIEWER_ACTOR_ID,
            repetitions=1,
            output_root=tmp_path / "evidence",
            settings=settings,
        )
    )
    source_id = uuid.UUID(evidence["baseline"]["run_id"])

    with SessionLocal() as session:
        source = session.get(EvaluationRun, source_id)
        assert source is not None and source.state == "COMPLETED"
        source_snapshot = dict(source.frozen_snapshot)
        source_summary = dict(source.summary)
        source_rows = list(
            session.execute(
                select(CaseExecution.id, CaseExecution.test_case_id, CaseExecution.outcome)
                .where(CaseExecution.run_id == source_id)
                .order_by(CaseExecution.id)
            )
        )
        expected_case_ids = {
            test_case_id
            for _, test_case_id, outcome in source_rows
            if outcome in RETRYABLE_CASE_OUTCOMES
        }
        assert expected_case_ids
        assert any(outcome == "PASS" for _, _, outcome in source_rows)

    headers = {
        "Idempotency-Key": "manual-failed-case-retry-v1",
        "X-Actor-Id": "retry-test-operator",
        "X-Request-Id": "retry-test-request",
    }
    created = client.post(f"/v1/runs/{source_id}/retry", headers=headers)
    assert created.status_code == 202, created.text
    body = created.json()
    child_id = uuid.UUID(body["id"])
    assert body["state"] == "QUEUED"
    assert body["baseline_run_id"] == str(source_id)
    assert body["retry_of_run_id"] == str(source_id)

    replay = client.post(f"/v1/runs/{source_id}/retry", headers=headers)
    assert replay.status_code == 202
    assert replay.headers["Idempotency-Replayed"] == "true"
    assert replay.json() == body

    duplicate = client.post(
        f"/v1/runs/{source_id}/retry",
        headers={**headers, "Idempotency-Key": "manual-failed-case-retry-v2"},
    )
    assert duplicate.status_code == 409
    assert duplicate.json()["detail"] == "this Run already has a manual retry"

    with SessionLocal() as session:
        source = session.get(EvaluationRun, source_id)
        child = session.get(EvaluationRun, child_id)
        assert source is not None and child is not None
        assert source.frozen_snapshot == source_snapshot
        assert source.summary == source_summary
        assert source.retry_of_run_id is None
        unchanged_rows = list(
            session.execute(
                select(CaseExecution.id, CaseExecution.test_case_id, CaseExecution.outcome)
                .where(CaseExecution.run_id == source_id)
                .order_by(CaseExecution.id)
            )
        )
        assert unchanged_rows == source_rows

        child_case_ids = set(
            session.scalars(
                select(CaseExecution.test_case_id).where(
                    CaseExecution.run_id == child_id
                )
            )
        )
        child_keys = set(
            session.scalars(
                select(CaseModel.stable_key)
                .join(CaseExecution, CaseExecution.test_case_id == CaseModel.id)
                .where(CaseExecution.run_id == child_id)
            )
        )
        jobs = list(session.scalars(select(Job).where(Job.run_id == child_id)))
        audits = list(
            session.scalars(
                select(AuditLog).where(
                    AuditLog.entity_id == child_id,
                    AuditLog.action.in_(["run.retry_created", "run.queued"]),
                )
            )
        )

        assert child.retry_of_run_id == source_id
        assert child.baseline_run_id == source_id
        assert child_case_ids == expected_case_ids
        assert set(child.frozen_snapshot["selected_case_stable_keys"]) == child_keys
        assert child.frozen_snapshot["manual_retry"] == {
            "schema_version": "agentproof.manual-retry.v1",
            "source_run_id": str(source_id),
            "selection_basis": "frozen_effective_verdict",
            "eligible_effective_outcomes": sorted(RETRYABLE_EFFECTIVE_OUTCOMES),
            "selected_case_count": len(expected_case_ids),
        }
        assert len(jobs) == len(expected_case_ids)
        assert all(job.kind == "execute_case" and job.state == "READY" for job in jobs)
        assert all(job.max_attempts == 2 for job in jobs)
        assert len(audits) == 2

    asyncio.run(drain_demo_run(child_id, settings=settings))
    nested = client.post(
        f"/v1/runs/{child_id}/retry",
        headers={**headers, "Idempotency-Key": "nested-manual-retry"},
    )
    assert nested.status_code == 409
    assert nested.json()["detail"] == "a manual retry Run cannot be retried again"
    with SessionLocal() as session:
        child = session.get(EvaluationRun, child_id)
        report = session.scalar(select(Report).where(Report.run_id == child_id))
        jobs = list(session.scalars(select(Job).where(Job.run_id == child_id)))
        assert child is not None and child.state == "COMPLETED"
        assert report is not None and report.report_version == "0.2"
        assert all(job.state == "SUCCEEDED" for job in jobs)


def test_ambiguous_delivery_and_non_failures_are_not_manual_retry_candidates() -> None:
    assert RETRYABLE_CASE_OUTCOMES == {
        "FAIL",
        "TARGET_ERROR",
        "TARGET_TIMEOUT",
        "EVALUATOR_ERROR",
        "INCONCLUSIVE_TRACE",
    }
    assert "AMBIGUOUS_DELIVERY" not in RETRYABLE_CASE_OUTCOMES
    assert "INVALID_CASE" not in RETRYABLE_CASE_OUTCOMES
    assert "PASS" not in RETRYABLE_CASE_OUTCOMES
