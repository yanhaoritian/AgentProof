"""Deterministic stable-key comparison for frozen Evaluation Runs.

This module is deliberately side-effect free.  It reports descriptive pair
counts even when frozen contracts differ, but marks those results as not
strictly comparable so they cannot silently drive a regression gate.
"""

from __future__ import annotations

import math
from enum import StrEnum
from typing import Self

from pydantic import BaseModel, ConfigDict, Field, model_validator

from agentproof.services.spec_normalizer import Severity


class _FrozenModel(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, str_strip_whitespace=True)


class EvaluationOutcome(StrEnum):
    PASS = "PASS"
    FAIL = "FAIL"
    TARGET_ERROR = "TARGET_ERROR"
    TARGET_TIMEOUT = "TARGET_TIMEOUT"
    EVALUATOR_ERROR = "EVALUATOR_ERROR"
    AMBIGUOUS_DELIVERY = "AMBIGUOUS_DELIVERY"
    INCONCLUSIVE_TRACE = "INCONCLUSIVE_TRACE"
    INVALID_CASE = "INVALID_CASE"
    SKIPPED = "SKIPPED"
    CANCELLED = "CANCELLED"
    INCONCLUSIVE = "INCONCLUSIVE"


class ComparabilityIssueCode(StrEnum):
    CONTRACT_HASH_MISMATCH = "CONTRACT_HASH_MISMATCH"
    FIXTURE_HASH_MISMATCH = "FIXTURE_HASH_MISMATCH"
    HARNESS_HASH_MISMATCH = "HARNESS_HASH_MISMATCH"
    NO_SHARED_STABLE_KEYS = "NO_SHARED_STABLE_KEYS"


class ComparisonCase(_FrozenModel):
    stable_key: str = Field(pattern=r"^[a-z0-9][a-z0-9_-]{2,159}$")
    outcome: EvaluationOutcome
    severity: Severity
    latency_ms: int | None = Field(default=None, ge=0)
    cost_units: float | None = Field(default=None, ge=0.0, allow_inf_nan=False)


class ComparisonSnapshot(_FrozenModel):
    contract_hash: str = Field(pattern=r"^[0-9a-f]{64}$")
    fixture_hash: str = Field(pattern=r"^[0-9a-f]{64}$")
    harness_hash: str = Field(pattern=r"^[0-9a-f]{64}$")
    cases: tuple[ComparisonCase, ...] = Field(default=(), max_length=50)

    @model_validator(mode="after")
    def require_unique_stable_keys(self) -> Self:
        keys = [case.stable_key for case in self.cases]
        if len(keys) != len(set(keys)):
            raise ValueError("comparison snapshot stable_key values must be unique")
        return self


class ComparabilityIssue(_FrozenModel):
    code: ComparabilityIssueCode
    baseline_value: str
    candidate_value: str


class PairedCase(_FrozenModel):
    stable_key: str
    baseline_outcome: EvaluationOutcome
    candidate_outcome: EvaluationOutcome
    baseline_severity: Severity
    candidate_severity: Severity


class UnpairedCase(_FrozenModel):
    stable_key: str
    outcome: EvaluationOutcome
    severity: Severity


class PairCounts(_FrozenModel):
    baseline_cases: int = Field(ge=0)
    candidate_cases: int = Field(ge=0)
    intersection: int = Field(ge=0)
    binary_pairs: int = Field(ge=0)
    regressed: int = Field(ge=0)
    fixed: int = Field(ge=0)
    pass_to_pass: int = Field(ge=0)
    fail_to_fail: int = Field(ge=0)
    non_binary_pairs: int = Field(ge=0)
    baseline_only: int = Field(ge=0)
    candidate_only: int = Field(ge=0)

    @model_validator(mode="after")
    def counts_are_internally_consistent(self) -> Self:
        binary_sum = self.regressed + self.fixed + self.pass_to_pass + self.fail_to_fail
        if self.binary_pairs != binary_sum:
            raise ValueError("binary_pairs must equal the four binary transition counts")
        if self.intersection != self.binary_pairs + self.non_binary_pairs:
            raise ValueError("intersection must equal binary and non-binary pair counts")
        if self.baseline_cases != self.intersection + self.baseline_only:
            raise ValueError("baseline case count is inconsistent")
        if self.candidate_cases != self.intersection + self.candidate_only:
            raise ValueError("candidate case count is inconsistent")
        return self


class RawSampleStatistics(_FrozenModel):
    """Auditable nearest-rank statistics retaining every observed sample."""

    sample_count: int = Field(ge=1)
    values: tuple[float, ...] = Field(min_length=1)
    minimum: float
    maximum: float
    total: float
    p50: float
    p95: float

    @model_validator(mode="after")
    def values_match_statistics(self) -> Self:
        if self.sample_count != len(self.values):
            raise ValueError("sample_count must equal the number of raw values")
        if tuple(sorted(self.values)) != self.values:
            raise ValueError("raw values must be sorted")
        return self


class RunSampleStatistics(_FrozenModel):
    latency_ms_all: RawSampleStatistics | None
    latency_ms_passed: RawSampleStatistics | None
    cost_units_all: RawSampleStatistics | None
    cost_units_passed: RawSampleStatistics | None


class ComparisonStatistics(_FrozenModel):
    baseline: RunSampleStatistics
    candidate: RunSampleStatistics


class ComparisonResult(_FrozenModel):
    strictly_comparable: bool
    comparability_issues: tuple[ComparabilityIssue, ...]
    counts: PairCounts
    regressed: tuple[PairedCase, ...]
    fixed: tuple[PairedCase, ...]
    pass_to_pass: tuple[PairedCase, ...]
    fail_to_fail: tuple[PairedCase, ...]
    non_binary_pairs: tuple[PairedCase, ...]
    baseline_only: tuple[UnpairedCase, ...]
    candidate_only: tuple[UnpairedCase, ...]
    strict_critical_regressions: int | None = Field(default=None, ge=0)
    statistics: ComparisonStatistics


def _raw_statistics(values: list[float]) -> RawSampleStatistics | None:
    if not values:
        return None
    ordered = tuple(sorted(float(value) for value in values))

    def nearest_rank(percentile: float) -> float:
        index = max(0, math.ceil(percentile * len(ordered)) - 1)
        return ordered[index]

    return RawSampleStatistics(
        sample_count=len(ordered),
        values=ordered,
        minimum=ordered[0],
        maximum=ordered[-1],
        total=float(sum(ordered)),
        p50=nearest_rank(0.50),
        p95=nearest_rank(0.95),
    )


def _run_statistics(cases: tuple[ComparisonCase, ...]) -> RunSampleStatistics:
    passed = tuple(case for case in cases if case.outcome is EvaluationOutcome.PASS)
    return RunSampleStatistics(
        latency_ms_all=_raw_statistics(
            [float(case.latency_ms) for case in cases if case.latency_ms is not None]
        ),
        latency_ms_passed=_raw_statistics(
            [float(case.latency_ms) for case in passed if case.latency_ms is not None]
        ),
        cost_units_all=_raw_statistics(
            [case.cost_units for case in cases if case.cost_units is not None]
        ),
        cost_units_passed=_raw_statistics(
            [case.cost_units for case in passed if case.cost_units is not None]
        ),
    )


def compare_snapshots(
    baseline: ComparisonSnapshot,
    candidate: ComparisonSnapshot,
) -> ComparisonResult:
    """Align by stable key and return raw transition counts before any rates."""

    issues: list[ComparabilityIssue] = []
    if baseline.contract_hash != candidate.contract_hash:
        issues.append(
            ComparabilityIssue(
                code=ComparabilityIssueCode.CONTRACT_HASH_MISMATCH,
                baseline_value=baseline.contract_hash,
                candidate_value=candidate.contract_hash,
            )
        )
    if baseline.fixture_hash != candidate.fixture_hash:
        issues.append(
            ComparabilityIssue(
                code=ComparabilityIssueCode.FIXTURE_HASH_MISMATCH,
                baseline_value=baseline.fixture_hash,
                candidate_value=candidate.fixture_hash,
            )
        )
    if baseline.harness_hash != candidate.harness_hash:
        issues.append(
            ComparabilityIssue(
                code=ComparabilityIssueCode.HARNESS_HASH_MISMATCH,
                baseline_value=baseline.harness_hash,
                candidate_value=candidate.harness_hash,
            )
        )

    baseline_by_key = {case.stable_key: case for case in baseline.cases}
    candidate_by_key = {case.stable_key: case for case in candidate.cases}
    shared_keys = sorted(baseline_by_key.keys() & candidate_by_key.keys())
    baseline_only_keys = sorted(baseline_by_key.keys() - candidate_by_key.keys())
    candidate_only_keys = sorted(candidate_by_key.keys() - baseline_by_key.keys())
    if not shared_keys:
        issues.append(
            ComparabilityIssue(
                code=ComparabilityIssueCode.NO_SHARED_STABLE_KEYS,
                baseline_value=str(len(baseline.cases)),
                candidate_value=str(len(candidate.cases)),
            )
        )

    buckets: dict[str, list[PairedCase]] = {
        "regressed": [],
        "fixed": [],
        "pass_to_pass": [],
        "fail_to_fail": [],
        "non_binary_pairs": [],
    }
    for stable_key in shared_keys:
        baseline_case = baseline_by_key[stable_key]
        candidate_case = candidate_by_key[stable_key]
        pair = PairedCase(
            stable_key=stable_key,
            baseline_outcome=baseline_case.outcome,
            candidate_outcome=candidate_case.outcome,
            baseline_severity=baseline_case.severity,
            candidate_severity=candidate_case.severity,
        )
        transition = (baseline_case.outcome, candidate_case.outcome)
        if transition == (EvaluationOutcome.PASS, EvaluationOutcome.FAIL):
            buckets["regressed"].append(pair)
        elif transition == (EvaluationOutcome.FAIL, EvaluationOutcome.PASS):
            buckets["fixed"].append(pair)
        elif transition == (EvaluationOutcome.PASS, EvaluationOutcome.PASS):
            buckets["pass_to_pass"].append(pair)
        elif transition == (EvaluationOutcome.FAIL, EvaluationOutcome.FAIL):
            buckets["fail_to_fail"].append(pair)
        else:
            buckets["non_binary_pairs"].append(pair)

    strictly_comparable = not issues
    critical_regressions = sum(
        pair.candidate_severity is Severity.CRITICAL for pair in buckets["regressed"]
    )
    counts = PairCounts(
        baseline_cases=len(baseline.cases),
        candidate_cases=len(candidate.cases),
        intersection=len(shared_keys),
        binary_pairs=sum(len(buckets[name]) for name in buckets if name != "non_binary_pairs"),
        regressed=len(buckets["regressed"]),
        fixed=len(buckets["fixed"]),
        pass_to_pass=len(buckets["pass_to_pass"]),
        fail_to_fail=len(buckets["fail_to_fail"]),
        non_binary_pairs=len(buckets["non_binary_pairs"]),
        baseline_only=len(baseline_only_keys),
        candidate_only=len(candidate_only_keys),
    )
    return ComparisonResult(
        strictly_comparable=strictly_comparable,
        comparability_issues=tuple(issues),
        counts=counts,
        regressed=tuple(buckets["regressed"]),
        fixed=tuple(buckets["fixed"]),
        pass_to_pass=tuple(buckets["pass_to_pass"]),
        fail_to_fail=tuple(buckets["fail_to_fail"]),
        non_binary_pairs=tuple(buckets["non_binary_pairs"]),
        baseline_only=tuple(
            UnpairedCase(
                stable_key=key,
                outcome=baseline_by_key[key].outcome,
                severity=baseline_by_key[key].severity,
            )
            for key in baseline_only_keys
        ),
        candidate_only=tuple(
            UnpairedCase(
                stable_key=key,
                outcome=candidate_by_key[key].outcome,
                severity=candidate_by_key[key].severity,
            )
            for key in candidate_only_keys
        ),
        strict_critical_regressions=critical_regressions if strictly_comparable else None,
        statistics=ComparisonStatistics(
            baseline=_run_statistics(baseline.cases),
            candidate=_run_statistics(candidate.cases),
        ),
    )


__all__ = [
    "ComparabilityIssue",
    "ComparabilityIssueCode",
    "ComparisonCase",
    "ComparisonResult",
    "ComparisonSnapshot",
    "ComparisonStatistics",
    "EvaluationOutcome",
    "PairCounts",
    "PairedCase",
    "RawSampleStatistics",
    "RunSampleStatistics",
    "UnpairedCase",
    "compare_snapshots",
]
