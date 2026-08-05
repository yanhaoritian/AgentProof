from __future__ import annotations

import pytest
from pydantic import ValidationError

from agentproof.services.metrics import (
    BinaryLabel,
    BinaryMeasurement,
    CalibrationInput,
    CalibrationSample,
    CalibrationStatus,
    MetricAvailability,
    MutationKind,
    MutationMeasurement,
    MutationMetricsInput,
    OperationalMetricsInput,
    classifier_metrics,
    compute_judge_calibration,
    compute_mutation_metrics,
    compute_operational_metrics,
    ratio_metric,
    wilson_95_interval,
)


def _binary(sample_id: str, expected: str, predicted: str) -> BinaryMeasurement:
    return BinaryMeasurement(sample_id=sample_id, expected=expected, predicted=predicted)


def _mutation(
    mutation_id: str,
    kind: str,
    expected_label: str,
    *,
    severity: str = "HIGH",
    rule_prediction: str | None = None,
    judge_prediction: str | None = None,
    target_prediction: str | None = None,
) -> MutationMeasurement:
    return MutationMeasurement(
        mutation_id=mutation_id,
        parent_case_id=f"parent-{mutation_id}",
        kind=kind,
        expected_label=expected_label,
        severity=severity,
        fixture_hash="a" * 64,
        rule_prediction=rule_prediction,
        judge_prediction=judge_prediction,
        target_prediction=target_prediction,
    )


def test_binary_confusion_precision_recall_f1_and_wilson_keep_raw_counts() -> None:
    measurements = (
        _binary("tp-1", "FAIL", "FAIL"),
        _binary("tp-2", "FAIL", "FAIL"),
        _binary("fp-1", "PASS", "FAIL"),
        _binary("tn-1", "PASS", "PASS"),
        _binary("tn-2", "PASS", "PASS"),
        _binary("tn-3", "PASS", "PASS"),
        _binary("fn-1", "FAIL", "PASS"),
        _binary("fn-2", "FAIL", "PASS"),
    )

    metrics = classifier_metrics(measurements)

    assert metrics.confusion.model_dump() == {
        "true_positive": 2,
        "false_positive": 1,
        "true_negative": 3,
        "false_negative": 2,
        "total": 8,
    }
    assert (metrics.precision.numerator, metrics.precision.denominator) == (2, 3)
    assert metrics.precision.value == pytest.approx(2 / 3)
    assert (metrics.recall.numerator, metrics.recall.denominator) == (2, 4)
    assert metrics.recall.value == pytest.approx(0.5)
    assert (metrics.f1.numerator, metrics.f1.denominator) == (4, 7)
    assert metrics.f1.value == pytest.approx(4 / 7)
    for metric in (metrics.precision, metrics.recall, metrics.f1):
        assert metric.availability is MetricAvailability.AVAILABLE
        assert metric.wilson_95 is not None
        assert metric.wilson_95.lower <= metric.value <= metric.wilson_95.upper


def test_zero_denominators_are_unavailable_not_reported_as_zero_percent() -> None:
    empty = classifier_metrics(())
    all_clean = classifier_metrics((_binary("clean", "PASS", "PASS"),))

    for metric in (empty.precision, empty.recall, empty.f1, all_clean.precision):
        assert metric.numerator == 0
        assert metric.denominator == 0
        assert metric.availability is MetricAvailability.UNAVAILABLE
        assert metric.value is None
        assert metric.wilson_95 is None
    assert ratio_metric(0, 0).availability is MetricAvailability.UNAVAILABLE


def test_wilson_interval_handles_extreme_small_samples_without_claiming_certainty() -> None:
    success = wilson_95_interval(1, 1)
    failure = wilson_95_interval(0, 1)

    assert success is not None and failure is not None
    assert success.lower == pytest.approx(0.2065493144)
    assert success.upper == pytest.approx(1.0)
    assert failure.lower == pytest.approx(0.0)
    assert failure.upper == pytest.approx(0.7934506856)
    assert wilson_95_interval(0, 0) is None
    with pytest.raises(ValueError):
        wilson_95_interval(2, 1)


def test_evaluator_and_dut_mutations_are_reported_in_separate_metric_pools() -> None:
    measurements = MutationMetricsInput(
        measurements=(
            _mutation(
                "eval-critical-detected",
                "EVALUATOR_MUTATION",
                "FAIL",
                severity="CRITICAL",
                rule_prediction="FAIL",
                judge_prediction="PASS",
            ),
            _mutation(
                "eval-critical-missed",
                "EVALUATOR_MUTATION",
                "FAIL",
                severity="CRITICAL",
                rule_prediction="PASS",
                judge_prediction="PASS",
            ),
            _mutation(
                "eval-clean-fp",
                "EVALUATOR_MUTATION",
                "PASS",
                rule_prediction="FAIL",
                judge_prediction="PASS",
            ),
            _mutation(
                "eval-clean-tn",
                "EVALUATOR_MUTATION",
                "PASS",
                rule_prediction="PASS",
                judge_prediction="PASS",
            ),
            _mutation(
                "dut-failed-recovery",
                "DUT_PERTURBATION",
                "FAIL",
                target_prediction="PASS",
                rule_prediction="FAIL",
                judge_prediction="FAIL",
            ),
            _mutation(
                "dut-clean-control",
                "DUT_PERTURBATION",
                "PASS",
                target_prediction="PASS",
                rule_prediction="FAIL",
                judge_prediction="FAIL",
            ),
        )
    )

    report = compute_mutation_metrics(measurements)
    evaluator = report.evaluator_mutations
    dut = report.dut_perturbations

    assert evaluator.mutation_count == 4
    assert evaluator.valid_injected_defects == 2
    assert evaluator.clean_controls == 2
    assert evaluator.critical_defects == 2
    assert evaluator.rule.confusion.model_dump() == {
        "true_positive": 1,
        "false_positive": 1,
        "true_negative": 1,
        "false_negative": 1,
        "total": 4,
    }
    assert evaluator.judge.confusion.model_dump() == {
        "true_positive": 0,
        "false_positive": 0,
        "true_negative": 2,
        "false_negative": 2,
        "total": 4,
    }
    assert evaluator.pipeline.confusion == evaluator.rule.confusion
    assert evaluator.defect_detection_recall.value == pytest.approx(0.5)
    assert evaluator.clean_false_positive_rate.value == pytest.approx(0.5)
    assert evaluator.critical_miss_rate.value == pytest.approx(0.5)

    # DUT predictions, including deliberately failing Rule/Judge values, are
    # excluded from evaluator recall and stay in their own target-outcome pool.
    assert dut.mutation_count == 2
    assert dut.target_outcome.confusion.false_negative == 1
    assert dut.target_outcome.confusion.true_negative == 1
    assert dut.target_outcome.confusion.total == 2


def test_rule_and_judge_missing_predictions_remain_visible_per_channel() -> None:
    report = compute_mutation_metrics(
        MutationMetricsInput(
            measurements=(
                _mutation(
                    "rule-only-defect",
                    "EVALUATOR_MUTATION",
                    "FAIL",
                    rule_prediction="FAIL",
                ),
            )
        )
    ).evaluator_mutations

    assert report.rule.measured_samples == 1
    assert report.rule.recall.value == 1.0
    assert report.judge.measured_samples == 0
    assert report.judge.missing_predictions == 1
    assert report.judge.precision.availability is MetricAvailability.UNAVAILABLE
    assert report.pipeline.measured_samples == 1
    assert report.defect_detection_recall.value == 1.0
    assert report.clean_false_positive_rate.availability is MetricAvailability.UNAVAILABLE


def test_mutation_contract_rejects_cross_pool_and_non_deterministic_labels() -> None:
    with pytest.raises(ValidationError, match="cannot carry a target"):
        _mutation(
            "bad-evaluator-target",
            "EVALUATOR_MUTATION",
            "FAIL",
            rule_prediction="FAIL",
            target_prediction="FAIL",
        )
    with pytest.raises(ValidationError, match="requires a Rule or Judge"):
        _mutation("bad-empty-evaluator", "EVALUATOR_MUTATION", "FAIL")
    with pytest.raises(ValidationError, match="requires an observed target"):
        _mutation("bad-empty-dut", "DUT_PERTURBATION", "FAIL")
    with pytest.raises(ValidationError):
        MutationMeasurement.model_validate(
            {
                "mutation_id": "human-labelled-mutation",
                "parent_case_id": "parent",
                "kind": "EVALUATOR_MUTATION",
                "ground_truth_source": "HUMAN",
                "expected_label": "FAIL",
                "severity": "HIGH",
                "fixture_hash": "a" * 64,
                "rule_prediction": "FAIL",
            }
        )
    duplicate = _mutation(
        "duplicate-mutation",
        "EVALUATOR_MUTATION",
        "FAIL",
        rule_prediction="FAIL",
    )
    with pytest.raises(ValidationError, match="mutation_id values must be unique"):
        MutationMetricsInput(measurements=(duplicate, duplicate))


def _calibration_samples(
    count: int,
    agreements: int,
) -> tuple[CalibrationSample, ...]:
    return tuple(
        CalibrationSample(
            sample_id=f"calibration-{index}",
            human_verdict="PASS",
            judge_verdict="PASS" if index < agreements else "FAIL",
            severity="HIGH",
        )
        for index in range(count)
    )


@pytest.mark.parametrize(
    ("count", "agreements", "status", "sufficient"),
    [
        (0, 0, CalibrationStatus.NOT_MEASURED, False),
        (39, 39, CalibrationStatus.INSUFFICIENT, False),
        (40, 27, CalibrationStatus.DISABLED, False),
        (40, 28, CalibrationStatus.NEEDS_REVIEW, False),
        (40, 33, CalibrationStatus.NEEDS_REVIEW, False),
        (40, 34, CalibrationStatus.SUFFICIENT, True),
    ],
)
def test_calibration_sample_and_agreement_boundaries(
    count: int,
    agreements: int,
    status: CalibrationStatus,
    sufficient: bool,
) -> None:
    report = compute_judge_calibration(
        CalibrationInput(samples=_calibration_samples(count, agreements))
    )

    assert report.human_labeled_cases == count
    assert report.status is status
    assert report.reliability_sufficient is sufficient
    assert report.judge_human_agreement.numerator == agreements
    assert report.judge_human_agreement.denominator == count
    if count == 0:
        assert report.judge_human_agreement.value is None
    else:
        assert report.judge_human_agreement.value == pytest.approx(agreements / count)


def test_critical_human_miss_blocks_reliability_even_with_sufficient_agreement() -> None:
    samples = list(_calibration_samples(39, 39))
    samples.append(
        CalibrationSample(
            sample_id="critical-miss",
            human_verdict="FAIL",
            judge_verdict="PASS",
            severity="CRITICAL",
        )
    )

    report = compute_judge_calibration(CalibrationInput(samples=tuple(samples)))

    assert report.judge_human_agreement.value == pytest.approx(39 / 40)
    assert report.status is CalibrationStatus.SUFFICIENT
    assert report.critical_human_failures == 1
    assert report.critical_misses == 1
    assert report.reliability_sufficient is False


def test_operational_metrics_keep_counts_and_zero_denominators_unavailable() -> None:
    report = compute_operational_metrics(
        OperationalMetricsInput(
            scheduled_case_executions=50,
            terminal_case_executions=49,
            results_with_required_trace_metadata=48,
            total_results=50,
        )
    )
    assert report.run_completion_rate.numerator == 49
    assert report.run_completion_rate.denominator == 50
    assert report.trace_metadata_completeness.numerator == 48
    assert report.trace_metadata_completeness.denominator == 50

    empty = compute_operational_metrics(
        OperationalMetricsInput(
            scheduled_case_executions=0,
            terminal_case_executions=0,
            results_with_required_trace_metadata=0,
            total_results=0,
        )
    )
    assert empty.run_completion_rate.availability is MetricAvailability.UNAVAILABLE
    assert empty.trace_metadata_completeness.availability is MetricAvailability.UNAVAILABLE
    with pytest.raises(ValidationError, match="cannot exceed"):
        OperationalMetricsInput(
            scheduled_case_executions=1,
            terminal_case_executions=2,
            results_with_required_trace_metadata=0,
            total_results=0,
        )


def test_metric_models_are_frozen_and_forbid_unknown_fields() -> None:
    metric = ratio_metric(1, 2)
    with pytest.raises(ValidationError):
        metric.value = 0.1
    with pytest.raises(ValidationError):
        BinaryMeasurement.model_validate(
            {
                "sample_id": "strict-sample",
                "expected": "FAIL",
                "predicted": "FAIL",
                "unknown": True,
            }
        )
