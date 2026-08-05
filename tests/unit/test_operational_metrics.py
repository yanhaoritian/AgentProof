from datetime import UTC, datetime, timedelta

import pytest

from agentproof.api.schemas.ops import MeasurementStatus
from agentproof.application.operational_metrics import (
    build_error_ratio,
    summarize_terminal_run_durations,
    summarize_token_cost,
)


def test_empty_error_denominator_is_explicitly_not_measured() -> None:
    metric = build_error_ratio(numerator=0, denominator=0)

    assert metric.status is MeasurementStatus.NOT_MEASURED
    assert metric.numerator == 0
    assert metric.denominator == 0
    assert metric.value is None
    assert metric.wilson_95 is None


def test_nonempty_error_ratio_preserves_counts() -> None:
    metric = build_error_ratio(numerator=2, denominator=5)

    assert metric.status is MeasurementStatus.MEASURED
    assert metric.numerator == 2
    assert metric.denominator == 5
    assert metric.value == pytest.approx(0.4)
    assert metric.wilson_95 is not None
    assert metric.wilson_95.lower == pytest.approx(0.11762077423264788)
    assert metric.wilson_95.upper == pytest.approx(0.769275718723987)


@pytest.mark.parametrize(
    ("numerator", "denominator"),
    [(-1, 1), (0, -1), (2, 1)],
)
def test_invalid_error_ratio_counts_are_rejected(
    numerator: int,
    denominator: int,
) -> None:
    with pytest.raises(ValueError, match="invalid error ratio counts"):
        build_error_ratio(numerator=numerator, denominator=denominator)


def test_terminal_run_duration_reports_samples_and_ignores_invalid_clock() -> None:
    started = datetime(2026, 8, 5, 1, 0, tzinfo=UTC)
    metric = summarize_terminal_run_durations(
        [
            (started, started + timedelta(seconds=10)),
            (started, started + timedelta(seconds=20)),
            (started, started - timedelta(seconds=1)),
        ]
    )

    assert metric.status is MeasurementStatus.MEASURED
    assert metric.basis == "created_at_to_updated_at"
    assert metric.terminal_runs == 3
    assert metric.measured_runs == 2
    assert metric.minimum_seconds == 10
    assert metric.average_seconds == 15
    assert metric.maximum_seconds == 20


def test_empty_terminal_duration_is_not_measured() -> None:
    metric = summarize_terminal_run_durations([])

    assert metric.status is MeasurementStatus.NOT_MEASURED
    assert metric.terminal_runs == 0
    assert metric.measured_runs == 0
    assert metric.minimum_seconds is None
    assert metric.average_seconds is None
    assert metric.maximum_seconds is None


def test_token_cost_summary_discloses_partial_measurement() -> None:
    metric = summarize_token_cost(
        [
            {"input_tokens": 10, "output_tokens": 2, "cost_units": 1},
            {"input_tokens": 3, "output_tokens": 4},
            {"input_tokens": True, "output_tokens": 9, "cost_units": -1},
        ]
    )

    assert metric.record_count == 3
    assert metric.token_status is MeasurementStatus.MEASURED
    assert metric.token_sample_count == 2
    assert metric.input_tokens == 13
    assert metric.output_tokens == 6
    assert metric.total_tokens == 19
    assert metric.cost_status is MeasurementStatus.MEASURED
    assert metric.cost_sample_count == 1
    assert metric.cost_units == 1


def test_missing_token_and_cost_samples_stay_null() -> None:
    metric = summarize_token_cost([{}, [], {"input_tokens": 1}])

    assert metric.record_count == 3
    assert metric.token_status is MeasurementStatus.NOT_MEASURED
    assert metric.token_sample_count == 0
    assert metric.input_tokens is None
    assert metric.output_tokens is None
    assert metric.total_tokens is None
    assert metric.cost_status is MeasurementStatus.NOT_MEASURED
    assert metric.cost_sample_count == 0
    assert metric.cost_units is None
