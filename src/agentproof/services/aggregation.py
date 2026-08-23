"""Pure aggregation of Case and HumanReview facts into deterministic gates."""

from __future__ import annotations

from enum import StrEnum
from typing import Literal, Self

from pydantic import BaseModel, ConfigDict, Field, model_validator

from agentproof.domain.gate_policy import GateFacts, GatePolicy, GateResult, evaluate_gate
from agentproof.services.comparison import EvaluationOutcome
from agentproof.services.metrics import WilsonInterval, wilson_95_interval
from agentproof.services.spec_normalizer import Severity


class _FrozenModel(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, str_strip_whitespace=True)


class HumanEffectiveVerdict(StrEnum):
    PASS = "PASS"
    FAIL = "FAIL"
    INCONCLUSIVE = "INCONCLUSIVE"


class AutomaticFailureBasis(StrEnum):
    """Auditable origin of an automatic business-level FAIL.

    Infrastructure and inconclusive outcomes deliberately do not use this
    field.  ``MIXED`` means at least one deterministic Rule and one semantic
    Judge both failed; the deterministic Rule remains authoritative.
    """

    RULE = "RULE"
    JUDGE = "JUDGE"
    MIXED = "MIXED"


class GateCaseFact(_FrozenModel):
    stable_key: str = Field(pattern=r"^[a-z0-9][a-z0-9_-]{2,159}$")
    severity: Severity
    automatic_outcome: EvaluationOutcome
    automatic_failure_basis: AutomaticFailureBasis | None = None
    human_effective_verdict: HumanEffectiveVerdict | None = None

    @model_validator(mode="after")
    def human_review_respects_infrastructure_boundaries(self) -> Self:
        if self.automatic_outcome is EvaluationOutcome.FAIL:
            if self.automatic_failure_basis is None:
                raise ValueError("automatic FAIL requires an auditable failure basis")
        elif self.automatic_failure_basis is not None:
            raise ValueError("automatic failure basis is only valid for automatic FAIL")
        if self.human_effective_verdict in {
            HumanEffectiveVerdict.PASS,
            HumanEffectiveVerdict.FAIL,
        } and self.automatic_outcome not in {
            EvaluationOutcome.PASS,
            EvaluationOutcome.FAIL,
            EvaluationOutcome.INCONCLUSIVE_TRACE,
            EvaluationOutcome.EVALUATOR_ERROR,
            EvaluationOutcome.INCONCLUSIVE,
        }:
            raise ValueError(
                "HumanReview cannot convert Target, delivery, invalid-case, skipped, or "
                "cancelled outcomes into a business verdict"
            )
        return self

    def effective_outcome_for_gate(
        self, *, judge_reliability_sufficient: bool
    ) -> EvaluationOutcome:
        if self.human_effective_verdict is None:
            if (
                self.automatic_outcome is EvaluationOutcome.FAIL
                and self.automatic_failure_basis is AutomaticFailureBasis.JUDGE
                and not judge_reliability_sufficient
            ):
                return EvaluationOutcome.INCONCLUSIVE
            return self.automatic_outcome
        return EvaluationOutcome(self.human_effective_verdict.value)

    @property
    def is_confirmed_failure(self) -> bool:
        if self.human_effective_verdict is HumanEffectiveVerdict.FAIL:
            return True
        return (
            self.human_effective_verdict is None
            and self.automatic_outcome is EvaluationOutcome.FAIL
            and self.automatic_failure_basis
            in {AutomaticFailureBasis.RULE, AutomaticFailureBasis.MIXED}
        )


class GateAggregationInput(_FrozenModel):
    cases: tuple[GateCaseFact, ...] = Field(default=(), max_length=50)
    policy: GatePolicy
    judge_reliability_sufficient: bool
    critical_regressions: int = Field(default=0, ge=0)
    comparison_strictly_comparable: bool = True

    @model_validator(mode="after")
    def validate_inputs(self) -> Self:
        stable_keys = [case.stable_key for case in self.cases]
        if len(stable_keys) != len(set(stable_keys)):
            raise ValueError("gate aggregation stable_key values must be unique")
        if not self.comparison_strictly_comparable and self.critical_regressions:
            raise ValueError(
                "critical regressions require a strictly comparable baseline and candidate"
            )
        return self


class RateFact(_FrozenModel):
    numerator: int = Field(ge=0)
    denominator: int = Field(ge=0)
    status: Literal["MEASURED", "NOT_MEASURED"]
    value: float | None = Field(default=None, ge=0.0, le=1.0)
    wilson_95: WilsonInterval | None = None

    @model_validator(mode="after")
    def value_matches_raw_counts(self) -> Self:
        if self.numerator > self.denominator:
            raise ValueError("rate numerator cannot exceed denominator")
        if self.denominator == 0:
            if (
                self.numerator != 0
                or self.status != "NOT_MEASURED"
                or self.value is not None
                or self.wilson_95 is not None
            ):
                raise ValueError("zero-denominator rate must be NOT_MEASURED and null")
            return self
        expected = self.numerator / self.denominator
        expected_interval = wilson_95_interval(self.numerator, self.denominator)
        if (
            self.status != "MEASURED"
            or self.value is None
            or abs(self.value - expected) > 1e-12
            or self.wilson_95 is None
            or expected_interval is None
            or abs(self.wilson_95.lower - expected_interval.lower) > 1e-12
            or abs(self.wilson_95.upper - expected_interval.upper) > 1e-12
        ):
            raise ValueError(
                "measured rate must match raw counts and its Wilson 95% interval"
            )
        return self


class AggregateCounts(_FrozenModel):
    total_cases: int = Field(ge=0)
    automatic_pass_cases: int = Field(ge=0)
    automatic_fail_cases: int = Field(ge=0)
    automatic_target_error_cases: int = Field(ge=0)
    automatic_target_timeout_cases: int = Field(ge=0)
    automatic_evaluator_error_cases: int = Field(ge=0)
    automatic_ambiguous_delivery_cases: int = Field(ge=0)
    automatic_inconclusive_cases: int = Field(ge=0)
    automatic_invalid_cases: int = Field(ge=0)
    automatic_skipped_cases: int = Field(ge=0)
    automatic_cancelled_cases: int = Field(ge=0)
    effective_valid_cases: int = Field(ge=0)
    effective_passed_cases: int = Field(ge=0)
    effective_failed_cases: int = Field(ge=0)
    effective_unresolved_cases: int = Field(ge=0)
    effective_critical_cases: int = Field(ge=0)
    effective_critical_passed_cases: int = Field(ge=0)
    effective_critical_failed_cases: int = Field(ge=0)
    infra_error_cases: int = Field(ge=0)
    unresolved_human_disagreements: int = Field(ge=0)

    @model_validator(mode="after")
    def counts_are_internally_consistent(self) -> Self:
        automatic_total = (
            self.automatic_pass_cases
            + self.automatic_fail_cases
            + self.automatic_target_error_cases
            + self.automatic_target_timeout_cases
            + self.automatic_evaluator_error_cases
            + self.automatic_ambiguous_delivery_cases
            + self.automatic_inconclusive_cases
            + self.automatic_invalid_cases
            + self.automatic_skipped_cases
            + self.automatic_cancelled_cases
        )
        if self.total_cases != automatic_total:
            raise ValueError("automatic outcome counts must equal total_cases")
        if self.effective_valid_cases != (
            self.effective_passed_cases + self.effective_failed_cases
        ):
            raise ValueError("effective valid cases must equal pass and fail counts")
        if self.total_cases != self.effective_valid_cases + self.effective_unresolved_cases:
            raise ValueError("effective valid and unresolved counts must equal total_cases")
        if self.effective_critical_cases != (
            self.effective_critical_passed_cases + self.effective_critical_failed_cases
        ):
            raise ValueError("effective critical cases must equal pass and fail counts")
        expected_infra = (
            self.automatic_target_error_cases
            + self.automatic_target_timeout_cases
            + self.automatic_evaluator_error_cases
            + self.automatic_ambiguous_delivery_cases
        )
        if self.infra_error_cases != expected_infra:
            raise ValueError("infra_error_cases does not match its raw categories")
        return self


class AggregationRates(_FrozenModel):
    overall_pass_rate: RateFact
    critical_case_pass_rate: RateFact
    infra_error_rate: RateFact


class GateAggregationResult(_FrozenModel):
    aggregation_version: Literal["0.2"] = "0.2"
    counts: AggregateCounts
    rates: AggregationRates
    gate_facts: GateFacts
    gate_result: GateResult
    comparison_strictly_comparable: bool

    @model_validator(mode="after")
    def facts_and_rates_match_counts(self) -> Self:
        expected_rates = (
            (
                self.rates.overall_pass_rate,
                self.counts.effective_passed_cases,
                self.counts.effective_valid_cases,
            ),
            (
                self.rates.critical_case_pass_rate,
                self.counts.effective_critical_passed_cases,
                self.counts.effective_critical_cases,
            ),
            (
                self.rates.infra_error_rate,
                self.counts.infra_error_cases,
                self.counts.total_cases,
            ),
        )
        if any(
            rate.numerator != numerator or rate.denominator != denominator
            for rate, numerator, denominator in expected_rates
        ):
            raise ValueError("aggregation rates must match aggregate counts")
        facts = self.gate_facts
        expected_inconclusive = (
            self.counts.effective_unresolved_cases
            - self.counts.automatic_target_error_cases
            - self.counts.automatic_target_timeout_cases
        )
        expected_fact_values = (
            facts.valid_cases == self.counts.effective_valid_cases,
            facts.critical_cases == self.counts.effective_critical_cases,
            facts.confirmed_critical_failures
            <= self.counts.effective_critical_failed_cases,
            facts.inconclusive_cases == expected_inconclusive,
            facts.unresolved_human_disagreements
            == self.counts.unresolved_human_disagreements,
            abs(
                facts.overall_pass_rate
                - (self.rates.overall_pass_rate.value or 0.0)
            )
            <= 1e-12,
            abs(
                facts.critical_case_pass_rate
                - (self.rates.critical_case_pass_rate.value or 0.0)
            )
            <= 1e-12,
            abs(facts.infra_error_rate - (self.rates.infra_error_rate.value or 0.0))
            <= 1e-12,
        )
        if expected_inconclusive < 0 or not all(expected_fact_values):
            raise ValueError("aggregation gate facts must match aggregate counts and rates")
        if not self.comparison_strictly_comparable and facts.critical_regressions:
            raise ValueError(
                "non-comparable aggregation cannot assert critical regressions"
            )
        return self


def _rate(numerator: int, denominator: int) -> RateFact:
    return RateFact(
        numerator=numerator,
        denominator=denominator,
        status="MEASURED" if denominator else "NOT_MEASURED",
        value=numerator / denominator if denominator else None,
        wilson_95=wilson_95_interval(numerator, denominator),
    )


def aggregate_gate(input_data: GateAggregationInput) -> GateAggregationResult:
    """Build raw counts, GateFacts, then invoke the existing code-only gate."""

    effective = [
        (
            case,
            case.effective_outcome_for_gate(
                judge_reliability_sufficient=input_data.judge_reliability_sufficient
            ),
        )
        for case in input_data.cases
    ]
    passed = [item for item in effective if item[1] is EvaluationOutcome.PASS]
    failed = [item for item in effective if item[1] is EvaluationOutcome.FAIL]
    valid = [*passed, *failed]
    critical = [item for item in valid if item[0].severity is Severity.CRITICAL]
    critical_passed = [item for item in critical if item[1] is EvaluationOutcome.PASS]
    critical_failed = [item for item in critical if item[1] is EvaluationOutcome.FAIL]
    confirmed_critical_failed = [
        item for item in critical_failed if item[0].is_confirmed_failure
    ]

    def automatic_count(outcome: EvaluationOutcome) -> int:
        return sum(case.automatic_outcome is outcome for case in input_data.cases)

    target_errors = automatic_count(EvaluationOutcome.TARGET_ERROR)
    target_timeouts = automatic_count(EvaluationOutcome.TARGET_TIMEOUT)
    evaluator_errors = automatic_count(EvaluationOutcome.EVALUATOR_ERROR)
    ambiguous = automatic_count(EvaluationOutcome.AMBIGUOUS_DELIVERY)
    automatic_inconclusive = automatic_count(
        EvaluationOutcome.INCONCLUSIVE_TRACE
    ) + automatic_count(EvaluationOutcome.INCONCLUSIVE)
    invalid = automatic_count(EvaluationOutcome.INVALID_CASE)
    skipped = automatic_count(EvaluationOutcome.SKIPPED)
    cancelled = automatic_count(EvaluationOutcome.CANCELLED)
    effective_unresolved = len(input_data.cases) - len(valid)
    unresolved_for_gate = sum(
        outcome
        not in {
            EvaluationOutcome.PASS,
            EvaluationOutcome.FAIL,
            EvaluationOutcome.TARGET_ERROR,
            EvaluationOutcome.TARGET_TIMEOUT,
        }
        for _, outcome in effective
    )
    infra_errors = target_errors + target_timeouts + evaluator_errors + ambiguous
    unresolved_human = sum(
        case.human_effective_verdict is HumanEffectiveVerdict.INCONCLUSIVE
        for case in input_data.cases
    )
    counts = AggregateCounts(
        total_cases=len(input_data.cases),
        automatic_pass_cases=automatic_count(EvaluationOutcome.PASS),
        automatic_fail_cases=automatic_count(EvaluationOutcome.FAIL),
        automatic_target_error_cases=target_errors,
        automatic_target_timeout_cases=target_timeouts,
        automatic_evaluator_error_cases=evaluator_errors,
        automatic_ambiguous_delivery_cases=ambiguous,
        automatic_inconclusive_cases=automatic_inconclusive,
        automatic_invalid_cases=invalid,
        automatic_skipped_cases=skipped,
        automatic_cancelled_cases=cancelled,
        effective_valid_cases=len(valid),
        effective_passed_cases=len(passed),
        effective_failed_cases=len(failed),
        effective_unresolved_cases=effective_unresolved,
        effective_critical_cases=len(critical),
        effective_critical_passed_cases=len(critical_passed),
        effective_critical_failed_cases=len(critical_failed),
        infra_error_cases=infra_errors,
        unresolved_human_disagreements=unresolved_human,
    )
    rates = AggregationRates(
        overall_pass_rate=_rate(len(passed), len(valid)),
        critical_case_pass_rate=_rate(len(critical_passed), len(critical)),
        infra_error_rate=_rate(infra_errors, len(input_data.cases)),
    )

    # The automatic category counters remain unchanged after HumanReview.
    # Gate validity uses the separate effective verdict. Unresolved effective
    # outcomes (except policy-bounded Target errors/timeouts) cannot disappear
    # from the gate denominator silently.
    facts = GateFacts(
        valid_cases=len(valid),
        critical_cases=len(critical),
        critical_case_pass_rate=rates.critical_case_pass_rate.value or 0.0,
        overall_pass_rate=rates.overall_pass_rate.value or 0.0,
        critical_regressions=input_data.critical_regressions,
        infra_error_rate=rates.infra_error_rate.value or 0.0,
        confirmed_critical_failures=len(confirmed_critical_failed),
        inconclusive_cases=unresolved_for_gate,
        judge_reliability_sufficient=input_data.judge_reliability_sufficient,
        unresolved_human_disagreements=unresolved_human,
    )
    return GateAggregationResult(
        counts=counts,
        rates=rates,
        gate_facts=facts,
        gate_result=evaluate_gate(input_data.policy, facts),
        comparison_strictly_comparable=input_data.comparison_strictly_comparable,
    )


__all__ = [
    "AggregateCounts",
    "AggregationRates",
    "AutomaticFailureBasis",
    "GateAggregationInput",
    "GateAggregationResult",
    "GateCaseFact",
    "HumanEffectiveVerdict",
    "RateFact",
    "aggregate_gate",
]
