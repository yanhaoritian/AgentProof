from __future__ import annotations

import hashlib
import uuid
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from agentproof.application.run_events import append_run_event
from agentproof.domain.enums import CaseExecutionState, EvaluationRunState, JobState
from agentproof.domain.state_machines import transition_run
from agentproof.infrastructure.audit import append_audit
from agentproof.infrastructure.db.models import CaseExecution, EvaluationRun, Job


CHECKER_STAGE = "run_checkers"
CHECKER_STAGE_VERSION = "run_checkers-day4-v1"


@dataclass(frozen=True, slots=True)
class CheckerDispatchResult:
    transitioned: bool
    job_ids: tuple[uuid.UUID, ...]


def checker_job_dedupe_key(
    *,
    run_id: uuid.UUID,
    test_case_id: uuid.UUID,
    stage_version: str = CHECKER_STAGE_VERSION,
) -> str:
    identity = f"{run_id}:{test_case_id}:{CHECKER_STAGE}:{stage_version}"
    return hashlib.sha256(identity.encode("utf-8")).hexdigest()


def dispatch_checkers_if_capture_complete(
    session: Session,
    *,
    run: EvaluationRun,
    workspace_id: uuid.UUID,
    actor_type: str,
    actor_id: str,
    capture_summary: Mapping[str, Any],
) -> CheckerDispatchResult:
    """Atomically enter CHECKING and fan out one deterministic job per captured Case.

    The caller must hold the Run row lock and call this before committing the
    Case capture/terminal transition. Terminal executions are deliberately not
    checked; at capture fan-in, every remaining eligible execution is CAPTURED.
    """

    selected = int(capture_summary.get("selected_case_count", 0))
    captured = int(capture_summary.get("captured_case_count", 0))
    if (
        selected < 1
        or captured != selected
        or run.state != EvaluationRunState.RUNNING.value
    ):
        return CheckerDispatchResult(transitioned=False, job_ids=())

    previous = EvaluationRunState(run.state)
    run.state = transition_run(previous, EvaluationRunState.CHECKING).value
    summary = dict(capture_summary)
    run.summary = {**dict(run.summary), "capture": summary}

    executions = list(
        session.scalars(
            select(CaseExecution)
            .where(
                CaseExecution.run_id == run.id,
                CaseExecution.processing_state == CaseExecutionState.CAPTURED.value,
            )
            .order_by(CaseExecution.test_case_id, CaseExecution.id)
        )
    )
    job_ids: list[uuid.UUID] = []
    created_job_ids: list[uuid.UUID] = []
    for execution in executions:
        dedupe_key = checker_job_dedupe_key(
            run_id=run.id,
            test_case_id=execution.test_case_id,
        )
        existing = session.scalar(select(Job).where(Job.dedupe_key == dedupe_key))
        if existing is not None:
            job_ids.append(existing.id)
            continue
        job = Job(
            workspace_id=workspace_id,
            run_id=run.id,
            kind=CHECKER_STAGE,
            payload_json={
                "operation": CHECKER_STAGE,
                "run_id": str(run.id),
                "test_case_id": str(execution.test_case_id),
                "case_execution_id": str(execution.id),
                "stage_version": CHECKER_STAGE_VERSION,
            },
            state=JobState.READY.value,
            dedupe_key=dedupe_key,
            priority=100,
            attempt_count=0,
            max_attempts=2,
        )
        session.add(job)
        session.flush()
        job_ids.append(job.id)
        created_job_ids.append(job.id)
        append_audit(
            session,
            workspace_id=workspace_id,
            actor_type=actor_type,
            actor_id=actor_id,
            action="job.created",
            entity_type="job",
            entity_id=job.id,
            after_state=job.state,
            details={
                "kind": job.kind,
                "run_id": str(run.id),
                "case_execution_id": str(execution.id),
                "stage_version": CHECKER_STAGE_VERSION,
                "dedupe_key": dedupe_key,
            },
        )

    transition_details = {
        **summary,
        "checker_job_count": len(job_ids),
        "checker_jobs_created": len(created_job_ids),
    }
    append_audit(
        session,
        workspace_id=workspace_id,
        actor_type=actor_type,
        actor_id=actor_id,
        action="run.capture_completed",
        entity_type="evaluation_run",
        entity_id=run.id,
        before_state=previous.value,
        after_state=run.state,
        details=transition_details,
    )
    append_run_event(
        session,
        run=run,
        event_type="run.capture_completed",
        data={"state": run.state, **transition_details},
    )
    append_run_event(
        session,
        run=run,
        event_type="run.checkers_dispatched",
        data={
            "state": run.state,
            "job_count": len(job_ids),
            "created_job_count": len(created_job_ids),
            "job_ids": [str(job_id) for job_id in job_ids],
            "stage_version": CHECKER_STAGE_VERSION,
        },
    )
    if not job_ids:
        checking = EvaluationRunState(run.state)
        run.state = transition_run(checking, EvaluationRunState.JUDGING).value
        append_audit(
            session,
            workspace_id=workspace_id,
            actor_type=actor_type,
            actor_id=actor_id,
            action="run.checking_completed",
            entity_type="evaluation_run",
            entity_id=run.id,
            before_state=checking.value,
            after_state=run.state,
            details={"reason": "no_checker_eligible_cases", "checker_job_count": 0},
        )
        append_run_event(
            session,
            run=run,
            event_type="run.checking_completed",
            data={
                "state": run.state,
                "reason": "no_checker_eligible_cases",
                "checker_job_count": 0,
            },
        )

        judging = EvaluationRunState(run.state)
        run.state = transition_run(judging, EvaluationRunState.DIAGNOSING).value
        append_audit(
            session,
            workspace_id=workspace_id,
            actor_type=actor_type,
            actor_id=actor_id,
            action="run.judging_skipped",
            entity_type="evaluation_run",
            entity_id=run.id,
            before_state=judging.value,
            after_state=run.state,
            details={"reason": "all_case_executions_terminal"},
        )
        append_run_event(
            session,
            run=run,
            event_type="run.judging_skipped",
            data={
                "state": run.state,
                "reason": "all_case_executions_terminal",
            },
        )
        # Day 5 owns diagnosis, but this fan-out is part of the same transaction
        # as the state transition.  A Run must never be committed in DIAGNOSING
        # without durable work after every runner Case ended before capture.
        from agentproof.application.day5_processors import dispatch_diagnosis_jobs

        dispatch_diagnosis_jobs(
            session,
            run=run,
            workspace_id=workspace_id,
            actor_id=actor_id,
        )
    return CheckerDispatchResult(transitioned=True, job_ids=tuple(job_ids))


__all__ = [
    "CHECKER_STAGE",
    "CHECKER_STAGE_VERSION",
    "CheckerDispatchResult",
    "checker_job_dedupe_key",
    "dispatch_checkers_if_capture_complete",
]
