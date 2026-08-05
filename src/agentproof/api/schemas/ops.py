from __future__ import annotations

from datetime import datetime
from enum import StrEnum
from typing import Literal, Self

from pydantic import BaseModel, ConfigDict, Field, model_validator

from agentproof.domain.enums import CaseOutcome, JobState
from agentproof.services.metrics import WilsonInterval, wilson_95_interval


class MeasurementStatus(StrEnum):
    MEASURED = "MEASURED"
    NOT_MEASURED = "NOT_MEASURED"


class _FrozenResponseModel(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class JobLagMetric(_FrozenResponseModel):
    status: MeasurementStatus
    eligible_ready_jobs: int = Field(ge=0)
    oldest_eligible_lag_seconds: float | None = Field(default=None, ge=0.0)

    @model_validator(mode="after")
    def status_matches_sample(self) -> Self:
        if self.eligible_ready_jobs == 0:
            if (
                self.status is not MeasurementStatus.NOT_MEASURED
                or self.oldest_eligible_lag_seconds is not None
            ):
                raise ValueError("empty Job Lag must be NOT_MEASURED with a null value")
        elif (
            self.status is not MeasurementStatus.MEASURED
            or self.oldest_eligible_lag_seconds is None
        ):
            raise ValueError("non-empty Job Lag must be measured")
        return self


class JobMetrics(_FrozenResponseModel):
    state_counts: dict[JobState, int]
    lag: JobLagMetric

    @model_validator(mode="after")
    def all_states_are_present(self) -> Self:
        if set(self.state_counts) != set(JobState):
            raise ValueError("Job state counts must include every persisted state")
        if any(value < 0 for value in self.state_counts.values()):
            raise ValueError("Job state counts cannot be negative")
        return self


class TerminalRunDurationMetric(_FrozenResponseModel):
    status: MeasurementStatus
    basis: Literal["created_at_to_updated_at"] = "created_at_to_updated_at"
    terminal_runs: int = Field(ge=0)
    measured_runs: int = Field(ge=0)
    minimum_seconds: float | None = Field(default=None, ge=0.0)
    average_seconds: float | None = Field(default=None, ge=0.0)
    maximum_seconds: float | None = Field(default=None, ge=0.0)

    @model_validator(mode="after")
    def measurement_is_consistent(self) -> Self:
        values = (self.minimum_seconds, self.average_seconds, self.maximum_seconds)
        if self.measured_runs > self.terminal_runs:
            raise ValueError("measured Run durations cannot exceed terminal Runs")
        if self.measured_runs == 0:
            if self.status is not MeasurementStatus.NOT_MEASURED or any(
                value is not None for value in values
            ):
                raise ValueError("empty Run duration must be NOT_MEASURED with null values")
            return self
        if self.status is not MeasurementStatus.MEASURED or any(
            value is None for value in values
        ):
            raise ValueError("non-empty Run duration must be measured")
        minimum, average, maximum = values
        assert minimum is not None and average is not None and maximum is not None
        if not minimum <= average <= maximum:
            raise ValueError("Run duration summary is not ordered")
        return self


class RunMetrics(_FrozenResponseModel):
    terminal_duration: TerminalRunDurationMetric


class CaseMetrics(_FrozenResponseModel):
    outcome_counts: dict[CaseOutcome, int]
    nonterminal_cases: int = Field(ge=0)

    @model_validator(mode="after")
    def all_outcomes_are_present(self) -> Self:
        if set(self.outcome_counts) != set(CaseOutcome):
            raise ValueError("Case outcome counts must include every persisted outcome")
        if any(value < 0 for value in self.outcome_counts.values()):
            raise ValueError("Case outcome counts cannot be negative")
        return self


class ErrorRatioMetric(_FrozenResponseModel):
    status: MeasurementStatus
    numerator: int = Field(ge=0)
    denominator: int = Field(ge=0)
    value: float | None = Field(default=None, ge=0.0, le=1.0)
    wilson_95: WilsonInterval | None = None

    @model_validator(mode="after")
    def ratio_is_consistent(self) -> Self:
        if self.numerator > self.denominator:
            raise ValueError("error numerator cannot exceed its denominator")
        if self.denominator == 0:
            if (
                self.numerator != 0
                or self.status is not MeasurementStatus.NOT_MEASURED
                or self.value is not None
                or self.wilson_95 is not None
            ):
                raise ValueError("empty error denominator must be NOT_MEASURED and null")
        else:
            if (
                self.status is not MeasurementStatus.MEASURED
                or self.value is None
                or self.wilson_95 is None
            ):
                raise ValueError("non-empty error denominator must be measured")
            expected = self.numerator / self.denominator
            if abs(self.value - expected) > 1e-12:
                raise ValueError("error value must equal numerator divided by denominator")
            expected_interval = wilson_95_interval(self.numerator, self.denominator)
            assert expected_interval is not None and self.wilson_95 is not None
            if (
                abs(self.wilson_95.lower - expected_interval.lower) > 1e-12
                or abs(self.wilson_95.upper - expected_interval.upper) > 1e-12
            ):
                raise ValueError("error Wilson interval must match the raw counts")
        return self


class ErrorMetrics(_FrozenResponseModel):
    target: ErrorRatioMetric
    judge: ErrorRatioMetric


class TokenCostAggregate(_FrozenResponseModel):
    record_count: int = Field(ge=0)
    token_sample_count: int = Field(ge=0)
    token_status: MeasurementStatus
    input_tokens: int | None = Field(default=None, ge=0)
    output_tokens: int | None = Field(default=None, ge=0)
    total_tokens: int | None = Field(default=None, ge=0)
    cost_sample_count: int = Field(ge=0)
    cost_status: MeasurementStatus
    cost_units: float | None = Field(default=None, ge=0.0)

    @model_validator(mode="after")
    def samples_and_totals_are_consistent(self) -> Self:
        if self.token_sample_count > self.record_count:
            raise ValueError("token samples cannot exceed source records")
        if self.cost_sample_count > self.record_count:
            raise ValueError("cost samples cannot exceed source records")

        token_values = (self.input_tokens, self.output_tokens, self.total_tokens)
        if self.token_sample_count == 0:
            if self.token_status is not MeasurementStatus.NOT_MEASURED or any(
                value is not None for value in token_values
            ):
                raise ValueError("empty token sample must be NOT_MEASURED with null totals")
        else:
            if self.token_status is not MeasurementStatus.MEASURED or any(
                value is None for value in token_values
            ):
                raise ValueError("non-empty token sample must be measured")
            assert self.input_tokens is not None and self.output_tokens is not None
            if self.total_tokens != self.input_tokens + self.output_tokens:
                raise ValueError("total_tokens must equal input_tokens plus output_tokens")

        if self.cost_sample_count == 0:
            if (
                self.cost_status is not MeasurementStatus.NOT_MEASURED
                or self.cost_units is not None
            ):
                raise ValueError("empty cost sample must be NOT_MEASURED with a null total")
        elif self.cost_status is not MeasurementStatus.MEASURED or self.cost_units is None:
            raise ValueError("non-empty cost sample must be measured")
        return self


class TokenCostMetrics(_FrozenResponseModel):
    case_executions: TokenCostAggregate
    judge_results: TokenCostAggregate
    observed_total: TokenCostAggregate


class OpsMetricsResponse(_FrozenResponseModel):
    schema_version: Literal["agentproof.ops-metrics.v1"] = "agentproof.ops-metrics.v1"
    observed_at: datetime
    jobs: JobMetrics
    runs: RunMetrics
    cases: CaseMetrics
    errors: ErrorMetrics
    token_cost: TokenCostMetrics


__all__ = [
    "CaseMetrics",
    "ErrorMetrics",
    "ErrorRatioMetric",
    "JobLagMetric",
    "JobMetrics",
    "MeasurementStatus",
    "OpsMetricsResponse",
    "RunMetrics",
    "TerminalRunDurationMetric",
    "TokenCostAggregate",
    "TokenCostMetrics",
]
