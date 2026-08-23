from __future__ import annotations

import json
import uuid
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Iterable

from sqlalchemy import Select, select
from sqlalchemy.orm import Session

from agentproof.domain.enums import JobState
from agentproof.domain.state_machines import transition_job
from agentproof.infrastructure.audit import append_audit
from agentproof.infrastructure.db.models import Job
from agentproof.security.identifiers import (
    OpaqueIdentifierError,
    validate_opaque_identifier,
)
from agentproof.security.redaction import redact_text, redact_value


class JobLeaseLostError(RuntimeError):
    """A worker attempted to mutate a lease it no longer owns."""


def _now() -> datetime:
    return datetime.now(UTC)


def _redact_error_detail(value: str) -> str:
    text = str(value)
    try:
        decoded = json.loads(text)
    except (json.JSONDecodeError, TypeError):
        return redact_text(text)
    if not isinstance(decoded, (dict, list)):
        return redact_text(text)
    return json.dumps(
        redact_value(decoded),
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )


def lease_one(
    session: Session,
    *,
    owner: str,
    allowed_kinds: Iterable[str],
    lease_seconds: int = 90,
    now: datetime | None = None,
) -> Job | None:
    try:
        owner = validate_opaque_identifier(owner, label="lease owner")
    except OpaqueIdentifierError as exc:
        raise ValueError(str(exc)) from exc
    if lease_seconds <= 0:
        raise ValueError("lease_seconds must be positive")
    kinds = tuple(allowed_kinds)
    if not kinds:
        return None
    timestamp = now or _now()
    statement: Select[tuple[Job]] = (
        select(Job)
        .where(
            Job.state == JobState.READY.value,
            Job.run_after <= timestamp,
            Job.kind.in_(kinds),
        )
        .order_by(Job.priority.asc(), Job.run_after.asc(), Job.created_at.asc())
        .with_for_update(skip_locked=True)
        .limit(1)
    )
    job = session.scalar(statement)
    if job is None:
        return None

    previous = JobState(job.state)
    job.state = transition_job(previous, JobState.LEASED).value
    job.lease_owner = owner
    job.lease_until = timestamp + timedelta(seconds=lease_seconds)
    job.heartbeat_at = timestamp
    job.attempt_count += 1
    append_audit(
        session,
        workspace_id=job.workspace_id,
        actor_type="WORKER",
        actor_id=owner,
        action="job.leased",
        entity_type="job",
        entity_id=job.id,
        before_state=previous.value,
        after_state=job.state,
        details={"lease_until": job.lease_until.isoformat(), "attempt_count": job.attempt_count},
    )
    session.flush()
    return job


def heartbeat(
    session: Session,
    *,
    job_id: uuid.UUID,
    owner: str,
    lease_seconds: int = 90,
    now: datetime | None = None,
) -> Job:
    timestamp = now or _now()
    if lease_seconds <= 0:
        raise ValueError("lease_seconds must be positive")
    job = _owned_leased_job(
        session,
        job_id=job_id,
        owner=owner,
        now=timestamp,
    )
    job.heartbeat_at = timestamp
    job.lease_until = timestamp + timedelta(seconds=lease_seconds)
    append_audit(
        session,
        workspace_id=job.workspace_id,
        actor_type="WORKER",
        actor_id=owner,
        action="job.heartbeat",
        entity_type="job",
        entity_id=job.id,
        before_state=job.state,
        after_state=job.state,
        details={"lease_until": job.lease_until.isoformat()},
    )
    session.flush()
    return job


def mark_succeeded(
    session: Session,
    *,
    job_id: uuid.UUID,
    owner: str,
    now: datetime | None = None,
) -> Job:
    job = _owned_leased_job(session, job_id=job_id, owner=owner, now=now)
    previous = JobState(job.state)
    job.state = transition_job(previous, JobState.SUCCEEDED).value
    _clear_lease(job)
    append_audit(
        session,
        workspace_id=job.workspace_id,
        actor_type="WORKER",
        actor_id=owner,
        action="job.succeeded",
        entity_type="job",
        entity_id=job.id,
        before_state=previous.value,
        after_state=job.state,
    )
    session.flush()
    return job


def mark_failed(
    session: Session,
    *,
    job_id: uuid.UUID,
    owner: str,
    error_code: str,
    error_detail: str,
    retry_delay_seconds: int = 5,
    retryable: bool = True,
    now: datetime | None = None,
) -> Job:
    timestamp = now or _now()
    job = _owned_leased_job(
        session,
        job_id=job_id,
        owner=owner,
        now=timestamp,
    )
    previous = JobState(job.state)
    terminal = not retryable or job.attempt_count >= job.max_attempts
    target = JobState.DEAD if terminal else JobState.RETRY_WAIT
    job.state = transition_job(previous, target).value
    job.last_error_code = redact_text(str(error_code))[:100]
    job.last_error_detail = _redact_error_detail(error_detail)[:4_000]
    job.run_after = timestamp + timedelta(seconds=max(retry_delay_seconds, 0))
    _clear_lease(job)
    append_audit(
        session,
        workspace_id=job.workspace_id,
        actor_type="WORKER",
        actor_id=owner,
        action="job.dead" if terminal else "job.retry_scheduled",
        entity_type="job",
        entity_id=job.id,
        before_state=previous.value,
        after_state=job.state,
        details={"error_code": job.last_error_code},
    )
    session.flush()
    return job


def recover_expired_leases(
    session: Session,
    *,
    scheduler_id: str,
    now: datetime | None = None,
    limit: int = 100,
    on_dead: Callable[[Session, Job, str], None] | None = None,
) -> int:
    timestamp = now or _now()
    jobs = list(
        session.scalars(
            select(Job)
            .where(Job.state == JobState.LEASED.value, Job.lease_until <= timestamp)
            .order_by(Job.lease_until.asc())
            .with_for_update(skip_locked=True)
            .limit(limit)
        )
    )
    for job in jobs:
        previous = JobState(job.state)
        target = JobState.DEAD if job.attempt_count >= job.max_attempts else JobState.RETRY_WAIT
        job.state = transition_job(previous, target).value
        job.last_error_code = "LEASE_EXPIRED"
        job.last_error_detail = "worker lease expired before terminal acknowledgement"
        job.run_after = timestamp
        _clear_lease(job)
        append_audit(
            session,
            workspace_id=job.workspace_id,
            actor_type="SCHEDULER",
            actor_id=scheduler_id,
            action="job.dead" if target is JobState.DEAD else "job.lease_expired",
            entity_type="job",
            entity_id=job.id,
            before_state=previous.value,
            after_state=job.state,
            details={"error_code": "LEASE_EXPIRED"},
        )
        if target is JobState.DEAD and on_dead is not None:
            on_dead(session, job, scheduler_id)
    session.flush()
    return len(jobs)


def release_due_retries(
    session: Session, *, scheduler_id: str, now: datetime | None = None, limit: int = 100
) -> int:
    timestamp = now or _now()
    jobs = list(
        session.scalars(
            select(Job)
            .where(Job.state == JobState.RETRY_WAIT.value, Job.run_after <= timestamp)
            .order_by(Job.run_after.asc())
            .with_for_update(skip_locked=True)
            .limit(limit)
        )
    )
    for job in jobs:
        previous = JobState(job.state)
        job.state = transition_job(previous, JobState.READY).value
        append_audit(
            session,
            workspace_id=job.workspace_id,
            actor_type="SCHEDULER",
            actor_id=scheduler_id,
            action="job.retry_ready",
            entity_type="job",
            entity_id=job.id,
            before_state=previous.value,
            after_state=job.state,
        )
    session.flush()
    return len(jobs)


def _owned_leased_job(
    session: Session,
    *,
    job_id: uuid.UUID,
    owner: str,
    now: datetime | None = None,
) -> Job:
    timestamp = now or _now()
    job = session.scalar(select(Job).where(Job.id == job_id).with_for_update())
    if (
        job is None
        or job.state != JobState.LEASED.value
        or job.lease_owner != owner
        or job.lease_until is None
        or job.lease_until <= timestamp
    ):
        raise JobLeaseLostError(f"worker does not own active lease for job {job_id}")
    return job


def _clear_lease(job: Job) -> None:
    job.lease_owner = None
    job.lease_until = None
    job.heartbeat_at = None
