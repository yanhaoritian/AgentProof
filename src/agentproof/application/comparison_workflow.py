"""Strict API contract for ensuring an already-queued Run comparison.

The Run workflow owns comparison scheduling and the leased Day 5 worker owns
Comparison creation.  This module deliberately does neither: it validates the
frozen pair and its durable Job, records the user's ensure command, and exposes
that Job as an asynchronous operation.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from typing import Any

from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.orm import Session

from agentproof.api.schemas.reports import (
    ComparisonEnsure,
    ComparisonOperationResponse,
)
from agentproof.application.day5_processors import (
    COMPARE_JOB_KIND,
    COMPARE_STAGE_VERSION,
    Day5ContractError,
    build_comparison_contract,
    compare_job_dedupe_key,
)
from agentproof.application.report_access import (
    ReportAccessError,
    load_report_document_by_run,
)
from agentproof.domain.checksums import canonical_sha256
from agentproof.domain.enums import EvaluationRunState, JobState
from agentproof.infrastructure.audit import append_audit
from agentproof.infrastructure.db.models import (
    Comparison,
    EvaluationRun,
    Job,
    Project,
)
from agentproof.infrastructure.idempotency import (
    canonical_request_hash,
    find_stored_response,
    save_response,
)
from agentproof.security.identifiers import (
    OpaqueIdentifierError,
    validate_opaque_identifier,
)
from agentproof.services.reporting import ReportDocument


COMPARISON_ROUTE_KEY = "POST /v1/comparisons"
_ALLOWED_CANDIDATE_STATES = frozenset(
    {
        EvaluationRunState.COMPARING.value,
        EvaluationRunState.REPORTING.value,
        EvaluationRunState.COMPLETED.value,
    }
)
_PENDING_JOB_STATES = frozenset(
    {
        JobState.READY.value,
        JobState.LEASED.value,
        JobState.RETRY_WAIT.value,
    }
)


class ComparisonWorkflowError(ValueError):
    """The requested pair conflicts with its frozen workflow contract."""


class ComparisonNotFoundError(ComparisonWorkflowError):
    """A referenced Run is absent."""


class ComparisonInputError(ComparisonWorkflowError):
    """Persisted command metadata is not a safe opaque identifier."""


@dataclass(frozen=True, slots=True)
class ComparisonWriteResult:
    response: dict[str, Any]
    status_code: int
    replayed: bool


def _validate_actor_id(actor_id: str) -> str:
    try:
        return validate_opaque_identifier(actor_id, label="actor ID")
    except OpaqueIdentifierError as exc:
        raise ComparisonInputError(str(exc)) from exc


def _validate_baseline_report(
    session: Session,
    *,
    baseline: EvaluationRun,
    project: Project,
) -> None:
    try:
        report, document = load_report_document_by_run(session, baseline.id)
    except ReportAccessError as exc:
        raise ComparisonWorkflowError(
            "baseline Run must have a checksum-valid Report v0.2 before comparison"
        ) from exc
    if not isinstance(document, ReportDocument):
        raise ComparisonWorkflowError(
            "baseline Run must use Report v0.2; legacy Report v0.1 is not accepted"
        )
    snapshot = document.version_snapshot
    if (
        report.run_id != baseline.id
        or report.workspace_id != project.workspace_id
        or document.scope.run_id != str(baseline.id)
        or document.scope.project_id != str(project.id)
        or snapshot.frozen_snapshot_sha256
        != canonical_sha256(baseline.frozen_snapshot)
        or snapshot.target_version_id != str(baseline.target_version_id)
        or snapshot.golden_set_version_id != str(baseline.golden_set_version_id)
    ):
        raise ComparisonWorkflowError(
            "baseline Report v0.2 evidence does not match the frozen baseline Run"
        )


def _validate_compare_job(
    job: Job,
    *,
    workspace_id: uuid.UUID,
    baseline: EvaluationRun,
    candidate: EvaluationRun,
) -> None:
    expected_payload = {
        "operation": COMPARE_JOB_KIND,
        "run_id": str(candidate.id),
        "stage_version": COMPARE_STAGE_VERSION,
        "baseline_run_id": str(baseline.id),
    }
    expected_dedupe_key = compare_job_dedupe_key(
        candidate_run_id=candidate.id,
        baseline_run_id=baseline.id,
    )
    if (
        job.workspace_id != workspace_id
        or job.run_id != candidate.id
        or job.kind != COMPARE_JOB_KIND
        or job.dedupe_key != expected_dedupe_key
        or dict(job.payload_json) != expected_payload
    ):
        raise ComparisonWorkflowError(
            "compare_versions Job does not match the frozen Run pair"
        )


def _validate_comparison(
    session: Session,
    comparison: Comparison,
    *,
    workspace_id: uuid.UUID,
    baseline: EvaluationRun,
    candidate: EvaluationRun,
) -> None:
    if (
        comparison.workspace_id != workspace_id
        or comparison.project_id != candidate.project_id
        or comparison.baseline_run_id != baseline.id
        or comparison.candidate_run_id != candidate.id
    ):
        raise ComparisonWorkflowError(
            "stored Comparison does not match the frozen Run pair scope"
        )
    try:
        expected = build_comparison_contract(
            session,
            baseline=baseline,
            candidate=candidate,
        )
    except (Day5ContractError, TypeError, ValueError) as exc:
        raise ComparisonWorkflowError(
            "stored Comparison cannot be revalidated from frozen Run evidence"
        ) from exc
    if any(getattr(comparison, field) != value for field, value in expected.items()):
        raise ComparisonWorkflowError(
            "stored Comparison does not match recomputed frozen evidence"
        )


def _stored_result(body: dict[str, Any], status_code: int) -> ComparisonWriteResult:
    if status_code != 202:
        raise ComparisonWorkflowError(
            "stored comparison idempotency response has an invalid status"
        )
    try:
        response = ComparisonOperationResponse.model_validate(body).model_dump(mode="json")
    except ValidationError as exc:
        raise ComparisonWorkflowError(
            "stored comparison idempotency response is invalid"
        ) from exc
    return ComparisonWriteResult(
        response=response,
        status_code=status_code,
        replayed=True,
    )


def ensure_comparison_operation(
    session: Session,
    *,
    command: ComparisonEnsure,
    idempotency_key: str,
    actor_id: str,
    request_id: str | None,
) -> ComparisonWriteResult:
    """Return the worker-owned compare Job as an audited async operation."""

    actor = _validate_actor_id(actor_id)
    if command.baseline_run_id == command.candidate_run_id:
        raise ComparisonWorkflowError("baseline and candidate Runs must be distinct")

    # Resolve the immutable scope before the idempotency lookup. A replay may
    # remain PENDING even after the worker has completed; returning the stored
    # first response is the required API idempotency behavior.
    candidate_scope = session.get(EvaluationRun, command.candidate_run_id)
    baseline_scope = session.get(EvaluationRun, command.baseline_run_id)
    if candidate_scope is None or baseline_scope is None:
        raise ComparisonNotFoundError("baseline or candidate Run not found")
    project = session.get(Project, candidate_scope.project_id)
    if project is None:
        raise ComparisonWorkflowError("candidate Run project scope is incomplete")
    if (
        baseline_scope.project_id != project.id
        or candidate_scope.project_id != project.id
    ):
        raise ComparisonWorkflowError(
            "baseline and candidate Runs must belong to the same project"
        )

    request_hash = canonical_request_hash(command.model_dump(mode="json"))
    stored = find_stored_response(
        session,
        workspace_id=project.workspace_id,
        route_key=COMPARISON_ROUTE_KEY,
        idempotency_key=idempotency_key,
        request_hash=request_hash,
    )
    if stored is not None:
        return _stored_result(stored.body, stored.status_code)

    # Fail obvious immutable-scope mismatches before taking any row locks.
    # State is rechecked after locking because the worker may advance it.
    if candidate_scope.baseline_run_id != baseline_scope.id:
        raise ComparisonWorkflowError(
            "candidate Run does not freeze the requested same-project baseline"
        )
    if baseline_scope.state != EvaluationRunState.COMPLETED.value:
        raise ComparisonWorkflowError("baseline Run must be COMPLETED")
    if candidate_scope.state not in _ALLOWED_CANDIDATE_STATES:
        raise ComparisonWorkflowError(
            "candidate Run must be COMPARING, REPORTING, or COMPLETED"
        )

    # Match the worker's global lock order: leased Job first, then candidate
    # Run. Reversing these two locks creates an API/worker deadlock cycle.
    jobs = list(
        session.scalars(
            select(Job)
            .where(
                Job.run_id == command.candidate_run_id,
                Job.kind == COMPARE_JOB_KIND,
            )
            .order_by(Job.created_at, Job.id)
            .with_for_update()
        )
    )
    if len(jobs) != 1:
        raise ComparisonWorkflowError(
            "candidate Run must have exactly one compare_versions Job"
        )
    job = jobs[0]

    # A concurrent request can miss the first idempotency lookup, then wait on
    # this Job lock while the winning request commits its response. Re-read
    # under the shared serialization lock so identical concurrent submissions
    # replay instead of surfacing a uniqueness conflict.
    stored = find_stored_response(
        session,
        workspace_id=project.workspace_id,
        route_key=COMPARISON_ROUTE_KEY,
        idempotency_key=idempotency_key,
        request_hash=request_hash,
    )
    if stored is not None:
        return _stored_result(stored.body, stored.status_code)

    candidate = session.scalar(
        select(EvaluationRun)
        .where(EvaluationRun.id == command.candidate_run_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    baseline = session.scalar(
        select(EvaluationRun)
        .where(EvaluationRun.id == command.baseline_run_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if candidate is None or baseline is None:
        raise ComparisonNotFoundError("baseline or candidate Run not found")
    if (
        candidate.project_id != project.id
        or baseline.project_id != project.id
        or candidate.baseline_run_id != baseline.id
    ):
        raise ComparisonWorkflowError(
            "candidate Run does not freeze the requested same-project baseline"
        )
    if baseline.state != EvaluationRunState.COMPLETED.value:
        raise ComparisonWorkflowError("baseline Run must be COMPLETED")
    if candidate.state not in _ALLOWED_CANDIDATE_STATES:
        raise ComparisonWorkflowError(
            "candidate Run must be COMPARING, REPORTING, or COMPLETED"
        )
    _validate_baseline_report(session, baseline=baseline, project=project)

    _validate_compare_job(
        job,
        workspace_id=project.workspace_id,
        baseline=baseline,
        candidate=candidate,
    )

    comparisons = list(
        session.scalars(
            select(Comparison)
            .where(Comparison.candidate_run_id == candidate.id)
            .order_by(Comparison.created_at, Comparison.id)
            .with_for_update()
        )
    )
    if len(comparisons) > 1:
        raise ComparisonWorkflowError(
            "candidate Run has multiple stored Comparisons"
        )
    comparison = comparisons[0] if comparisons else None
    if comparison is not None:
        _validate_comparison(
            session,
            comparison,
            workspace_id=project.workspace_id,
            baseline=baseline,
            candidate=candidate,
        )

    if candidate.state == EvaluationRunState.COMPARING.value:
        if job.state not in _PENDING_JOB_STATES or comparison is not None:
            raise ComparisonWorkflowError(
                "COMPARING Run has inconsistent Job or Comparison state"
            )
        operation_status = "PENDING"
    else:
        if job.state != JobState.SUCCEEDED.value or comparison is None:
            raise ComparisonWorkflowError(
                "REPORTING or COMPLETED Run requires a succeeded Job and Comparison"
            )
        operation_status = "SUCCEEDED"

    response = ComparisonOperationResponse(
        operation_id=job.id,
        operation_status=operation_status,
        job_id=job.id,
        job_state=job.state,
        comparison_id=comparison.id if comparison is not None else None,
        baseline_run_id=baseline.id,
        candidate_run_id=candidate.id,
    ).model_dump(mode="json")
    append_audit(
        session,
        workspace_id=project.workspace_id,
        actor_type="USER",
        actor_id=actor,
        action="comparison.operation_ensured",
        entity_type="job",
        entity_id=job.id,
        request_id=request_id,
        details={
            "baseline_run_id": str(baseline.id),
            "candidate_run_id": str(candidate.id),
            "comparison_id": str(comparison.id) if comparison is not None else None,
            "operation_status": operation_status,
            "job_state": job.state,
        },
    )
    save_response(
        session,
        workspace_id=project.workspace_id,
        route_key=COMPARISON_ROUTE_KEY,
        idempotency_key=idempotency_key,
        request_hash=request_hash,
        status_code=202,
        body=response,
    )
    session.flush()
    return ComparisonWriteResult(
        response=response,
        status_code=202,
        replayed=False,
    )


__all__ = [
    "COMPARISON_ROUTE_KEY",
    "ComparisonInputError",
    "ComparisonNotFoundError",
    "ComparisonWorkflowError",
    "ComparisonWriteResult",
    "ensure_comparison_operation",
]
