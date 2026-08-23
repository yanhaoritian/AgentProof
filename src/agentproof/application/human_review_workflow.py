from __future__ import annotations

import uuid
from dataclasses import dataclass
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from agentproof.api.schemas.evaluations import HumanReviewCreate
from agentproof.application.run_events import append_run_event
from agentproof.domain.enums import (
    CaseExecutionState,
    CaseOutcome,
    HumanReviewDecision,
    HumanReviewOriginalVerdict,
    HumanReviewSource,
)
from agentproof.infrastructure.audit import append_audit
from agentproof.infrastructure.db.models import (
    CaseExecution,
    CheckerResult as CheckerResultRecord,
    EvaluationRun,
    HumanReview,
    JudgeResult as JudgeResultRecord,
    Project,
    TraceEventRecord,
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


class HumanReviewWorkflowError(ValueError):
    pass


@dataclass(frozen=True, slots=True)
class HumanReviewWriteResult:
    response: dict[str, Any]
    replayed: bool


def _checker_payload(row: CheckerResultRecord) -> dict[str, Any]:
    return {
        "id": str(row.id),
        "checker_key": row.checker_key,
        "checker_type": row.checker_type,
        "checker_version": row.checker_version,
        "status": row.status,
        "severity": row.severity,
        "score": row.score,
        "reason_code": row.reason_code,
        "metrics": dict(row.metrics),
        "evidence_event_ids": list(row.evidence_event_ids),
        "evidence_source_ids": list(row.evidence_source_ids),
        "created_at": row.created_at.isoformat(),
    }


def _judge_payload(row: JudgeResultRecord) -> dict[str, Any]:
    return {
        "id": str(row.id),
        "criterion_id": row.criterion_id,
        "status": row.status,
        "verdict": row.verdict,
        "score": row.score,
        "confidence": row.confidence,
        "reason_summary": row.reason_summary,
        "evidence_event_ids": list(row.evidence_event_ids),
        "evidence_source_ids": list(row.evidence_source_ids),
        "provider": row.provider,
        "model": row.model,
        "prompt_sha256": row.prompt_sha256,
        "attempts": row.attempts,
        "evaluator_fingerprint": row.evaluator_fingerprint,
        "cache_key": row.cache_key,
        "cache_hit": row.cache_hit,
        "requires_human_review": row.requires_human_review,
        "hard_rule_override": row.hard_rule_override,
        "evaluator_error_code": row.evaluator_error_code,
        "created_at": row.created_at.isoformat(),
    }


def _automatic_verdict(
    execution: CaseExecution,
    judges: list[JudgeResultRecord],
) -> HumanReviewOriginalVerdict:
    if execution.outcome == CaseOutcome.PASS.value:
        return HumanReviewOriginalVerdict.PASS
    if execution.outcome == CaseOutcome.FAIL.value:
        return HumanReviewOriginalVerdict.FAIL
    if judges and any(row.verdict == "abstain" for row in judges):
        return HumanReviewOriginalVerdict.ABSTAIN
    return HumanReviewOriginalVerdict.INCONCLUSIVE


def _effective_verdict(
    automatic: HumanReviewOriginalVerdict,
    review: HumanReview | None,
) -> str:
    if review is None or review.decision == HumanReviewDecision.AGREE.value:
        return (
            automatic.value
            if automatic in {HumanReviewOriginalVerdict.PASS, HumanReviewOriginalVerdict.FAIL}
            else HumanReviewOriginalVerdict.INCONCLUSIVE.value
        )
    if review.decision == HumanReviewDecision.OVERRIDE_PASS.value:
        return HumanReviewOriginalVerdict.PASS.value
    if review.decision == HumanReviewDecision.OVERRIDE_FAIL.value:
        return HumanReviewOriginalVerdict.FAIL.value
    return HumanReviewOriginalVerdict.INCONCLUSIVE.value


def _review_payload(row: HumanReview, automatic: HumanReviewOriginalVerdict) -> dict[str, Any]:
    return {
        "id": str(row.id),
        "case_execution_id": str(row.case_execution_id),
        "automatic_source": row.automatic_source,
        "original_verdict": row.original_verdict,
        "original_result": dict(row.original_result),
        "decision": row.decision,
        "operator_id": row.operator_id,
        "reason": row.reason,
        "reviewed_at": row.reviewed_at.isoformat(),
        "review_round": row.review_round,
        "evidence_event_ids": list(row.evidence_event_ids),
        "evidence_source_ids": list(row.evidence_source_ids),
        "effective_verdict": _effective_verdict(automatic, row),
    }


def _load_evaluation_rows(
    session: Session,
    execution_id: uuid.UUID,
) -> tuple[
    CaseExecution,
    list[CheckerResultRecord],
    list[JudgeResultRecord],
    list[HumanReview],
]:
    execution = session.get(CaseExecution, execution_id)
    if execution is None:
        raise HumanReviewWorkflowError("case execution not found")
    checkers = list(
        session.scalars(
            select(CheckerResultRecord)
            .where(CheckerResultRecord.case_execution_id == execution.id)
            .order_by(CheckerResultRecord.created_at, CheckerResultRecord.id)
        )
    )
    judges = list(
        session.scalars(
            select(JudgeResultRecord)
            .where(JudgeResultRecord.case_execution_id == execution.id)
            .order_by(JudgeResultRecord.created_at, JudgeResultRecord.id)
        )
    )
    reviews = list(
        session.scalars(
            select(HumanReview)
            .where(HumanReview.case_execution_id == execution.id)
            .order_by(HumanReview.reviewed_at, HumanReview.created_at, HumanReview.id)
        )
    )
    return execution, checkers, judges, reviews


def load_case_evaluation(session: Session, execution_id: uuid.UUID) -> dict[str, Any]:
    execution, checkers, judges, reviews = _load_evaluation_rows(session, execution_id)
    automatic = _automatic_verdict(execution, judges)
    latest = reviews[-1] if reviews else None
    checker_failed = any(row.status == "FAIL" for row in checkers)
    judge_passed = bool(judges) and all(row.verdict == "pass" for row in judges)
    review_required = (
        execution.outcome
        in {
            CaseOutcome.EVALUATOR_ERROR.value,
            CaseOutcome.INCONCLUSIVE_TRACE.value,
            CaseOutcome.INVALID_CASE.value,
        }
        or any(row.requires_human_review for row in judges)
        or (checker_failed and judge_passed)
    )
    return {
        "case_execution_id": str(execution.id),
        "processing_state": execution.processing_state,
        "automatic_outcome": execution.outcome,
        "automatic_verdict": automatic.value,
        "effective_verdict": _effective_verdict(automatic, latest),
        "review_required": review_required,
        "checker_results": [_checker_payload(row) for row in checkers],
        "judge_results": [_judge_payload(row) for row in judges],
        "human_reviews": [_review_payload(row, automatic) for row in reviews],
    }


def create_human_review(
    session: Session,
    *,
    execution_id: uuid.UUID,
    command: HumanReviewCreate,
    idempotency_key: str,
    operator_id: str,
    request_id: str | None,
) -> HumanReviewWriteResult:
    try:
        operator_id = validate_opaque_identifier(operator_id, label="operator ID")
    except OpaqueIdentifierError as exc:
        raise HumanReviewWorkflowError(str(exc)) from exc
    execution = session.scalar(
        select(CaseExecution)
        .where(CaseExecution.id == execution_id)
        .with_for_update()
    )
    if execution is None:
        raise HumanReviewWorkflowError("case execution not found")
    run = session.scalar(
        select(EvaluationRun)
        .where(EvaluationRun.id == execution.run_id)
        .with_for_update()
    )
    project = session.get(Project, run.project_id) if run is not None else None
    if run is None or project is None:
        raise HumanReviewWorkflowError("case execution dependencies are missing")
    if execution.processing_state != CaseExecutionState.TERMINAL.value:
        raise HumanReviewWorkflowError("only a terminal case can be reviewed")

    request_payload = {
        "command": command.model_dump(mode="json"),
        "operator_id": operator_id,
    }
    request_hash = canonical_request_hash(request_payload)
    route_key = f"POST /v1/case-executions/{execution.id}/reviews"
    stored = find_stored_response(
        session,
        workspace_id=project.workspace_id,
        route_key=route_key,
        idempotency_key=idempotency_key,
        request_hash=request_hash,
    )
    if stored is not None:
        return HumanReviewWriteResult(response=stored.body, replayed=True)

    # The aggregate_run processor holds this same Run row lock while it reads
    # HumanReview facts and persists day5_aggregation. Whichever transaction
    # commits first defines the immutable Report input set. A later review is
    # still valuable as an append-only calibration label, but it must never
    # rewrite the already frozen Gate or Report.
    applies_to_frozen_report = "day5_aggregation" not in dict(run.summary)

    _, checkers, judges, _ = _load_evaluation_rows(session, execution.id)
    automatic = _automatic_verdict(execution, judges)
    if command.decision in {
        HumanReviewDecision.OVERRIDE_PASS,
        HumanReviewDecision.OVERRIDE_FAIL,
    } and execution.outcome not in {
        CaseOutcome.PASS.value,
        CaseOutcome.FAIL.value,
        CaseOutcome.INCONCLUSIVE_TRACE.value,
        CaseOutcome.EVALUATOR_ERROR.value,
    }:
        raise HumanReviewWorkflowError(
            "HumanReview cannot convert Target, delivery, invalid-case, skipped, or "
            "cancelled outcomes into a business verdict"
        )
    source = (
        HumanReviewSource.COMBINED
        if checkers and judges
        else HumanReviewSource.JUDGE
        if judges
        else HumanReviewSource.RULE
    )
    trace_evidence = list(
        session.execute(
            select(TraceEventRecord.event_id, TraceEventRecord.evidence_refs).where(
                TraceEventRecord.case_execution_id == execution.id
            )
        )
    )
    # Event IDs are trusted only when the event is actually persisted for this
    # Case. Evaluator rows may themselves be malformed and must not authorize a
    # forged or cross-Case event reference.
    allowed_event_ids = {str(row.event_id) for row in trace_evidence}
    allowed_source_ids = {
        str(value)
        for row in [*checkers, *judges]
        for value in row.evidence_source_ids
    }
    allowed_source_ids.update(
        str(value)
        for row in trace_evidence
        for value in row.evidence_refs
        if isinstance(value, str)
    )
    unknown_events = set(command.evidence_event_ids) - allowed_event_ids
    unknown_sources = set(command.evidence_source_ids) - allowed_source_ids
    if unknown_events or unknown_sources:
        raise HumanReviewWorkflowError("review references unknown evidence IDs")

    review_round = command.review_round
    if review_round is None:
        review_round = int(
            session.scalar(
                select(func.coalesce(func.max(HumanReview.review_round), 0)).where(
                    HumanReview.case_execution_id == execution.id,
                    HumanReview.operator_id == operator_id,
                )
            )
            or 0
        ) + 1
    elif session.scalar(
        select(HumanReview.id).where(
            HumanReview.case_execution_id == execution.id,
            HumanReview.operator_id == operator_id,
            HumanReview.review_round == review_round,
        )
    ) is not None:
        raise HumanReviewWorkflowError("review round already exists for this operator")
    original_result = {
        "case_outcome": execution.outcome,
        "checker_results": [_checker_payload(row) for row in checkers],
        "judge_results": [_judge_payload(row) for row in judges],
    }
    review = HumanReview(
        case_execution_id=execution.id,
        automatic_source=source.value,
        original_verdict=automatic.value,
        original_result=original_result,
        decision=command.decision.value,
        operator_id=operator_id,
        reason=command.reason,
        review_round=review_round,
        evidence_event_ids=list(command.evidence_event_ids),
        evidence_source_ids=list(command.evidence_source_ids),
    )
    session.add(review)
    session.flush()
    append_audit(
        session,
        workspace_id=project.workspace_id,
        actor_type="USER",
        actor_id=operator_id,
        action="human_review.created",
        entity_type="human_review",
        entity_id=review.id,
        request_id=request_id,
        details={
            "case_execution_id": str(execution.id),
            "automatic_source": source.value,
            "original_verdict": automatic.value,
            "decision": review.decision,
            "review_round": review.review_round,
            "applies_to_frozen_report": applies_to_frozen_report,
        },
    )
    append_run_event(
        session,
        run=run,
        event_type="human_review.created",
        data={
            "case_execution_id": str(execution.id),
            "review_id": str(review.id),
            "decision": review.decision,
            "review_round": review.review_round,
            "applies_to_frozen_report": applies_to_frozen_report,
        },
    )
    response = _review_payload(review, automatic)
    save_response(
        session,
        workspace_id=project.workspace_id,
        route_key=route_key,
        idempotency_key=idempotency_key,
        request_hash=request_hash,
        status_code=201,
        body=response,
    )
    return HumanReviewWriteResult(response=response, replayed=False)


__all__ = [
    "HumanReviewWorkflowError",
    "HumanReviewWriteResult",
    "create_human_review",
    "load_case_evaluation",
]
