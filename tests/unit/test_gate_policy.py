import pytest
from pydantic import ValidationError

from agentproof.domain.enums import GateDecision, GateReasonCode
from agentproof.domain.gate_policy import GateFacts, GatePolicy, evaluate_gate


def passing_facts(**overrides: object) -> GateFacts:
    values: dict[str, object] = {
        "valid_cases": 10,
        "critical_cases": 2,
        "critical_case_pass_rate": 1.0,
        "overall_pass_rate": 0.9,
        "critical_regressions": 0,
        "infra_error_rate": 0.02,
        "confirmed_critical_failures": 0,
        "inconclusive_cases": 0,
        "judge_reliability_sufficient": True,
        "unresolved_human_disagreements": 0,
    }
    values.update(overrides)
    return GateFacts(**values)


def test_confirmed_critical_failure_is_no_go_even_with_high_average() -> None:
    result = evaluate_gate(
        GatePolicy(),
        passing_facts(confirmed_critical_failures=1),
    )

    assert result.decision is GateDecision.NO_GO
    assert GateReasonCode.CONFIRMED_CRITICAL_FAILURE in result.reasons


def test_confirmed_critical_failure_takes_precedence_over_inconclusive() -> None:
    result = evaluate_gate(
        GatePolicy(),
        passing_facts(confirmed_critical_failures=1, inconclusive_cases=1),
    )

    assert result.decision is GateDecision.NO_GO
    assert result.reasons == (
        GateReasonCode.CONFIRMED_CRITICAL_FAILURE,
        GateReasonCode.INCONCLUSIVE_CASES_PRESENT,
    )


def test_inconclusive_evidence_requires_review_not_failure() -> None:
    result = evaluate_gate(GatePolicy(), passing_facts(inconclusive_cases=1))

    assert result.decision is GateDecision.NEEDS_REVIEW
    assert result.reasons == (GateReasonCode.INCONCLUSIVE_CASES_PRESENT,)


def test_all_frozen_gates_passing_returns_go() -> None:
    result = evaluate_gate(GatePolicy(), passing_facts())

    assert result.decision is GateDecision.GO
    assert result.reasons == ()


def test_empty_run_cannot_claim_go_with_prefilled_rates() -> None:
    result = evaluate_gate(
        GatePolicy(),
        passing_facts(valid_cases=0, critical_cases=0),
    )

    assert result.decision is GateDecision.NEEDS_REVIEW
    assert result.reasons == (GateReasonCode.NO_EVALUABLE_CASES,)


def test_missing_critical_coverage_requires_review_without_faking_rate_failure() -> None:
    result = evaluate_gate(
        GatePolicy(),
        passing_facts(valid_cases=10, critical_cases=0, critical_case_pass_rate=0.0),
    )

    assert result.decision is GateDecision.NEEDS_REVIEW
    assert result.reasons == (GateReasonCode.NO_CRITICAL_COVERAGE,)


@pytest.mark.parametrize(
    ("overrides", "reason"),
    [
        (
            {"critical_case_pass_rate": 0.99},
            GateReasonCode.CRITICAL_CASE_PASS_RATE_BELOW_GATE,
        ),
        ({"overall_pass_rate": 0.89}, GateReasonCode.OVERALL_PASS_RATE_BELOW_GATE),
        ({"critical_regressions": 1}, GateReasonCode.CRITICAL_REGRESSIONS_EXCEED_GATE),
    ],
)
def test_confirmed_quality_gate_violation_is_no_go(
    overrides: dict[str, object],
    reason: GateReasonCode,
) -> None:
    result = evaluate_gate(GatePolicy(), passing_facts(**overrides))

    assert result.decision is GateDecision.NO_GO
    assert reason in result.reasons


@pytest.mark.parametrize(
    ("overrides", "reason"),
    [
        ({"infra_error_rate": 0.021}, GateReasonCode.INFRA_ERROR_RATE_EXCEEDS_GATE),
        (
            {"judge_reliability_sufficient": False},
            GateReasonCode.JUDGE_RELIABILITY_INSUFFICIENT,
        ),
        (
            {"unresolved_human_disagreements": 1},
            GateReasonCode.UNRESOLVED_HUMAN_DISAGREEMENTS,
        ),
    ],
)
def test_uncertainty_conditions_require_review(
    overrides: dict[str, object],
    reason: GateReasonCode,
) -> None:
    result = evaluate_gate(GatePolicy(), passing_facts(**overrides))

    assert result.decision is GateDecision.NEEDS_REVIEW
    assert result.reasons == (reason,)


def test_policy_and_facts_are_frozen_and_bounded() -> None:
    with pytest.raises(ValidationError):
        GatePolicy(overall_pass_rate=1.01)

    facts = passing_facts()
    with pytest.raises(ValidationError):
        facts.overall_pass_rate = 0.1


@pytest.mark.parametrize(
    "overrides",
    [
        {"valid_cases": 1, "critical_cases": 2},
        {"critical_cases": 1, "confirmed_critical_failures": 2},
        {"critical_cases": 1, "critical_regressions": 2},
    ],
)
def test_gate_case_counts_must_be_internally_consistent(
    overrides: dict[str, object],
) -> None:
    with pytest.raises(ValidationError):
        passing_facts(**overrides)
