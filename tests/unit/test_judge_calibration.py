from __future__ import annotations

import uuid
from types import SimpleNamespace

import pytest

from agentproof.application.judge_calibration import (
    FrozenCalibrationError,
    _cohens_kappa,
    _judge_prediction,
    _resolve_human_consensus,
    _snapshot_for_fingerprint,
    disabled_project_calibration_snapshot,
    validate_frozen_calibration,
)
from agentproof.application.day5_processors import (
    Day5ContractError,
    _frozen_judge_calibration,
    _paired_changes,
)
from agentproof.services.metrics import BinaryLabel, CalibrationStatus


FINGERPRINT = "a" * 64


def _judge(*, verdict: str, status: str = "SUCCEEDED") -> SimpleNamespace:
    return SimpleNamespace(id=uuid.uuid4(), verdict=verdict, status=status)


def _review(
    operator: str,
    *,
    decision: str = "AGREE",
    original: str = "PASS",
    review_round: int = 1,
) -> SimpleNamespace:
    return SimpleNamespace(
        id=uuid.uuid4(),
        operator_id=operator,
        decision=decision,
        original_verdict=original,
        review_round=review_round,
    )


def test_case_level_judge_reduction_never_treats_abstain_or_error_as_pass() -> None:
    assert _judge_prediction([_judge(verdict="pass")]) is BinaryLabel.PASS
    assert _judge_prediction([_judge(verdict="pass"), _judge(verdict="fail")]) is BinaryLabel.FAIL
    assert _judge_prediction([_judge(verdict="abstain")]) is None
    assert _judge_prediction(
        [_judge(verdict="pass"), _judge(verdict="abstain", status="EVALUATOR_ERROR")]
    ) is None


def test_human_consensus_uses_latest_round_per_operator_and_excludes_disagreement() -> None:
    resolution, label, operators = _resolve_human_consensus(
        [
            _review("operator-a", original="PASS", review_round=1),
            _review(
                "operator-a",
                decision="OVERRIDE_FAIL",
                original="PASS",
                review_round=2,
            ),
            _review("operator-b", original="FAIL", review_round=1),
        ]
    )
    assert (resolution, label, operators) == ("CONSENSUS", BinaryLabel.FAIL, 2)

    resolution, label, operators = _resolve_human_consensus(
        [_review("operator-a", original="PASS"), _review("operator-b", original="FAIL")]
    )
    assert (resolution, label, operators) == ("DISAGREEMENT", None, 2)


def test_cohens_kappa_reports_unavailable_reasons_without_inventing_a_value() -> None:
    degenerate = _cohens_kappa(
        [
            {"operator-a": BinaryLabel.PASS, "operator-b": BinaryLabel.PASS},
            {"operator-a": BinaryLabel.PASS, "operator-b": BinaryLabel.PASS},
        ]
    )
    assert degenerate.value is None
    assert degenerate.unavailable_reason == "DEGENERATE_MARGINALS"

    inconsistent = _cohens_kappa(
        [
            {"operator-a": BinaryLabel.PASS, "operator-b": BinaryLabel.FAIL},
            {"operator-a": BinaryLabel.PASS, "operator-c": BinaryLabel.PASS},
        ]
    )
    assert inconsistent.value is None
    assert inconsistent.unavailable_reason == "INCONSISTENT_OPERATOR_PAIRING"


def _calibration_snapshot(*, double_labels: int, extra_double_abstain: bool = False):
    judges: dict[uuid.UUID, dict[uuid.UUID, SimpleNamespace]] = {}
    reviews: dict[uuid.UUID, dict[uuid.UUID, SimpleNamespace]] = {}
    severities: dict[uuid.UUID, str] = {}
    for index in range(40):
        execution_id = uuid.uuid4()
        verdict = "FAIL" if index % 2 else "PASS"
        judge = _judge(verdict=verdict.lower())
        first = _review("primary", original=verdict)
        judges[execution_id] = {judge.id: judge}
        reviews[execution_id] = {first.id: first}
        if index < double_labels:
            second = _review("independent", original=verdict)
            reviews[execution_id][second.id] = second
        severities[execution_id] = "CRITICAL" if index == 1 else "HIGH"
    if extra_double_abstain:
        execution_id = uuid.uuid4()
        judge = _judge(verdict="abstain", status="EVALUATOR_ERROR")
        first = _review("primary", original="PASS")
        second = _review("independent", original="PASS")
        judges[execution_id] = {judge.id: judge}
        reviews[execution_id] = {first.id: first, second.id: second}
        severities[execution_id] = "HIGH"
    return _snapshot_for_fingerprint(
        scope_type="PROJECT",
        scope_id=uuid.uuid4(),
        evaluator_fingerprint=FINGERPRINT,
        judges_by_execution=judges,
        reviews_by_execution=reviews,
        severity_by_execution=severities,
    )


def test_reliability_requires_40_labels_85_percent_no_critical_miss_and_10_double_labels() -> None:
    sufficient = _calibration_snapshot(double_labels=10)
    assert sufficient.metrics.status is CalibrationStatus.SUFFICIENT
    assert sufficient.metrics.reliability_sufficient is True
    assert sufficient.metrics.judge_human_agreement.numerator == 40
    assert sufficient.metrics.judge_human_agreement.denominator == 40
    assert sufficient.metrics.judge_confusion.total == 40
    assert sufficient.metrics.judge_human_agreement.wilson_95 is not None
    assert len(sufficient.eligible_case_execution_ids) == 40
    assert len(sufficient.sample_set_sha256) == 64
    assert sufficient.operator_agreement.numerator == 10
    assert sufficient.operator_agreement.denominator == 10
    assert sufficient.cohens_kappa.availability.value == "AVAILABLE"
    assert sufficient.cohens_kappa.sample_count == 10
    assert sufficient.cohens_kappa.value == 1.0

    insufficient_second_labels = _calibration_snapshot(double_labels=9)
    assert insufficient_second_labels.metrics.status is CalibrationStatus.SUFFICIENT
    assert insufficient_second_labels.metrics.reliability_sufficient is False

    abstention_cannot_supply_the_tenth_eligible_double_label = _calibration_snapshot(
        double_labels=9,
        extra_double_abstain=True,
    )
    assert (
        abstention_cannot_supply_the_tenth_eligible_double_label.source_counts
        .double_labelled_binary_cases
        == 10
    )
    assert (
        abstention_cannot_supply_the_tenth_eligible_double_label.source_counts
        .double_labelled_consensus_cases
        == 9
    )
    assert (
        abstention_cannot_supply_the_tenth_eligible_double_label.metrics
        .reliability_sufficient
        is False
    )


def test_disabled_and_tampered_frozen_snapshots_are_explicit() -> None:
    snapshot = disabled_project_calibration_snapshot(uuid.uuid4())
    assert snapshot.judge_enabled is False
    assert snapshot.metrics.status is CalibrationStatus.DISABLED
    assert snapshot.metrics.reliability_sufficient is False
    assert snapshot.eligible_case_execution_ids == ()
    assert len(snapshot.sample_set_sha256) == 64
    assert snapshot.cohens_kappa.availability.value == "UNAVAILABLE"
    assert snapshot.cohens_kappa.unavailable_reason == "NO_COMPARABLE_DOUBLE_LABELS"
    assert validate_frozen_calibration(snapshot.model_dump(mode="json")) == snapshot

    tampered = snapshot.model_dump(mode="json")
    tampered["metrics"]["status"] = "SUFFICIENT"
    with pytest.raises(FrozenCalibrationError, match="hash does not match"):
        validate_frozen_calibration(tampered)


def test_legacy_run_without_calibration_uses_safe_unmeasured_default() -> None:
    project_id = uuid.uuid4()
    run = SimpleNamespace(
        project_id=project_id,
        frozen_snapshot={
            "judge": {
                "enabled": True,
                "evaluator_fingerprint": FINGERPRINT,
            }
        },
    )

    calibration = _frozen_judge_calibration(run)

    assert calibration.judge_enabled is True
    assert calibration.snapshot_origin == "LEGACY_SAFE_DEFAULT"
    assert calibration.evaluator_fingerprint == FINGERPRINT
    assert calibration.metrics.status is CalibrationStatus.NOT_MEASURED
    assert calibration.metrics.reliability_sufficient is False


def test_day5_rejects_tampered_frozen_calibration_and_preserves_paired_changes() -> None:
    project_id = uuid.uuid4()
    snapshot = disabled_project_calibration_snapshot(project_id).model_dump(mode="json")
    snapshot["metrics"]["status"] = "SUFFICIENT"
    run = SimpleNamespace(
        project_id=project_id,
        frozen_snapshot={
            "judge": {
                "enabled": False,
                "evaluator_fingerprint": None,
                "calibration": snapshot,
            }
        },
    )
    with pytest.raises(Day5ContractError, match="hash does not match"):
        _frozen_judge_calibration(run)

    comparison = SimpleNamespace(
        categories={
            "fixed": [
                {
                    "stable_key": "case-1",
                    "baseline_outcome": "FAIL",
                    "candidate_outcome": "PASS",
                    "severity": "HIGH",
                }
            ],
            "candidate_only": [],
        },
        raw_pair_counts={"fixed": 1},
        strictly_comparable=True,
        comparability_reasons=[],
    )
    paired = _paired_changes(comparison)
    assert paired is not None
    assert [item.stable_key for item in paired.fixed] == ["case-1"]
