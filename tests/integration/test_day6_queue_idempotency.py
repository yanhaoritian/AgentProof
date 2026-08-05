from __future__ import annotations

import json
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from threading import Barrier, Event

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select

from agentproof.api.schemas.evaluations import HumanReviewCreate
from agentproof.application.approve_golden_set import (
    GoldenSetApprovalError,
    approve_golden_set,
)
from agentproof.application.golden_workflow import (
    GoldenWorkflowError,
    approve_golden_set_version,
)
from agentproof.application.human_review_workflow import (
    HumanReviewWorkflowError,
    create_human_review,
)
from agentproof.application.spec_workflow import SpecWorkflowError, confirm_spec_version
from agentproof.infrastructure.db.models import (
    ApiIdempotencyKey,
    AuditLog,
    GoldenSetVersion,
    HumanReview,
    Job,
    Project,
    SpecVersion,
)
from agentproof.infrastructure.db.session import SessionLocal
from agentproof.infrastructure.audit import append_audit
from agentproof.infrastructure.idempotency import (
    IdempotencyConflictError,
    canonical_request_hash,
    find_stored_response,
    save_response,
)
from agentproof.infrastructure.jobs.postgres_queue import (
    JobLeaseLostError,
    heartbeat,
    lease_one,
    mark_failed,
    mark_succeeded,
    recover_expired_leases,
    release_due_retries,
)
from agentproof.seed_demo import seed_demo


pytestmark = pytest.mark.integration


def test_concurrent_first_api_write_returns_one_exact_project_response() -> None:
    from apps.api.main import app

    barrier = Barrier(2)
    payload = {
        "name": "Concurrent Day 6 Project",
        "description": "same request body",
        "application_purpose": "verify first-writer serialization",
        "target_users": ["developer"],
        "core_tasks": ["idempotent create"],
    }
    headers = {"Idempotency-Key": "day6-concurrent-project"}

    def post_project():
        with TestClient(app) as client:
            barrier.wait(timeout=5)
            return client.post("/v1/projects", json=payload, headers=headers)

    with ThreadPoolExecutor(max_workers=2) as executor:
        responses = list(executor.map(lambda _index: post_project(), range(2)))

    assert [response.status_code for response in responses] == [201, 201]
    assert responses[0].json() == responses[1].json()
    assert sorted(
        response.headers.get("Idempotency-Replayed", "false") for response in responses
    ) == ["false", "true"]
    with SessionLocal() as session:
        assert session.scalar(select(func.count(Project.id))) == 1
        assert session.scalar(select(func.count(ApiIdempotencyKey.id))) == 1
        assert session.scalar(
            select(func.count(AuditLog.id)).where(AuditLog.action == "project.created")
        ) == 1


@pytest.mark.parametrize(
    "unsafe_key",
    [
        "synthetic.owner@example.test",
        "ghp_abcdefghijklmnopqrstuvwxyz1234567890",
    ],
)
def test_idempotency_key_rejects_pii_and_secret_before_persistence(
    unsafe_key: str,
) -> None:
    from apps.api.main import app

    with TestClient(app) as client:
        response = client.post(
            "/v1/projects",
            headers={"Idempotency-Key": unsafe_key},
            json={
                "name": "Unsafe idempotency key",
                "description": "must roll back",
                "application_purpose": "security regression",
                "target_users": ["developer"],
                "core_tasks": ["reject unsafe key"],
            },
        )

    assert response.status_code == 409
    assert unsafe_key not in response.text
    with SessionLocal() as session:
        assert session.scalar(select(func.count(Project.id))) == 0
        assert session.scalar(select(func.count(ApiIdempotencyKey.id))) == 0


def test_sensitive_identity_cannot_reach_version_or_review_identifier_fields() -> None:
    with SessionLocal.begin() as session:
        seeded = seed_demo(session)
        project_id = uuid.UUID(seeded.project_id)
        spec = session.scalar(
            select(SpecVersion).where(SpecVersion.project_id == project_id)
        )
        golden = session.get(
            GoldenSetVersion,
            uuid.UUID(seeded.golden_set_version_id),
        )
        assert spec is not None and golden is not None
        spec_id = spec.id
        spec_checksum = spec.checksum
        original_confirmed_by = spec.confirmed_by
        golden_id = golden.id
        golden_checksum = golden.checksum
        original_approved_by = golden.approved_by

    with pytest.raises(SpecWorkflowError):
        with SessionLocal.begin() as session:
            confirm_spec_version(
                session,
                spec_version_id=spec_id,
                submitted_checksum=spec_checksum,
                idempotency_key="day6-sensitive-spec-actor",
                actor_id="13800138000",
                request_id=None,
            )

    with pytest.raises(GoldenWorkflowError):
        with SessionLocal.begin() as session:
            approve_golden_set_version(
                session,
                golden_set_version_id=golden_id,
                submitted_checksum=golden_checksum,
                idempotency_key="day6-sensitive-golden-actor",
                actor_id="approval.owner@example.test",
                request_id=None,
            )

    with pytest.raises(GoldenSetApprovalError):
        with SessionLocal.begin() as session:
            approve_golden_set(
                session,
                golden_set_version_id=golden_id,
                submitted_checksum=golden_checksum,
                actor_id="ghp_abcdefghijklmnopqrstuvwxyz1234567890",
            )

    with pytest.raises(HumanReviewWorkflowError):
        with SessionLocal.begin() as session:
            create_human_review(
                session,
                execution_id=uuid.uuid4(),
                command=HumanReviewCreate(
                    decision="AGREE",
                    reason="Synthetic security regression",
                ),
                idempotency_key="day6-sensitive-review-actor",
                operator_id="review.owner@example.test",
                request_id=None,
            )

    with SessionLocal() as session:
        spec = session.get(SpecVersion, spec_id)
        golden = session.get(GoldenSetVersion, golden_id)
        assert spec is not None and spec.confirmed_by == original_confirmed_by
        assert golden is not None and golden.approved_by == original_approved_by
        assert session.scalar(select(func.count(HumanReview.id))) == 0
        assert session.scalar(select(func.count(ApiIdempotencyKey.id))) == 0


def _workspace_id() -> uuid.UUID:
    with SessionLocal.begin() as session:
        seeded = seed_demo(session)
        project = session.get(Project, uuid.UUID(seeded.project_id))
        assert project is not None
        return project.workspace_id


def _job(*, workspace_id: uuid.UUID, dedupe_key: str, max_attempts: int = 2) -> uuid.UUID:
    with SessionLocal.begin() as session:
        job = Job(
            workspace_id=workspace_id,
            run_id=None,
            kind="normalize_spec",
            payload_json={"stage_version": "day6-test-v1"},
            state="READY",
            dedupe_key=dedupe_key,
            priority=100,
            attempt_count=0,
            max_attempts=max_attempts,
        )
        session.add(job)
        session.flush()
        return job.id


def test_expired_owner_cannot_heartbeat_or_ack_before_scheduler_recovery() -> None:
    workspace_id = _workspace_id()
    job_id = _job(workspace_id=workspace_id, dedupe_key="a" * 64)
    leased_at = datetime.now(UTC)
    expires_at = leased_at + timedelta(seconds=10)

    with SessionLocal.begin() as session:
        for unsafe_owner in (
            " ",
            "lease.owner@example.test",
            "ghp_abcdefghijklmnopqrstuvwxyz1234567890",
        ):
            with pytest.raises(ValueError):
                lease_one(
                    session,
                    owner=unsafe_owner,
                    allowed_kinds=("normalize_spec",),
                    now=leased_at,
                )
        with pytest.raises(ValueError):
            lease_one(
                session,
                owner="runner-invalid-duration",
                allowed_kinds=("normalize_spec",),
                lease_seconds=0,
                now=leased_at,
            )

    with SessionLocal.begin() as session:
        leased = lease_one(
            session,
            owner="runner-old",
            allowed_kinds=("normalize_spec",),
            lease_seconds=10,
            now=leased_at,
        )
        assert leased is not None and leased.id == job_id

    with SessionLocal.begin() as session:
        with pytest.raises(JobLeaseLostError):
            heartbeat(
                session,
                job_id=job_id,
                owner="runner-old",
                now=expires_at,
            )

    with SessionLocal.begin() as session:
        with pytest.raises(JobLeaseLostError):
            mark_succeeded(
                session,
                job_id=job_id,
                owner="runner-old",
                now=expires_at,
            )

    with SessionLocal.begin() as session:
        assert recover_expired_leases(
            session,
            scheduler_id="scheduler-day6",
            now=expires_at,
        ) == 1
        assert release_due_retries(
            session,
            scheduler_id="scheduler-day6",
            now=expires_at,
        ) == 1

    with SessionLocal.begin() as session:
        recovered = lease_one(
            session,
            owner="runner-new",
            allowed_kinds=("normalize_spec",),
            lease_seconds=10,
            now=expires_at,
        )
        assert recovered is not None and recovered.id == job_id
        assert recovered.attempt_count == 2
        mark_succeeded(
            session,
            job_id=job_id,
            owner="runner-new",
            now=expires_at + timedelta(seconds=1),
        )

    with SessionLocal() as session:
        job = session.get(Job, job_id)
        assert job is not None and job.state == "SUCCEEDED"
        actions = list(
            session.scalars(
                select(AuditLog.action)
                .where(AuditLog.entity_id == job_id)
                .order_by(AuditLog.created_at)
            )
        )
        assert actions == [
            "job.leased",
            "job.lease_expired",
            "job.retry_ready",
            "job.leased",
            "job.succeeded",
        ]


def test_job_failure_detail_is_redacted_before_persistence() -> None:
    workspace_id = _workspace_id()
    job_id = _job(workspace_id=workspace_id, dedupe_key="b" * 64)
    now = datetime.now(UTC)
    secret = "sk-proj-syntheticqueuefailuresecret"
    nested_secret = "ghp_abcdefghijklmnopqrstuvwxyz1234567890"
    email = "queue.owner@example.test"

    with SessionLocal.begin() as session:
        assert lease_one(
            session,
            owner="control-redaction",
            allowed_kinds=("normalize_spec",),
            now=now,
        ) is not None
        mark_failed(
            session,
            job_id=job_id,
            owner="control-redaction",
            error_code="PROVIDER_ERROR",
            error_detail=json.dumps(
                {
                    "Authorization": f"Bearer {secret}",
                    email: {"token": nested_secret},
                }
            ),
            now=now + timedelta(seconds=1),
        )

    with SessionLocal() as session:
        job = session.get(Job, job_id)
        assert job is not None
        assert secret not in (job.last_error_detail or "")
        assert nested_secret not in (job.last_error_detail or "")
        assert email not in (job.last_error_detail or "")
        assert "[REDACTED]" in (job.last_error_detail or "")
        assert "[REDACTED_EMAIL]" in (job.last_error_detail or "")


def test_audit_details_are_redacted_at_the_persistence_boundary() -> None:
    workspace_id = _workspace_id()
    secret = "ghp_abcdefghijklmnopqrstuvwxyz1234567890"
    request_email = "audit.request@example.test"
    entity_id = uuid.uuid4()

    with SessionLocal.begin() as session:
        append_audit(
            session,
            workspace_id=workspace_id,
            actor_type="SYSTEM",
            actor_id=secret,
            action="security.synthetic",
            entity_type="synthetic",
            entity_id=entity_id,
            request_id=request_email,
            details={
                "Authorization": f"Bearer {secret}",
                request_email: "synthetic request marker",
                "nested": {"token": secret, secret: "synthetic secret marker"},
            },
        )

    with SessionLocal() as session:
        audit = session.scalar(
            select(AuditLog).where(
                AuditLog.entity_id == entity_id,
                AuditLog.action == "security.synthetic",
            )
        )
        assert audit is not None
        assert secret not in audit.actor_id
        assert request_email not in (audit.request_id or "")
        assert audit.actor_id == "[REDACTED]"
        assert audit.request_id == "[REDACTED_EMAIL]"
        assert secret not in str(audit.details)
        assert audit.details == {
            "Authorization": "[REDACTED]",
            "[REDACTED_EMAIL]": "synthetic request marker",
            "nested": {
                "token": "[REDACTED]",
                "[REDACTED]": "synthetic secret marker",
            },
        }


def test_concurrent_idempotency_first_writer_blocks_then_replays_exact_response() -> None:
    workspace_id = _workspace_id()
    route_key = "POST /v1/projects/day6/runs"
    idempotency_key = "day6-concurrent-first-writer"
    request_hash = canonical_request_hash({"input": "same"})
    response_body = {"resource_id": str(uuid.uuid4()), "state": "QUEUED"}
    started = Event()
    completed = Event()

    first_session = SessionLocal()
    first_transaction = first_session.begin()
    try:
        assert find_stored_response(
            first_session,
            workspace_id=workspace_id,
            route_key=route_key,
            idempotency_key=idempotency_key,
            request_hash=request_hash,
        ) is None
        save_response(
            first_session,
            workspace_id=workspace_id,
            route_key=route_key,
            idempotency_key=idempotency_key,
            request_hash=request_hash,
            status_code=202,
            body=response_body,
        )

        def read_replay():
            started.set()
            try:
                with SessionLocal.begin() as session:
                    return find_stored_response(
                        session,
                        workspace_id=workspace_id,
                        route_key=route_key,
                        idempotency_key=idempotency_key,
                        request_hash=request_hash,
                    )
            finally:
                completed.set()

        with ThreadPoolExecutor(max_workers=1) as executor:
            future = executor.submit(read_replay)
            assert started.wait(timeout=2)
            assert not completed.wait(timeout=0.2)
            first_transaction.commit()
            replay = future.result(timeout=5)
    finally:
        if first_transaction.is_active:
            first_transaction.rollback()
        first_session.close()

    assert replay is not None
    assert replay.status_code == 202
    assert replay.body == response_body

    with SessionLocal.begin() as session:
        with pytest.raises(IdempotencyConflictError):
            find_stored_response(
                session,
                workspace_id=workspace_id,
                route_key=route_key,
                idempotency_key=idempotency_key,
                request_hash=canonical_request_hash({"input": "different"}),
            )
