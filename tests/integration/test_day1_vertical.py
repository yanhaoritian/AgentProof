from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, inspect, select

from agentproof.domain.enums import (
    GoldenSetState,
    JobState,
    TestCaseReviewState as CaseReviewState,
)
from agentproof.domain.state_machines import transition_case_review
from agentproof.application.approve_golden_set import approve_golden_set
from agentproof.infrastructure.audit import append_audit
from agentproof.infrastructure.db.models import (
    ApiIdempotencyKey,
    AuditLog,
    EvaluationRun,
    GoldenSetVersion,
    Job,
    Project,
    TargetVersion,
    TestCase as CaseModel,
)
from agentproof.infrastructure.db.session import SessionLocal, engine
from agentproof.infrastructure.jobs.postgres_queue import (
    JobLeaseLostError,
    heartbeat,
    lease_one,
    recover_expired_leases,
    release_due_retries,
)
from agentproof.seed_demo import seed_demo


pytestmark = pytest.mark.integration


def test_alembic_created_day1_schema() -> None:
    tables = set(inspect(engine).get_table_names())

    assert {
        "projects",
        "spec_versions",
        "golden_set_versions",
        "test_cases",
        "evaluation_runs",
        "jobs",
        "audit_logs",
        "api_idempotency_keys",
    } <= tables


def test_create_project_is_persistent_audited_and_idempotent(client: TestClient) -> None:
    payload = {
        "name": "Day 1 API Project",
        "description": "integration fixture",
        "application_purpose": "verify project creation",
        "target_users": ["developer"],
        "core_tasks": ["create project"],
    }
    headers = {"Idempotency-Key": "project-create-001", "X-Actor-Id": "integration-user"}

    first = client.post("/v1/projects", json=payload, headers=headers)
    replay = client.post("/v1/projects", json=payload, headers=headers)
    conflict = client.post(
        "/v1/projects",
        json={**payload, "description": "different request"},
        headers=headers,
    )

    assert first.status_code == 201, first.text
    assert replay.status_code == 201, replay.text
    assert replay.headers["Idempotency-Replayed"] == "true"
    assert replay.json()["id"] == first.json()["id"]
    assert conflict.status_code == 409

    with SessionLocal() as session:
        assert session.scalar(select(func.count(Project.id))) == 1
        assert session.scalar(select(func.count(ApiIdempotencyKey.id))) == 1
        audit = session.scalar(select(AuditLog).where(AuditLog.action == "project.created"))
        assert audit is not None
        assert audit.actor_id == "integration-user"


def test_demo_seed_is_idempotent_review_required_and_secret_free() -> None:
    with SessionLocal.begin() as session:
        first = seed_demo(session)
    with SessionLocal.begin() as session:
        replay = seed_demo(session)

    assert first.created is True
    assert replay.created is False
    assert replay.project_id == first.project_id
    assert first.case_count == 10

    with SessionLocal() as session:
        golden = session.get(GoldenSetVersion, uuid.UUID(first.golden_set_version_id))
        target = session.get(TargetVersion, uuid.UUID(first.target_version_id))
        cases = list(
            session.scalars(
                select(CaseModel).where(CaseModel.golden_set_version_id == golden.id)
            )
        )
        assert golden.state == GoldenSetState.REVIEW_REQUIRED.value
        assert len(cases) == 10
        assert target.secret_ref is None
        assert "url" not in target.config
        assert "key" not in target.config
        assert session.scalar(select(func.count(AuditLog.id))) >= 20
        spec_state_audits = list(
            session.scalars(
                select(AuditLog)
                .where(AuditLog.action == "spec_version.state_changed")
                .order_by(AuditLog.created_at, AuditLog.id)
            )
        )
        assert len(spec_state_audits) == 3
        assert {audit.after_state for audit in spec_state_audits} == {
            "NORMALIZING",
            "REVIEW_REQUIRED",
            "CONFIRMED",
        }
        assert all(audit.actor_type == "SYSTEM" for audit in spec_state_audits)
        assert all(
            audit.details["provenance"]
            == {
                "source_type": "BUILTIN_SYNTHETIC",
                "fixture_schema_version": "agentproof.supportdesk.seed.v1",
                "human_attested": False,
            }
            for audit in spec_state_audits
        )


def test_unapproved_golden_set_cannot_create_run(client: TestClient) -> None:
    seeded = _seed_and_optionally_approve(approve=False)

    response = _post_single_case_run(client, seeded, key="unapproved-run")

    assert response.status_code == 409
    assert "APPROVED" in response.json()["detail"]
    with SessionLocal() as session:
        assert session.scalar(select(func.count(EvaluationRun.id))) == 0
        assert session.scalar(select(func.count(Job.id))) == 0


def test_create_empty_result_run_and_ready_job_atomically(client: TestClient) -> None:
    seeded = _seed_and_optionally_approve(approve=True)

    first = _post_single_case_run(client, seeded, key="approved-run")
    replay = _post_single_case_run(client, seeded, key="approved-run")

    assert first.status_code == 202, first.text
    assert replay.status_code == 202, replay.text
    assert replay.headers["Idempotency-Replayed"] == "true"
    body = first.json()
    assert body["state"] == "QUEUED"
    assert len(body["job_ids"]) == 1

    with SessionLocal() as session:
        run = session.get(EvaluationRun, uuid.UUID(body["id"]))
        jobs = list(session.scalars(select(Job).where(Job.run_id == run.id)))
        assert run.state == "QUEUED"
        assert run.summary == {}
        assert len(jobs) == 1
        assert jobs[0].state == JobState.READY.value
        assert jobs[0].kind == "execute_case"
        assert jobs[0].payload_json["run_id"] == str(run.id)
        assert session.scalar(select(func.count(EvaluationRun.id))) == 1
        assert session.scalar(
            select(func.count(AuditLog.id)).where(
                AuditLog.entity_id == run.id,
                AuditLog.action.in_(["run.created", "run.queued"]),
            )
        ) == 2


def test_postgres_lease_skip_locked_heartbeat_and_recovery(client: TestClient) -> None:
    seeded = _seed_and_optionally_approve(approve=True)
    response = _post_single_case_run(client, seeded, key="lease-run")
    assert response.status_code == 202, response.text

    first_session = SessionLocal()
    second_session = SessionLocal()
    try:
        first_session.begin()
        leased = lease_one(
            first_session,
            owner="worker-a",
            allowed_kinds=["execute_case"],
            now=datetime.now(UTC) + timedelta(seconds=1),
        )
        assert leased is not None

        second_session.begin()
        skipped = lease_one(
            second_session,
            owner="worker-b",
            allowed_kinds=["execute_case"],
            now=datetime.now(UTC) + timedelta(seconds=1),
        )
        assert skipped is None
        second_session.commit()
        first_session.commit()
    finally:
        first_session.close()
        second_session.close()

    job_id = response.json()["job_ids"][0]
    with SessionLocal.begin() as session:
        with pytest.raises(JobLeaseLostError):
            heartbeat(session, job_id=uuid.UUID(job_id), owner="worker-b")

    with SessionLocal.begin() as session:
        heartbeat(session, job_id=uuid.UUID(job_id), owner="worker-a", lease_seconds=30)

    future = datetime.now(UTC) + timedelta(minutes=5)
    with SessionLocal.begin() as session:
        assert recover_expired_leases(session, scheduler_id="scheduler-test", now=future) == 1
        job = session.get(Job, uuid.UUID(job_id))
        assert job.state == JobState.RETRY_WAIT.value

    with SessionLocal.begin() as session:
        assert release_due_retries(session, scheduler_id="scheduler-test", now=future) == 1
        job = session.get(Job, uuid.UUID(job_id))
        assert job.state == JobState.READY.value
        actions = set(
            session.scalars(select(AuditLog.action).where(AuditLog.entity_id == job.id))
        )
        assert {"job.leased", "job.heartbeat", "job.lease_expired", "job.retry_ready"} <= actions


def _seed_and_optionally_approve(*, approve: bool) -> object:
    with SessionLocal.begin() as session:
        seeded = seed_demo(session)
        if approve:
            golden = session.get(GoldenSetVersion, uuid.UUID(seeded.golden_set_version_id))
            for case in session.scalars(
                select(CaseModel).where(CaseModel.golden_set_version_id == golden.id)
            ):
                case.review_status = transition_case_review(
                    CaseReviewState(case.review_status),
                    CaseReviewState.REVIEWED,
                ).value
                append_audit(
                    session,
                    workspace_id=session.get(Project, golden.project_id).workspace_id,
                    actor_type="HUMAN",
                    actor_id="integration-reviewer",
                    action="test_case.reviewed",
                    entity_type="test_case",
                    entity_id=case.id,
                    before_state="DRAFT",
                    after_state="REVIEWED",
                )
            approve_golden_set(
                session,
                golden_set_version_id=golden.id,
                submitted_checksum=golden.checksum,
                actor_id="integration-reviewer",
            )
    return seeded


def _post_single_case_run(client: TestClient, seeded: object, *, key: str):
    return client.post(
        f"/v1/projects/{seeded.project_id}/runs",
        headers={"Idempotency-Key": key, "X-Actor-Id": "integration-user"},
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
            "gate_policy": {
                "critical_case_pass_rate": 1.0,
                "overall_pass_rate": 0.9,
                "max_critical_regressions": 0,
                "max_infra_error_rate": 0.02,
            },
        },
    )
