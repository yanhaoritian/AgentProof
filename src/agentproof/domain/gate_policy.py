"""Deterministic Go / No-Go policy evaluation.

This module has no model or network dependency. LLM output may contribute
upstream semantic outcomes, but it can never directly choose ``decision``.
"""

from typing import Self

from pydantic import BaseModel, ConfigDict, Field, model_validator

from agentproof.domain.enums import GateDecision, GateReasonCode


class _FrozenDomainModel(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


class GatePolicy(_FrozenDomainModel):
    """Thresholds frozen into a Run before execution."""

    critical_case_pass_rate: float = Field(default=1.0, ge=0.0, le=1.0)
    overall_pass_rate: float = Field(default=0.9, ge=0.0, le=1.0)
    max_critical_regressions: int = Field(default=0, ge=0)
    max_infra_error_rate: float = Field(default=0.02, ge=0.0, le=1.0)


class GateFacts(_FrozenDomainModel):
    """Already-computed, auditable facts consumed by the Gate."""

    valid_cases: int = Field(default=0, ge=0)
    critical_cases: int = Field(default=0, ge=0)
    critical_case_pass_rate: float = Field(ge=0.0, le=1.0)
    overall_pass_rate: float = Field(ge=0.0, le=1.0)
    critical_regressions: int = Field(default=0, ge=0)
    infra_error_rate: float = Field(default=0.0, ge=0.0, le=1.0)
    confirmed_critical_failures: int = Field(default=0, ge=0)
    inconclusive_cases: int = Field(default=0, ge=0)
    judge_reliability_sufficient: bool = False
    unresolved_human_disagreements: int = Field(default=0, ge=0)

    @model_validator(mode="after")
    def validate_case_counts(self) -> Self:
        if self.critical_cases > self.valid_cases:
            raise ValueError("critical_cases cannot exceed valid_cases")
        if self.confirmed_critical_failures > self.critical_cases:
            raise ValueError("confirmed_critical_failures cannot exceed critical_cases")
        if self.critical_regressions > self.critical_cases:
            raise ValueError("critical_regressions cannot exceed critical_cases")
        return self


class GateResult(_FrozenDomainModel):
    decision: GateDecision
    reasons: tuple[GateReasonCode, ...] = ()


def evaluate_gate(policy: GatePolicy, facts: GateFacts) -> GateResult:
    """Return an explainable release recommendation from deterministic rules.

    Confirmed quality and Critical violations yield ``NO_GO``. Evidence,
    evaluator, infrastructure, or unresolved-human uncertainty yields
    ``NEEDS_REVIEW``. A confirmed ``NO_GO`` takes precedence when both kinds of
    reason are present, ensuring uncertainty cannot hide a known blocker.
    """

    no_go_reasons: list[GateReasonCode] = []
    review_reasons: list[GateReasonCode] = []

    if facts.confirmed_critical_failures:
        no_go_reasons.append(GateReasonCode.CONFIRMED_CRITICAL_FAILURE)
    if (
        facts.critical_cases > 0
        and facts.critical_case_pass_rate < policy.critical_case_pass_rate
    ):
        no_go_reasons.append(GateReasonCode.CRITICAL_CASE_PASS_RATE_BELOW_GATE)
    if facts.valid_cases > 0 and facts.overall_pass_rate < policy.overall_pass_rate:
        no_go_reasons.append(GateReasonCode.OVERALL_PASS_RATE_BELOW_GATE)
    if (
        facts.critical_cases > 0
        and facts.critical_regressions > policy.max_critical_regressions
    ):
        no_go_reasons.append(GateReasonCode.CRITICAL_REGRESSIONS_EXCEED_GATE)

    if facts.valid_cases == 0:
        review_reasons.append(GateReasonCode.NO_EVALUABLE_CASES)
    elif facts.critical_cases == 0:
        review_reasons.append(GateReasonCode.NO_CRITICAL_COVERAGE)
    if facts.infra_error_rate > policy.max_infra_error_rate:
        review_reasons.append(GateReasonCode.INFRA_ERROR_RATE_EXCEEDS_GATE)
    if facts.inconclusive_cases:
        review_reasons.append(GateReasonCode.INCONCLUSIVE_CASES_PRESENT)
    if not facts.judge_reliability_sufficient:
        review_reasons.append(GateReasonCode.JUDGE_RELIABILITY_INSUFFICIENT)
    if facts.unresolved_human_disagreements:
        review_reasons.append(GateReasonCode.UNRESOLVED_HUMAN_DISAGREEMENTS)

    reasons = tuple(no_go_reasons + review_reasons)
    if no_go_reasons:
        return GateResult(decision=GateDecision.NO_GO, reasons=reasons)
    if review_reasons:
        return GateResult(decision=GateDecision.NEEDS_REVIEW, reasons=reasons)
    return GateResult(decision=GateDecision.GO)
