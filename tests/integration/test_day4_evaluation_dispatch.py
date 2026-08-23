from __future__ import annotations

import uuid

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from agentproof.application.approve_golden_set import approve_golden_set
from agentproof.application.runner_processor import mark_dead_runner_resource
from agentproof.domain.enums import CaseExecutionState, EvaluationRunState, JobState
from agentproof.domain.enums import TestCaseReviewState as ReviewState
from agentproof.domain.state_machines import (
    transition_case_review,
    transition_job,
)
from agentproof.infrastructure.db.models import (
    AuditLog,
    CaseExecution,
    EvaluationRun,
    GoldenSetVersion,
    Job,
    RunEvent,
    TestCase as CaseModel,
)
from agentproof.infrastructure.db.session import SessionLocal
from agentproof.seed_demo import seed_demo


pytestmark = pytest.mark.integration


def _approved_seed() -> object:
    with SessionLocal.begin() as session:
        seeded = seed_demo(session)
        golden = session.get(GoldenSetVersion, uuid.UUID(seeded.golden_set_version_id))
        assert golden is not None
        cases = list(
            session.scalars(
                select(CaseModel).where(CaseModel.golden_set_version_id == golden.id)
            )
        )
        for case in cases:
            case.review_status = transition_case_review(
                ReviewState(case.review_status), ReviewState.REVIEWED
            ).value
        approve_golden_set(
            session,
            golden_set_version_id=golden.id,
            submitted_checksum=golden.checksum,
            actor_id="day4-dispatch-reviewer",
        )
        return seeded


def test_runner_dead_all_terminal_cases_advance_without_checker_jobs(
    client: TestClient,
) -> None:
    seeded = _approved_seed()
    response = client.post(
        f"/v1/projects/{seeded.project_id}/runs",
        headers={"Idempotency-Key": "day4-all-terminal-run"},
        json={
            "golden_set_version_id": seeded.golden_set_version_id,
            "target_version_id": seeded.target_version_id,
            "mode": "DEMO",
            "limits": {
                "max_cases": 1,
                "max_concurrency": 1,
                "case_timeout_ms": 20_000,
                "budget_units": 10_000,
            },
        },
    )
    assert response.status_code == 202, response.text
    payload = response.json()
    run_id = uuid.UUID(payload["id"])
    execution_id = uuid.UUID(payload["case_execution_ids"][0])
    job_id = uuid.UUID(payload["job_ids"][0])

    with SessionLocal.begin() as session:
        run = session.scalar(
            select(EvaluationRun)
            .where(EvaluationRun.id == run_id)
            .with_for_update()
        )
        execution = session.scalar(
            select(CaseExecution)
            .where(CaseExecution.id == execution_id)
            .with_for_update()
        )
        job = session.scalar(select(Job).where(Job.id == job_id).with_for_update())
        assert run is not None and execution is not None and job is not None

        job.state = transition_job(JobState(job.state), JobState.LEASED).value
        job.attempt_count = job.max_attempts
        job.lease_owner = "expired-runner"
        job.state = transition_job(JobState(job.state), JobState.DEAD).value

        mark_dead_runner_resource(session, job, "scheduler-day4-test")

    with SessionLocal() as session:
        run = session.get(EvaluationRun, run_id)
        execution = session.get(CaseExecution, execution_id)
        checker_jobs = list(
            session.scalars(
                select(Job).where(Job.run_id == run_id, Job.kind == "run_checkers")
            )
        )
        diagnosis_jobs = list(
            session.scalars(
                select(Job).where(Job.run_id == run_id, Job.kind == "diagnose_case")
            )
        )
        events = list(
            session.scalars(
                select(RunEvent)
                .where(RunEvent.run_id == run_id)
                .order_by(RunEvent.event_no)
            )
        )
        transition_audits = list(
            session.scalars(
                select(AuditLog).where(
                    AuditLog.entity_id == run_id,
                    AuditLog.action.in_(
                        [
                            "run.capture_completed",
                            "run.checking_completed",
                            "run.judging_skipped",
                        ]
                    ),
                )
            )
        )

        assert run is not None and execution is not None
        assert execution.processing_state == CaseExecutionState.TERMINAL.value
        assert execution.outcome == "EVALUATOR_ERROR"
        assert run.state == EvaluationRunState.DIAGNOSING.value
        assert checker_jobs == []
        assert len(diagnosis_jobs) == 1
        assert diagnosis_jobs[0].state == JobState.READY.value
        assert diagnosis_jobs[0].payload_json["case_execution_id"] == str(execution.id)
        event_types = [event.event_type for event in events]
        assert "run.checkers_dispatched" in event_types
        assert "run.checking_completed" in event_types
        assert "run.judging_skipped" in event_types
        assert "run.diagnoses_dispatched" in event_types
        dispatched = next(
            event for event in events if event.event_type == "run.checkers_dispatched"
        )
        assert dispatched.data["job_count"] == 0

        audit_by_action = {audit.action: audit for audit in transition_audits}
        assert {
            action: (audit.before_state, audit.after_state)
            for action, audit in audit_by_action.items()
        } == {
            "run.capture_completed": ("RUNNING", "CHECKING"),
            "run.checking_completed": ("CHECKING", "JUDGING"),
            "run.judging_skipped": ("JUDGING", "DIAGNOSING"),
        }
