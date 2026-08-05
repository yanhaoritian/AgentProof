"""Read-only Judge-to-human calibration over append-only evaluation records.

The calculator never creates, updates, or guesses a human label.  It reduces
Judge criteria to one binary prediction per CaseExecution and accepts a human
label only when every operator's latest append-only review is binary and all
operators agree.  Results are isolated by evaluator fingerprint and can be
frozen verbatim into a Run snapshot.
"""

from __future__ import annotations

import uuid
from collections.abc import Mapping, Sequence
from typing import Any, Literal

from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.orm import Session

from agentproof.api.schemas.calibration import (
    CalibrationExclusions,
    CalibrationSourceCounts,
    CohensKappaMetric,
    JudgeCalibrationScopeResponse,
    JudgeCalibrationSnapshot,
)
from agentproof.domain.checksums import canonical_sha256
from agentproof.domain.enums import (
    HumanReviewDecision,
    HumanReviewOriginalVerdict,
    JudgeResultStatus,
    JudgeVerdict,
)
from agentproof.infrastructure.db.models import (
    CaseExecution,
    EvaluationRun,
    HumanReview,
    JudgeResult,
    Project,
    TestCase,
    Workspace,
)
from agentproof.services.metrics import (
    BinaryLabel,
    CalibrationInput,
    CalibrationSample,
    CalibrationStatus,
    JudgeCalibrationReport,
    MetricAvailability,
    RatioMetric,
    compute_judge_calibration,
    ratio_metric,
)


CALIBRATION_SCHEMA_VERSION = "agentproof.judge-calibration.v1"
CALIBRATION_SAMPLE_SET_SCHEMA_VERSION = (
    "agentproof.judge-calibration-sample-set.v1"
)
MAX_CALIBRATION_SAMPLES = 500


class JudgeCalibrationError(ValueError):
    pass


class CalibrationScopeNotFoundError(JudgeCalibrationError):
    pass


class CalibrationCapacityError(JudgeCalibrationError):
    pass


class FrozenCalibrationError(JudgeCalibrationError):
    pass


def _human_label(review: HumanReview) -> BinaryLabel | None:
    decision = HumanReviewDecision(review.decision)
    if decision is HumanReviewDecision.OVERRIDE_PASS:
        return BinaryLabel.PASS
    if decision is HumanReviewDecision.OVERRIDE_FAIL:
        return BinaryLabel.FAIL
    if decision is HumanReviewDecision.UNCERTAIN:
        return None
    original = HumanReviewOriginalVerdict(review.original_verdict)
    if original is HumanReviewOriginalVerdict.PASS:
        return BinaryLabel.PASS
    if original is HumanReviewOriginalVerdict.FAIL:
        return BinaryLabel.FAIL
    return None


def _latest_reviews_by_operator(
    reviews: Sequence[HumanReview],
) -> dict[str, HumanReview]:
    latest: dict[str, HumanReview] = {}
    for review in reviews:
        current = latest.get(review.operator_id)
        if current is None or (review.review_round, str(review.id)) > (
            current.review_round,
            str(current.id),
        ):
            latest[review.operator_id] = review
    return latest


def _resolve_human_consensus(
    reviews: Sequence[HumanReview],
) -> tuple[Literal["CONSENSUS", "DISAGREEMENT", "UNCERTAIN", "UNLABELED"], BinaryLabel | None, int]:
    if not reviews:
        return "UNLABELED", None, 0
    latest = _latest_reviews_by_operator(reviews)
    labels = tuple(_human_label(review) for review in latest.values())
    binary_labels = {label for label in labels if label is not None}
    if len(binary_labels) > 1:
        return "DISAGREEMENT", None, len(latest)
    if any(label is None for label in labels) or not binary_labels:
        return "UNCERTAIN", None, len(latest)
    return "CONSENSUS", next(iter(binary_labels)), len(latest)


def _judge_prediction(rows: Sequence[JudgeResult]) -> BinaryLabel | None:
    if any(
        row.status == JudgeResultStatus.SUCCEEDED.value
        and row.verdict == JudgeVerdict.FAIL.value
        for row in rows
    ):
        return BinaryLabel.FAIL
    if rows and all(
        row.status == JudgeResultStatus.SUCCEEDED.value
        and row.verdict == JudgeVerdict.PASS.value
        for row in rows
    ):
        return BinaryLabel.PASS
    return None


def _unsigned_snapshot_payload(
    *,
    scope_type: Literal["PROJECT", "WORKSPACE"],
    scope_id: uuid.UUID,
    snapshot_origin: Literal["CALCULATED", "LEGACY_SAFE_DEFAULT"],
    judge_enabled: bool,
    evaluator_fingerprint: str | None,
    source_counts: CalibrationSourceCounts,
    exclusions: CalibrationExclusions,
    eligible_case_execution_ids: tuple[uuid.UUID, ...],
    sample_set_sha256: str,
    operator_agreement: RatioMetric,
    cohens_kappa: CohensKappaMetric,
    metrics: JudgeCalibrationReport,
) -> dict[str, Any]:
    return {
        "schema_version": CALIBRATION_SCHEMA_VERSION,
        "scope_type": scope_type,
        "scope_id": str(scope_id),
        "snapshot_origin": snapshot_origin,
        "judge_enabled": judge_enabled,
        "evaluator_fingerprint": evaluator_fingerprint,
        "source_counts": source_counts.model_dump(mode="json"),
        "exclusions": exclusions.model_dump(mode="json"),
        "eligible_case_execution_ids": [
            str(execution_id) for execution_id in eligible_case_execution_ids
        ],
        "sample_set_schema_version": CALIBRATION_SAMPLE_SET_SCHEMA_VERSION,
        "sample_set_sha256": sample_set_sha256,
        "operator_agreement": operator_agreement.model_dump(mode="json"),
        "cohens_kappa": cohens_kappa.model_dump(mode="json"),
        "metrics": metrics.model_dump(mode="json"),
    }


def _build_snapshot(
    *,
    scope_type: Literal["PROJECT", "WORKSPACE"],
    scope_id: uuid.UUID,
    snapshot_origin: Literal["CALCULATED", "LEGACY_SAFE_DEFAULT"] = "CALCULATED",
    judge_enabled: bool,
    evaluator_fingerprint: str | None,
    source_counts: CalibrationSourceCounts,
    exclusions: CalibrationExclusions,
    eligible_case_execution_ids: tuple[uuid.UUID, ...],
    sample_set_sha256: str,
    operator_agreement: RatioMetric,
    cohens_kappa: CohensKappaMetric,
    metrics: JudgeCalibrationReport,
) -> JudgeCalibrationSnapshot:
    payload = _unsigned_snapshot_payload(
        scope_type=scope_type,
        scope_id=scope_id,
        snapshot_origin=snapshot_origin,
        judge_enabled=judge_enabled,
        evaluator_fingerprint=evaluator_fingerprint,
        source_counts=source_counts,
        exclusions=exclusions,
        eligible_case_execution_ids=eligible_case_execution_ids,
        sample_set_sha256=sample_set_sha256,
        operator_agreement=operator_agreement,
        cohens_kappa=cohens_kappa,
        metrics=metrics,
    )
    return JudgeCalibrationSnapshot.model_validate(
        {**payload, "calibration_sha256": canonical_sha256(payload)}
    )


def _empty_counts() -> CalibrationSourceCounts:
    return CalibrationSourceCounts(
        judge_case_executions=0,
        judge_result_records=0,
        reviewed_case_executions=0,
        human_review_records=0,
        distinct_operators=0,
        consensus_binary_cases=0,
        double_labelled_binary_cases=0,
        double_labelled_consensus_cases=0,
        eligible_sample_count=0,
    )


def _sample_set_sha256(samples: Sequence[Mapping[str, Any]]) -> str:
    return canonical_sha256(
        {
            "schema_version": CALIBRATION_SAMPLE_SET_SCHEMA_VERSION,
            "samples": list(samples),
        }
    )


def _unavailable_kappa(
    *,
    sample_count: int,
    reason: Literal[
        "NO_COMPARABLE_DOUBLE_LABELS",
        "INCONSISTENT_OPERATOR_PAIRING",
        "DEGENERATE_MARGINALS",
    ],
) -> CohensKappaMetric:
    return CohensKappaMetric(
        sample_count=sample_count,
        availability=MetricAvailability.UNAVAILABLE,
        value=None,
        unavailable_reason=reason,
    )


def _cohens_kappa(
    labels_by_operator: Sequence[Mapping[str, BinaryLabel]],
) -> CohensKappaMetric:
    if not labels_by_operator:
        return _unavailable_kappa(
            sample_count=0,
            reason="NO_COMPARABLE_DOUBLE_LABELS",
        )
    operator_pairs = {
        tuple(sorted(labels)) for labels in labels_by_operator if len(labels) == 2
    }
    if len(operator_pairs) != 1 or any(len(labels) != 2 for labels in labels_by_operator):
        return _unavailable_kappa(
            sample_count=len(labels_by_operator),
            reason="INCONSISTENT_OPERATOR_PAIRING",
        )
    first_operator, second_operator = next(iter(operator_pairs))
    sample_count = len(labels_by_operator)
    agreements = sum(
        labels[first_operator] is labels[second_operator]
        for labels in labels_by_operator
    )
    first_pass = sum(
        labels[first_operator] is BinaryLabel.PASS for labels in labels_by_operator
    )
    second_pass = sum(
        labels[second_operator] is BinaryLabel.PASS for labels in labels_by_operator
    )
    first_fail = sample_count - first_pass
    second_fail = sample_count - second_pass
    observed_agreement = agreements / sample_count
    expected_agreement = (
        first_pass * second_pass + first_fail * second_fail
    ) / (sample_count * sample_count)
    if abs(1.0 - expected_agreement) <= 1e-15:
        return _unavailable_kappa(
            sample_count=sample_count,
            reason="DEGENERATE_MARGINALS",
        )
    value = (observed_agreement - expected_agreement) / (1.0 - expected_agreement)
    return CohensKappaMetric(
        sample_count=sample_count,
        availability=MetricAvailability.AVAILABLE,
        value=max(-1.0, min(1.0, value)),
        unavailable_reason=None,
    )


def disabled_project_calibration_snapshot(
    project_id: uuid.UUID,
) -> JudgeCalibrationSnapshot:
    empty = compute_judge_calibration(CalibrationInput())
    disabled = JudgeCalibrationReport.model_validate(
        {**empty.model_dump(mode="json"), "status": CalibrationStatus.DISABLED.value}
    )
    return _build_snapshot(
        scope_type="PROJECT",
        scope_id=project_id,
        snapshot_origin="CALCULATED",
        judge_enabled=False,
        evaluator_fingerprint=None,
        source_counts=_empty_counts(),
        exclusions=CalibrationExclusions(),
        eligible_case_execution_ids=(),
        sample_set_sha256=_sample_set_sha256(()),
        operator_agreement=ratio_metric(0, 0),
        cohens_kappa=_cohens_kappa(()),
        metrics=disabled,
    )


def legacy_unmeasured_project_calibration_snapshot(
    project_id: uuid.UUID,
    *,
    evaluator_fingerprint: str,
) -> JudgeCalibrationSnapshot:
    """Return a no-live-data fallback for Runs created before calibration snapshots."""

    empty = compute_judge_calibration(CalibrationInput())
    return _build_snapshot(
        scope_type="PROJECT",
        scope_id=project_id,
        snapshot_origin="LEGACY_SAFE_DEFAULT",
        judge_enabled=True,
        evaluator_fingerprint=evaluator_fingerprint,
        source_counts=_empty_counts(),
        exclusions=CalibrationExclusions(),
        eligible_case_execution_ids=(),
        sample_set_sha256=_sample_set_sha256(()),
        operator_agreement=ratio_metric(0, 0),
        cohens_kappa=_cohens_kappa(()),
        metrics=empty,
    )


def _scope_rows(
    session: Session,
    *,
    scope_type: Literal["PROJECT", "WORKSPACE"],
    scope_id: uuid.UUID,
    evaluator_fingerprint: str | None,
) -> list[tuple[JudgeResult, TestCase, HumanReview | None]]:
    statement = (
        select(JudgeResult, TestCase, HumanReview)
        .join(CaseExecution, CaseExecution.id == JudgeResult.case_execution_id)
        .join(EvaluationRun, EvaluationRun.id == CaseExecution.run_id)
        .join(TestCase, TestCase.id == CaseExecution.test_case_id)
        .outerjoin(HumanReview, HumanReview.case_execution_id == CaseExecution.id)
    )
    if scope_type == "PROJECT":
        statement = statement.where(EvaluationRun.project_id == scope_id)
    else:
        statement = statement.join(Project, Project.id == EvaluationRun.project_id).where(
            Project.workspace_id == scope_id
        )
    if evaluator_fingerprint is not None:
        statement = statement.where(
            JudgeResult.evaluator_fingerprint == evaluator_fingerprint
        )
    statement = statement.order_by(
        JudgeResult.evaluator_fingerprint,
        JudgeResult.case_execution_id,
        JudgeResult.criterion_id,
        JudgeResult.id,
        HumanReview.operator_id,
        HumanReview.review_round,
        HumanReview.id,
    )
    return list(session.execute(statement).tuples())


def _snapshot_for_fingerprint(
    *,
    scope_type: Literal["PROJECT", "WORKSPACE"],
    scope_id: uuid.UUID,
    evaluator_fingerprint: str,
    judges_by_execution: Mapping[uuid.UUID, Mapping[uuid.UUID, JudgeResult]],
    reviews_by_execution: Mapping[uuid.UUID, Mapping[uuid.UUID, HumanReview]],
    severity_by_execution: Mapping[uuid.UUID, str],
) -> JudgeCalibrationSnapshot:
    samples: list[CalibrationSample] = []
    sample_manifest: list[dict[str, Any]] = []
    disagreement_ids: list[uuid.UUID] = []
    uncertain_ids: list[uuid.UUID] = []
    unlabeled_ids: list[uuid.UUID] = []
    no_prediction_ids: list[uuid.UUID] = []
    reviewed_executions = 0
    review_record_count = 0
    operators: set[str] = set()
    consensus_cases = 0
    double_labelled_binary_cases = 0
    double_labelled_agreement_cases = 0
    double_labelled_consensus_cases = 0
    comparable_double_labels: list[dict[str, BinaryLabel]] = []

    for execution_id in sorted(judges_by_execution, key=str):
        judge_rows = tuple(judges_by_execution[execution_id].values())
        review_rows = tuple(reviews_by_execution.get(execution_id, {}).values())
        latest_reviews = _latest_reviews_by_operator(review_rows)
        latest_labels = {
            operator_id: label
            for operator_id, review in latest_reviews.items()
            if (label := _human_label(review)) is not None
        }
        if len(latest_reviews) == 2 and len(latest_labels) == 2:
            comparable_double_labels.append(latest_labels)
        if review_rows:
            reviewed_executions += 1
            review_record_count += len(review_rows)
            operators.update(review.operator_id for review in review_rows)
        resolution, human_label, operator_count = _resolve_human_consensus(review_rows)
        if resolution == "DISAGREEMENT":
            if operator_count >= 2:
                double_labelled_binary_cases += 1
            disagreement_ids.append(execution_id)
            continue
        if resolution == "UNCERTAIN":
            uncertain_ids.append(execution_id)
            continue
        if resolution == "UNLABELED":
            unlabeled_ids.append(execution_id)
            continue
        assert human_label is not None
        consensus_cases += 1
        if operator_count >= 2:
            double_labelled_binary_cases += 1
            double_labelled_agreement_cases += 1
        prediction = _judge_prediction(judge_rows)
        if prediction is None:
            no_prediction_ids.append(execution_id)
            continue
        samples.append(
            CalibrationSample(
                sample_id=str(execution_id),
                judge_verdict=prediction,
                human_verdict=human_label,
                severity=severity_by_execution[execution_id],
            )
        )
        if operator_count >= 2:
            double_labelled_consensus_cases += 1
        sample_manifest.append(
            {
                "case_execution_id": str(execution_id),
                "judge_verdict": prediction.value,
                "human_verdict": human_label.value,
                "severity": severity_by_execution[execution_id],
                "judge_result_ids": sorted(str(row.id) for row in judge_rows),
                "human_review_ids": sorted(
                    str(row.id) for row in latest_reviews.values()
                ),
                "human_review_labels": sorted(
                    (
                        {
                            "review_id": str(row.id),
                            "label": label.value,
                        }
                        for row in latest_reviews.values()
                        if (label := _human_label(row)) is not None
                    ),
                    key=lambda item: item["review_id"],
                ),
            }
        )

    if len(samples) > MAX_CALIBRATION_SAMPLES:
        raise CalibrationCapacityError(
            "calibration exceeds the P0 limit of 500 eligible CaseExecutions; "
            "no samples were truncated"
        )
    report = compute_judge_calibration(CalibrationInput(samples=tuple(samples)))
    if report.reliability_sufficient and double_labelled_consensus_cases < 10:
        report = JudgeCalibrationReport.model_validate(
            {**report.model_dump(mode="json"), "reliability_sufficient": False}
        )
    counts = CalibrationSourceCounts(
        judge_case_executions=len(judges_by_execution),
        judge_result_records=sum(len(rows) for rows in judges_by_execution.values()),
        reviewed_case_executions=reviewed_executions,
        human_review_records=review_record_count,
        distinct_operators=len(operators),
        consensus_binary_cases=consensus_cases,
        double_labelled_binary_cases=double_labelled_binary_cases,
        double_labelled_consensus_cases=double_labelled_consensus_cases,
        eligible_sample_count=len(samples),
    )
    exclusions = CalibrationExclusions(
        disagreement_case_ids=tuple(sorted(disagreement_ids, key=str)),
        uncertain_case_ids=tuple(sorted(uncertain_ids, key=str)),
        unlabeled_case_ids=tuple(sorted(unlabeled_ids, key=str)),
        no_prediction_case_ids=tuple(sorted(no_prediction_ids, key=str)),
    )
    return _build_snapshot(
        scope_type=scope_type,
        scope_id=scope_id,
        snapshot_origin="CALCULATED",
        judge_enabled=True,
        evaluator_fingerprint=evaluator_fingerprint,
        source_counts=counts,
        exclusions=exclusions,
        eligible_case_execution_ids=tuple(
            uuid.UUID(item["case_execution_id"]) for item in sample_manifest
        ),
        sample_set_sha256=_sample_set_sha256(sample_manifest),
        operator_agreement=ratio_metric(
            double_labelled_agreement_cases,
            double_labelled_binary_cases,
        ),
        cohens_kappa=_cohens_kappa(comparable_double_labels),
        metrics=report,
    )


def load_judge_calibrations(
    session: Session,
    *,
    scope_type: Literal["PROJECT", "WORKSPACE"],
    scope_id: uuid.UUID,
    evaluator_fingerprint: str | None = None,
) -> JudgeCalibrationScopeResponse:
    if scope_type == "PROJECT":
        if session.get(Project, scope_id) is None:
            raise CalibrationScopeNotFoundError("project not found")
    elif session.get(Workspace, scope_id) is None:
        raise CalibrationScopeNotFoundError("workspace not found")

    rows = _scope_rows(
        session,
        scope_type=scope_type,
        scope_id=scope_id,
        evaluator_fingerprint=evaluator_fingerprint,
    )
    judges: dict[
        str,
        dict[uuid.UUID, dict[uuid.UUID, JudgeResult]],
    ] = {}
    reviews: dict[uuid.UUID, dict[uuid.UUID, HumanReview]] = {}
    severities: dict[uuid.UUID, str] = {}
    for judge, case, review in rows:
        execution_id = judge.case_execution_id
        judges.setdefault(judge.evaluator_fingerprint, {}).setdefault(
            execution_id, {}
        )[judge.id] = judge
        severities[execution_id] = case.severity
        if review is not None:
            reviews.setdefault(execution_id, {})[review.id] = review

    fingerprints = set(judges)
    if evaluator_fingerprint is not None:
        fingerprints.add(evaluator_fingerprint)
    calibrations = tuple(
        _snapshot_for_fingerprint(
            scope_type=scope_type,
            scope_id=scope_id,
            evaluator_fingerprint=fingerprint,
            judges_by_execution=judges.get(fingerprint, {}),
            reviews_by_execution=reviews,
            severity_by_execution=severities,
        )
        for fingerprint in sorted(fingerprints)
    )
    return JudgeCalibrationScopeResponse(
        scope_type=scope_type,
        scope_id=scope_id,
        calibrations=calibrations,
    )


def load_project_calibration_snapshot(
    session: Session,
    *,
    project_id: uuid.UUID,
    evaluator_fingerprint: str,
) -> JudgeCalibrationSnapshot:
    response = load_judge_calibrations(
        session,
        scope_type="PROJECT",
        scope_id=project_id,
        evaluator_fingerprint=evaluator_fingerprint,
    )
    if len(response.calibrations) != 1:
        raise JudgeCalibrationError("expected exactly one evaluator calibration")
    return response.calibrations[0]


def validate_frozen_calibration(
    value: Mapping[str, Any],
) -> JudgeCalibrationSnapshot:
    raw = dict(value)
    digest = raw.get("calibration_sha256")
    if not isinstance(digest, str):
        raise FrozenCalibrationError("frozen Judge calibration hash is missing")
    unsigned = {key: item for key, item in raw.items() if key != "calibration_sha256"}
    if canonical_sha256(unsigned) != digest:
        raise FrozenCalibrationError("frozen Judge calibration hash does not match")
    try:
        return JudgeCalibrationSnapshot.model_validate(raw)
    except ValidationError as exc:
        raise FrozenCalibrationError("frozen Judge calibration schema is invalid") from exc


__all__ = [
    "CalibrationCapacityError",
    "CalibrationScopeNotFoundError",
    "FrozenCalibrationError",
    "JudgeCalibrationError",
    "disabled_project_calibration_snapshot",
    "legacy_unmeasured_project_calibration_snapshot",
    "load_judge_calibrations",
    "load_project_calibration_snapshot",
    "validate_frozen_calibration",
]
