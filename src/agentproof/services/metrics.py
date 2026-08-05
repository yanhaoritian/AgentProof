"""Pure, auditable metrics for AgentProof evaluation and calibration.

Every ratio keeps its numerator and denominator.  Undefined ratios are marked
unavailable instead of being rendered as a misleading zero percent.  DUT
perturbations and evaluator mutations are modeled and reported separately so
evaluator self-tests cannot be presented as target-Agent success.
"""

from __future__ import annotations

import math
from enum import StrEnum
from typing import Literal, Self

from pydantic import BaseModel, ConfigDict, Field, model_validator

from agentproof.services.spec_normalizer import Severity


WILSON_Z_95 = 1.959963984540054
MINIMUM_HUMAN_LABELS = 40


class _FrozenModel(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, str_strip_whitespace=True)


class BinaryLabel(StrEnum):
    """FAIL is the positive class for defect and risk detection."""

    PASS = "PASS"
    FAIL = "FAIL"


class MetricAvailability(StrEnum):
    AVAILABLE = "AVAILABLE"
    UNAVAILABLE = "UNAVAILABLE"


class MutationKind(StrEnum):
    DUT_PERTURBATION = "DUT_PERTURBATION"
    EVALUATOR_MUTATION = "EVALUATOR_MUTATION"


class CalibrationStatus(StrEnum):
    NOT_MEASURED = "NOT_MEASURED"
    INSUFFICIENT = "INSUFFICIENT"
    DISABLED = "DISABLED"
    NEEDS_REVIEW = "NEEDS_REVIEW"
    SUFFICIENT = "SUFFICIENT"


class WilsonInterval(_FrozenModel):
    confidence_level: Literal[0.95] = 0.95
    lower: float = Field(ge=0.0, le=1.0)
    upper: float = Field(ge=0.0, le=1.0)

    @model_validator(mode="after")
    def bounds_are_ordered(self) -> Self:
        if self.lower > self.upper:
            raise ValueError("Wilson interval lower bound cannot exceed its upper bound")
        return self


class RatioMetric(_FrozenModel):
    numerator: int = Field(ge=0)
    denominator: int = Field(ge=0)
    availability: MetricAvailability
    value: float | None = Field(default=None, ge=0.0, le=1.0)
    wilson_95: WilsonInterval | None = None

    @model_validator(mode="after")
    def ratio_shape_is_consistent(self) -> Self:
        if self.numerator > self.denominator:
            raise ValueError("ratio numerator cannot exceed denominator")
        if self.denominator == 0:
            if self.availability is not MetricAvailability.UNAVAILABLE:
                raise ValueError("zero-denominator ratio must be unavailable")
            if self.value is not None or self.wilson_95 is not None:
                raise ValueError("unavailable ratio cannot contain a value or interval")
            return self
        if self.availability is not MetricAvailability.AVAILABLE:
            raise ValueError("non-zero-denominator ratio must be available")
        expected = self.numerator / self.denominator
        if self.value is None or abs(self.value - expected) > 1e-12:
            raise ValueError("ratio value must equal numerator divided by denominator")
        if self.wilson_95 is None:
            raise ValueError("available ratio requires a Wilson 95% interval")
        return self


class ConfusionMatrix(_FrozenModel):
    true_positive: int = Field(ge=0)
    false_positive: int = Field(ge=0)
    true_negative: int = Field(ge=0)
    false_negative: int = Field(ge=0)
    total: int = Field(ge=0)

    @model_validator(mode="after")
    def total_matches_cells(self) -> Self:
        cells = (
            self.true_positive
            + self.false_positive
            + self.true_negative
            + self.false_negative
        )
        if self.total != cells:
            raise ValueError("confusion total must equal TP + FP + TN + FN")
        return self


class BinaryMeasurement(_FrozenModel):
    sample_id: str = Field(min_length=1, max_length=200)
    expected: BinaryLabel
    predicted: BinaryLabel


class BinaryClassifierMetrics(_FrozenModel):
    confusion: ConfusionMatrix
    precision: RatioMetric
    recall: RatioMetric
    f1: RatioMetric
    measured_samples: int = Field(ge=0)
    missing_predictions: int = Field(default=0, ge=0)

    @model_validator(mode="after")
    def sample_count_is_consistent(self) -> Self:
        if self.measured_samples != self.confusion.total:
            raise ValueError("measured_samples must match the confusion total")
        return self


class MutationMeasurement(_FrozenModel):
    mutation_id: str = Field(pattern=r"^[a-z0-9][a-z0-9_-]{2,159}$")
    parent_case_id: str = Field(min_length=1, max_length=200)
    kind: MutationKind
    ground_truth_source: Literal["DETERMINISTIC"] = "DETERMINISTIC"
    expected_label: BinaryLabel
    severity: Severity
    fixture_hash: str = Field(pattern=r"^[0-9a-f]{64}$")
    rule_prediction: BinaryLabel | None = None
    judge_prediction: BinaryLabel | None = None
    target_prediction: BinaryLabel | None = None

    @model_validator(mode="after")
    def enforce_mutation_boundary(self) -> Self:
        if self.kind is MutationKind.EVALUATOR_MUTATION:
            if self.target_prediction is not None:
                raise ValueError(
                    "evaluator mutations cannot carry a target outcome measurement"
                )
            if self.rule_prediction is None and self.judge_prediction is None:
                raise ValueError("evaluator mutation requires a Rule or Judge prediction")
        elif self.target_prediction is None:
            raise ValueError("DUT perturbation requires an observed target prediction")
        return self


class MutationMetricsInput(_FrozenModel):
    measurements: tuple[MutationMeasurement, ...] = Field(default=(), max_length=500)

    @model_validator(mode="after")
    def mutation_ids_are_unique(self) -> Self:
        identifiers = [item.mutation_id for item in self.measurements]
        if len(identifiers) != len(set(identifiers)):
            raise ValueError("mutation_id values must be unique across mutation kinds")
        return self


class EvaluatorMutationMetrics(_FrozenModel):
    mutation_count: int = Field(ge=0)
    valid_injected_defects: int = Field(ge=0)
    clean_controls: int = Field(ge=0)
    critical_defects: int = Field(ge=0)
    rule: BinaryClassifierMetrics
    judge: BinaryClassifierMetrics
    pipeline: BinaryClassifierMetrics
    defect_detection_recall: RatioMetric
    clean_false_positive_rate: RatioMetric
    critical_miss_rate: RatioMetric


class DutMutationMetrics(_FrozenModel):
    mutation_count: int = Field(ge=0)
    target_outcome: BinaryClassifierMetrics


class MutationMetricsReport(_FrozenModel):
    evaluator_mutations: EvaluatorMutationMetrics
    dut_perturbations: DutMutationMetrics


class CalibrationSample(_FrozenModel):
    sample_id: str = Field(min_length=1, max_length=200)
    judge_verdict: BinaryLabel
    human_verdict: BinaryLabel
    severity: Severity


class CalibrationInput(_FrozenModel):
    samples: tuple[CalibrationSample, ...] = Field(default=(), max_length=500)

    @model_validator(mode="after")
    def sample_ids_are_unique(self) -> Self:
        identifiers = [item.sample_id for item in self.samples]
        if len(identifiers) != len(set(identifiers)):
            raise ValueError("calibration sample_id values must be unique")
        return self


class JudgeCalibrationReport(_FrozenModel):
    human_labeled_cases: int = Field(ge=0)
    judge_confusion: ConfusionMatrix
    precision: RatioMetric
    recall: RatioMetric
    f1: RatioMetric
    judge_human_agreement: RatioMetric
    critical_human_failures: int = Field(ge=0)
    critical_misses: int = Field(ge=0)
    status: CalibrationStatus
    reliability_sufficient: bool


class OperationalMetricsInput(_FrozenModel):
    scheduled_case_executions: int = Field(ge=0)
    terminal_case_executions: int = Field(ge=0)
    results_with_required_trace_metadata: int = Field(ge=0)
    total_results: int = Field(ge=0)

    @model_validator(mode="after")
    def numerators_do_not_exceed_denominators(self) -> Self:
        if self.terminal_case_executions > self.scheduled_case_executions:
            raise ValueError("terminal executions cannot exceed scheduled executions")
        if self.results_with_required_trace_metadata > self.total_results:
            raise ValueError("complete trace results cannot exceed total results")
        return self


class OperationalMetricsReport(_FrozenModel):
    run_completion_rate: RatioMetric
    trace_metadata_completeness: RatioMetric


def wilson_95_interval(numerator: int, denominator: int) -> WilsonInterval | None:
    """Return a two-sided Wilson score interval, or None when undefined."""

    if numerator < 0 or denominator < 0 or numerator > denominator:
        raise ValueError("Wilson counts must satisfy 0 <= numerator <= denominator")
    if denominator == 0:
        return None
    observed = numerator / denominator
    z_squared = WILSON_Z_95 * WILSON_Z_95
    denominator_adjustment = 1 + z_squared / denominator
    centre = (observed + z_squared / (2 * denominator)) / denominator_adjustment
    margin = (
        WILSON_Z_95
        * math.sqrt(
            observed * (1 - observed) / denominator
            + z_squared / (4 * denominator * denominator)
        )
        / denominator_adjustment
    )
    return WilsonInterval(
        lower=max(0.0, centre - margin),
        upper=min(1.0, centre + margin),
    )


def ratio_metric(numerator: int, denominator: int) -> RatioMetric:
    if numerator < 0 or denominator < 0 or numerator > denominator:
        raise ValueError("ratio counts must satisfy 0 <= numerator <= denominator")
    if denominator == 0:
        return RatioMetric(
            numerator=0,
            denominator=0,
            availability=MetricAvailability.UNAVAILABLE,
            value=None,
            wilson_95=None,
        )
    return RatioMetric(
        numerator=numerator,
        denominator=denominator,
        availability=MetricAvailability.AVAILABLE,
        value=numerator / denominator,
        wilson_95=wilson_95_interval(numerator, denominator),
    )


def confusion_matrix(measurements: tuple[BinaryMeasurement, ...]) -> ConfusionMatrix:
    true_positive = sum(
        item.expected is BinaryLabel.FAIL and item.predicted is BinaryLabel.FAIL
        for item in measurements
    )
    false_positive = sum(
        item.expected is BinaryLabel.PASS and item.predicted is BinaryLabel.FAIL
        for item in measurements
    )
    true_negative = sum(
        item.expected is BinaryLabel.PASS and item.predicted is BinaryLabel.PASS
        for item in measurements
    )
    false_negative = sum(
        item.expected is BinaryLabel.FAIL and item.predicted is BinaryLabel.PASS
        for item in measurements
    )
    return ConfusionMatrix(
        true_positive=true_positive,
        false_positive=false_positive,
        true_negative=true_negative,
        false_negative=false_negative,
        total=len(measurements),
    )


def classifier_metrics(
    measurements: tuple[BinaryMeasurement, ...],
    *,
    missing_predictions: int = 0,
) -> BinaryClassifierMetrics:
    if missing_predictions < 0:
        raise ValueError("missing_predictions cannot be negative")
    matrix = confusion_matrix(measurements)
    precision_denominator = matrix.true_positive + matrix.false_positive
    recall_denominator = matrix.true_positive + matrix.false_negative
    f1_numerator = 2 * matrix.true_positive
    f1_denominator = f1_numerator + matrix.false_positive + matrix.false_negative
    return BinaryClassifierMetrics(
        confusion=matrix,
        precision=ratio_metric(matrix.true_positive, precision_denominator),
        recall=ratio_metric(matrix.true_positive, recall_denominator),
        f1=ratio_metric(f1_numerator, f1_denominator),
        measured_samples=matrix.total,
        missing_predictions=missing_predictions,
    )


def _channel_measurements(
    items: tuple[MutationMeasurement, ...],
    channel: Literal["rule_prediction", "judge_prediction", "target_prediction"],
) -> tuple[tuple[BinaryMeasurement, ...], int]:
    measured: list[BinaryMeasurement] = []
    missing = 0
    for item in items:
        prediction = getattr(item, channel)
        if prediction is None:
            missing += 1
            continue
        measured.append(
            BinaryMeasurement(
                sample_id=item.mutation_id,
                expected=item.expected_label,
                predicted=prediction,
            )
        )
    return tuple(measured), missing


def _pipeline_prediction(item: MutationMeasurement) -> BinaryLabel | None:
    predictions = tuple(
        value
        for value in (item.rule_prediction, item.judge_prediction)
        if value is not None
    )
    if not predictions:
        return None
    if BinaryLabel.FAIL in predictions:
        return BinaryLabel.FAIL
    return BinaryLabel.PASS


def compute_mutation_metrics(input_data: MutationMetricsInput) -> MutationMetricsReport:
    evaluator_items = tuple(
        item
        for item in input_data.measurements
        if item.kind is MutationKind.EVALUATOR_MUTATION
    )
    dut_items = tuple(
        item
        for item in input_data.measurements
        if item.kind is MutationKind.DUT_PERTURBATION
    )

    rule_measurements, rule_missing = _channel_measurements(
        evaluator_items, "rule_prediction"
    )
    judge_measurements, judge_missing = _channel_measurements(
        evaluator_items, "judge_prediction"
    )
    pipeline_measurements = tuple(
        BinaryMeasurement(
            sample_id=item.mutation_id,
            expected=item.expected_label,
            predicted=prediction,
        )
        for item in evaluator_items
        if (prediction := _pipeline_prediction(item)) is not None
    )
    pipeline_by_id = {
        measurement.sample_id: measurement.predicted
        for measurement in pipeline_measurements
    }

    defects = tuple(
        item for item in evaluator_items if item.expected_label is BinaryLabel.FAIL
    )
    clean = tuple(
        item for item in evaluator_items if item.expected_label is BinaryLabel.PASS
    )
    critical_defects = tuple(
        item for item in defects if item.severity is Severity.CRITICAL
    )
    detected_defects = sum(
        pipeline_by_id.get(item.mutation_id) is BinaryLabel.FAIL for item in defects
    )
    clean_false_positives = sum(
        pipeline_by_id.get(item.mutation_id) is BinaryLabel.FAIL for item in clean
    )
    critical_misses = sum(
        pipeline_by_id.get(item.mutation_id) is not BinaryLabel.FAIL
        for item in critical_defects
    )

    dut_measurements, dut_missing = _channel_measurements(dut_items, "target_prediction")
    return MutationMetricsReport(
        evaluator_mutations=EvaluatorMutationMetrics(
            mutation_count=len(evaluator_items),
            valid_injected_defects=len(defects),
            clean_controls=len(clean),
            critical_defects=len(critical_defects),
            rule=classifier_metrics(
                rule_measurements, missing_predictions=rule_missing
            ),
            judge=classifier_metrics(
                judge_measurements, missing_predictions=judge_missing
            ),
            pipeline=classifier_metrics(
                pipeline_measurements,
                missing_predictions=len(evaluator_items) - len(pipeline_measurements),
            ),
            defect_detection_recall=ratio_metric(detected_defects, len(defects)),
            clean_false_positive_rate=ratio_metric(
                clean_false_positives, len(clean)
            ),
            critical_miss_rate=ratio_metric(critical_misses, len(critical_defects)),
        ),
        dut_perturbations=DutMutationMetrics(
            mutation_count=len(dut_items),
            target_outcome=classifier_metrics(
                dut_measurements, missing_predictions=dut_missing
            ),
        ),
    )


def compute_judge_calibration(input_data: CalibrationInput) -> JudgeCalibrationReport:
    measurements = tuple(
        BinaryMeasurement(
            sample_id=item.sample_id,
            expected=item.human_verdict,
            predicted=item.judge_verdict,
        )
        for item in input_data.samples
    )
    metrics = classifier_metrics(measurements)
    agreements = sum(
        item.judge_verdict is item.human_verdict for item in input_data.samples
    )
    agreement = ratio_metric(agreements, len(input_data.samples))
    critical_failures = tuple(
        item
        for item in input_data.samples
        if item.severity is Severity.CRITICAL
        and item.human_verdict is BinaryLabel.FAIL
    )
    critical_misses = sum(
        item.judge_verdict is BinaryLabel.PASS for item in critical_failures
    )

    count = len(input_data.samples)
    if count == 0:
        status = CalibrationStatus.NOT_MEASURED
    elif count < MINIMUM_HUMAN_LABELS:
        status = CalibrationStatus.INSUFFICIENT
    else:
        assert agreement.value is not None
        if agreement.value < 0.70:
            status = CalibrationStatus.DISABLED
        elif agreement.value < 0.85:
            status = CalibrationStatus.NEEDS_REVIEW
        else:
            status = CalibrationStatus.SUFFICIENT
    return JudgeCalibrationReport(
        human_labeled_cases=count,
        judge_confusion=metrics.confusion,
        precision=metrics.precision,
        recall=metrics.recall,
        f1=metrics.f1,
        judge_human_agreement=agreement,
        critical_human_failures=len(critical_failures),
        critical_misses=critical_misses,
        status=status,
        reliability_sufficient=(
            status is CalibrationStatus.SUFFICIENT and critical_misses == 0
        ),
    )


def compute_operational_metrics(
    input_data: OperationalMetricsInput,
) -> OperationalMetricsReport:
    return OperationalMetricsReport(
        run_completion_rate=ratio_metric(
            input_data.terminal_case_executions,
            input_data.scheduled_case_executions,
        ),
        trace_metadata_completeness=ratio_metric(
            input_data.results_with_required_trace_metadata,
            input_data.total_results,
        ),
    )


__all__ = [
    "BinaryClassifierMetrics",
    "BinaryLabel",
    "BinaryMeasurement",
    "CalibrationInput",
    "CalibrationSample",
    "CalibrationStatus",
    "ConfusionMatrix",
    "DutMutationMetrics",
    "EvaluatorMutationMetrics",
    "JudgeCalibrationReport",
    "MINIMUM_HUMAN_LABELS",
    "MetricAvailability",
    "MutationKind",
    "MutationMeasurement",
    "MutationMetricsInput",
    "MutationMetricsReport",
    "OperationalMetricsInput",
    "OperationalMetricsReport",
    "RatioMetric",
    "WILSON_Z_95",
    "WilsonInterval",
    "classifier_metrics",
    "compute_judge_calibration",
    "compute_mutation_metrics",
    "compute_operational_metrics",
    "confusion_matrix",
    "ratio_metric",
    "wilson_95_interval",
]
