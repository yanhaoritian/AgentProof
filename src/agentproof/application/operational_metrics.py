"""Read-only, aggregate operational metrics for the P0 control plane.

The endpoint built on this module intentionally emits no entity identifiers,
payloads, errors, trace contents, or user-controlled labels. Missing samples
remain missing instead of being coerced to zero.
"""

from __future__ import annotations

import math
from collections.abc import Iterable, Mapping, Sequence
from datetime import UTC, datetime
from numbers import Real
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from agentproof.api.schemas.ops import (
    CaseMetrics,
    ErrorMetrics,
    ErrorRatioMetric,
    JobLagMetric,
    JobMetrics,
    MeasurementStatus,
    OpsMetricsResponse,
    RunMetrics,
    TerminalRunDurationMetric,
    TokenCostAggregate,
    TokenCostMetrics,
)
from agentproof.services.metrics import wilson_95_interval
from agentproof.domain.enums import (
    CaseOutcome,
    EvaluationRunState,
    JobState,
    JudgeResultStatus,
)
from agentproof.infrastructure.db.models import (
    CaseExecution,
    EvaluationRun,
    Job,
    JudgeResult,
)


TERMINAL_RUN_STATES = (
    EvaluationRunState.COMPLETED.value,
    EvaluationRunState.CANCELLED.value,
    EvaluationRunState.FAILED.value,
)
TARGET_ERROR_OUTCOMES = frozenset(
    {
        CaseOutcome.TARGET_ERROR,
        CaseOutcome.TARGET_TIMEOUT,
        CaseOutcome.AMBIGUOUS_DELIVERY,
    }
)


def _utc_now() -> datetime:
    return datetime.now(UTC)


def build_error_ratio(*, numerator: int, denominator: int) -> ErrorRatioMetric:
    """Build a ratio without inventing a value for an empty denominator."""

    if numerator < 0 or denominator < 0 or numerator > denominator:
        raise ValueError("invalid error ratio counts")
    if denominator == 0:
        return ErrorRatioMetric(
            status=MeasurementStatus.NOT_MEASURED,
            numerator=0,
            denominator=0,
            value=None,
            wilson_95=None,
        )
    return ErrorRatioMetric(
        status=MeasurementStatus.MEASURED,
        numerator=numerator,
        denominator=denominator,
        value=numerator / denominator,
        wilson_95=wilson_95_interval(numerator, denominator),
    )


def summarize_terminal_run_durations(
    timestamps: Sequence[tuple[datetime, datetime]],
) -> TerminalRunDurationMetric:
    """Summarize persisted Run lifecycle duration, excluding invalid clocks."""

    durations = [
        (updated_at - created_at).total_seconds()
        for created_at, updated_at in timestamps
        if updated_at >= created_at
    ]
    if not durations:
        return TerminalRunDurationMetric(
            status=MeasurementStatus.NOT_MEASURED,
            terminal_runs=len(timestamps),
            measured_runs=0,
        )
    return TerminalRunDurationMetric(
        status=MeasurementStatus.MEASURED,
        terminal_runs=len(timestamps),
        measured_runs=len(durations),
        minimum_seconds=min(durations),
        average_seconds=math.fsum(durations) / len(durations),
        maximum_seconds=max(durations),
    )


def _nonnegative_token(value: object) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        return None
    return value


def _nonnegative_cost(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, Real):
        return None
    result = float(value)
    if result < 0 or not math.isfinite(result):
        return None
    return result


def summarize_token_cost(
    usage_records: Iterable[object],
) -> TokenCostAggregate:
    """Sum only schema-shaped observations and disclose their sample counts."""

    records = list(usage_records)
    input_samples: list[int] = []
    output_samples: list[int] = []
    cost_samples: list[float] = []
    for raw in records:
        usage: Mapping[str, Any] = raw if isinstance(raw, Mapping) else {}
        input_tokens = _nonnegative_token(usage.get("input_tokens"))
        output_tokens = _nonnegative_token(usage.get("output_tokens"))
        if input_tokens is not None and output_tokens is not None:
            input_samples.append(input_tokens)
            output_samples.append(output_tokens)
        cost_units = _nonnegative_cost(usage.get("cost_units"))
        if cost_units is not None:
            cost_samples.append(cost_units)

    token_count = len(input_samples)
    input_total = sum(input_samples) if token_count else None
    output_total = sum(output_samples) if token_count else None
    cost_count = len(cost_samples)
    return TokenCostAggregate(
        record_count=len(records),
        token_sample_count=token_count,
        token_status=(
            MeasurementStatus.MEASURED
            if token_count
            else MeasurementStatus.NOT_MEASURED
        ),
        input_tokens=input_total,
        output_tokens=output_total,
        total_tokens=(
            input_total + output_total
            if input_total is not None and output_total is not None
            else None
        ),
        cost_sample_count=cost_count,
        cost_status=(
            MeasurementStatus.MEASURED
            if cost_count
            else MeasurementStatus.NOT_MEASURED
        ),
        cost_units=math.fsum(cost_samples) if cost_count else None,
    )


def _job_metrics(session: Session, *, observed_at: datetime) -> JobMetrics:
    counts = {state: 0 for state in JobState}
    for raw_state, count in session.execute(
        select(Job.state, func.count(Job.id)).group_by(Job.state)
    ):
        counts[JobState(raw_state)] = int(count)

    eligible_count, oldest_run_after = session.execute(
        select(func.count(Job.id), func.min(Job.run_after)).where(
            Job.state == JobState.READY.value,
            Job.run_after <= observed_at,
        )
    ).one()
    eligible = int(eligible_count)
    lag = None
    if eligible and oldest_run_after is not None:
        lag = max(0.0, (observed_at - oldest_run_after).total_seconds())
    return JobMetrics(
        state_counts=counts,
        lag=JobLagMetric(
            status=(
                MeasurementStatus.MEASURED
                if lag is not None
                else MeasurementStatus.NOT_MEASURED
            ),
            eligible_ready_jobs=eligible,
            oldest_eligible_lag_seconds=lag,
        ),
    )


def _run_metrics(session: Session) -> RunMetrics:
    timestamps = list(
        session.execute(
            select(EvaluationRun.created_at, EvaluationRun.updated_at).where(
                EvaluationRun.state.in_(TERMINAL_RUN_STATES)
            )
        ).tuples()
    )
    return RunMetrics(
        terminal_duration=summarize_terminal_run_durations(timestamps)
    )


def _case_and_target_error_metrics(
    session: Session,
) -> tuple[CaseMetrics, ErrorRatioMetric, list[object]]:
    outcome_counts = {outcome: 0 for outcome in CaseOutcome}
    nonterminal = 0
    for raw_outcome, count in session.execute(
        select(CaseExecution.outcome, func.count(CaseExecution.id)).group_by(
            CaseExecution.outcome
        )
    ):
        if raw_outcome is None:
            nonterminal = int(count)
        else:
            outcome_counts[CaseOutcome(raw_outcome)] = int(count)

    terminal_count = sum(outcome_counts.values())
    target_error_count = sum(outcome_counts[outcome] for outcome in TARGET_ERROR_OUTCOMES)
    usage = list(session.scalars(select(CaseExecution.usage)))
    return (
        CaseMetrics(
            outcome_counts=outcome_counts,
            nonterminal_cases=nonterminal,
        ),
        build_error_ratio(
            numerator=target_error_count,
            denominator=terminal_count,
        ),
        usage,
    )


def _judge_error_and_usage_metrics(
    session: Session,
) -> tuple[ErrorRatioMetric, list[object]]:
    counts: dict[str, int] = {}
    for raw_status, count in session.execute(
        select(JudgeResult.status, func.count(JudgeResult.id)).group_by(
            JudgeResult.status
        )
    ):
        counts[str(raw_status)] = int(count)
    denominator = sum(counts.values())
    numerator = counts.get(JudgeResultStatus.EVALUATOR_ERROR.value, 0)
    return (
        build_error_ratio(numerator=numerator, denominator=denominator),
        list(session.scalars(select(JudgeResult.usage))),
    )


def load_operational_metrics(
    session: Session,
    *,
    observed_at: datetime | None = None,
) -> OpsMetricsResponse:
    """Load one database-wide aggregate snapshot without mutating state."""

    timestamp = observed_at or _utc_now()
    if timestamp.tzinfo is None or timestamp.utcoffset() is None:
        raise ValueError("observed_at must be timezone-aware")

    cases, target_errors, case_usage = _case_and_target_error_metrics(session)
    judge_errors, judge_usage = _judge_error_and_usage_metrics(session)
    return OpsMetricsResponse(
        observed_at=timestamp,
        jobs=_job_metrics(session, observed_at=timestamp),
        runs=_run_metrics(session),
        cases=cases,
        errors=ErrorMetrics(target=target_errors, judge=judge_errors),
        token_cost=TokenCostMetrics(
            case_executions=summarize_token_cost(case_usage),
            judge_results=summarize_token_cost(judge_usage),
            observed_total=summarize_token_cost([*case_usage, *judge_usage]),
        ),
    )


__all__ = [
    "TARGET_ERROR_OUTCOMES",
    "TERMINAL_RUN_STATES",
    "build_error_ratio",
    "load_operational_metrics",
    "summarize_terminal_run_durations",
    "summarize_token_cost",
]
