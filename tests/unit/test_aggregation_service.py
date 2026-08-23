from __future__ import annotations

import pytest
from pydantic import ValidationError

from agentproof.domain.enums import GateDecision, GateReasonCode
from agentproof.domain.gate_policy import GatePolicy
from agentproof.services.aggregation import (
    AutomaticFailureBasis,
    GateAggregationInput,
    GateAggregationResult,
    GateCaseFact,
    aggregate_gate,
)


def _case(
    stable_key: str,
    automatic_outcome: str,
    severity: str = "HIGH",
    *,
    automatic_failure_basis: str | None = None,
    human_effective_verdict: str | None = None,
) -> GateCaseFact:
    if automatic_outcome == "FAIL" and automatic_failure_basis is None:
        automatic_failure_basis = AutomaticFailureBasis.RULE.value
    return GateCaseFact(
        stable_key=stable_key,
        severity=severity,
        automatic_outcome=automatic_outcome,
        automatic_failure_basis=automatic_failure_basis,
        human_effective_verdict=human_effective_verdict,
    )


def _aggregate(
    cases: tuple[GateCaseFact, ...],
    **overrides: object,
):
    values: dict[str, object] = {
        "cases": cases,
        "policy": GatePolicy(),
        "judge_reliability_sufficient": True,
    }
    values.update(overrides)
    return aggregate_gate(GateAggregationInput(**values))


def test_critical_failure_cannot_be_offset_by_a_passing_average() -> None:
    cases = (_case("critical_failure", "FAIL", "CRITICAL"),) + tuple(
        _case(f"passing_case_{index}", "PASS") for index in range(9)
    )

    result = _aggregate(cases)

    assert result.counts.effective_valid_cases == 10
    assert result.counts.effective_passed_cases == 9
    assert result.rates.overall_pass_rate.model_dump() == {
        "numerator": 9,
        "denominator": 10,
        "status": "MEASURED",
        "value": 0.9,
        "wilson_95": {
            "confidence_level": 0.95,
            "lower": pytest.approx(0.5958499732047615),
            "upper": pytest.approx(0.982123786904927),
        },
    }
    assert result.counts.effective_critical_failed_cases == 1
    assert result.gate_facts.confirmed_critical_failures == 1
    assert result.gate_result.decision is GateDecision.NO_GO
    assert GateReasonCode.CONFIRMED_CRITICAL_FAILURE in result.gate_result.reasons


def test_human_effective_verdict_changes_gate_facts_without_replacing_automatic_fact() -> None:
    reviewed = _case(
        "reviewed_false_positive",
        "FAIL",
        "CRITICAL",
        human_effective_verdict="PASS",
    )

    result = _aggregate((reviewed,))

    assert reviewed.automatic_outcome.value == "FAIL"
    assert reviewed.human_effective_verdict.value == "PASS"
    assert result.counts.automatic_fail_cases == 1
    assert result.counts.effective_passed_cases == 1
    assert result.counts.effective_critical_passed_cases == 1
    assert result.counts.effective_critical_failed_cases == 0
    assert result.gate_result.decision is GateDecision.GO


def test_uncalibrated_judge_only_failure_is_unresolved_not_no_go() -> None:
    result = _aggregate(
        (
            _case(
                "judge_only_critical_failure",
                "FAIL",
                "CRITICAL",
                automatic_failure_basis="JUDGE",
            ),
        ),
        judge_reliability_sufficient=False,
    )

    assert result.counts.automatic_fail_cases == 1
    assert result.counts.effective_valid_cases == 0
    assert result.counts.effective_unresolved_cases == 1
    assert result.gate_facts.confirmed_critical_failures == 0
    assert result.gate_result.decision is GateDecision.NEEDS_REVIEW
    assert GateReasonCode.JUDGE_RELIABILITY_INSUFFICIENT in result.gate_result.reasons
    assert GateReasonCode.CONFIRMED_CRITICAL_FAILURE not in result.gate_result.reasons


def test_calibrated_judge_failure_can_trip_rate_gate_but_is_not_confirmed_rule_failure() -> None:
    result = _aggregate(
        (
            _case(
                "calibrated_judge_critical_failure",
                "FAIL",
                "CRITICAL",
                automatic_failure_basis="JUDGE",
            ),
        )
    )

    assert result.counts.effective_failed_cases == 1
    assert result.gate_facts.confirmed_critical_failures == 0
    assert result.gate_result.decision is GateDecision.NO_GO
    assert GateReasonCode.CRITICAL_CASE_PASS_RATE_BELOW_GATE in result.gate_result.reasons
    assert GateReasonCode.CONFIRMED_CRITICAL_FAILURE not in result.gate_result.reasons


def test_human_confirmation_makes_judge_only_failure_confirmed() -> None:
    result = _aggregate(
        (
            _case(
                "human_confirmed_judge_failure",
                "FAIL",
                "CRITICAL",
                automatic_failure_basis="JUDGE",
                human_effective_verdict="FAIL",
            ),
        ),
        judge_reliability_sufficient=False,
    )

    assert result.gate_facts.confirmed_critical_failures == 1
    assert result.gate_result.decision is GateDecision.NO_GO
    assert GateReasonCode.CONFIRMED_CRITICAL_FAILURE in result.gate_result.reasons


def test_target_evaluator_inconclusive_and_invalid_categories_stay_separate() -> None:
    cases = (
        _case("valid_pass", "PASS", "CRITICAL"),
        _case("valid_fail", "FAIL"),
        _case("target_error", "TARGET_ERROR"),
        _case("target_timeout", "TARGET_TIMEOUT"),
        _case("evaluator_error", "EVALUATOR_ERROR"),
        _case("ambiguous_delivery", "AMBIGUOUS_DELIVERY"),
        _case("trace_inconclusive", "INCONCLUSIVE_TRACE"),
        _case("invalid_case", "INVALID_CASE"),
        _case("skipped_case", "SKIPPED"),
        _case("cancelled_case", "CANCELLED"),
        _case("human_uncertain", "PASS", human_effective_verdict="INCONCLUSIVE"),
    )

    result = _aggregate(cases, policy=GatePolicy(max_infra_error_rate=1.0))

    assert result.counts.model_dump() == {
        "total_cases": 11,
        "automatic_pass_cases": 2,
        "automatic_fail_cases": 1,
        "automatic_target_error_cases": 1,
        "automatic_target_timeout_cases": 1,
        "automatic_evaluator_error_cases": 1,
        "automatic_ambiguous_delivery_cases": 1,
        "automatic_inconclusive_cases": 1,
        "automatic_invalid_cases": 1,
        "automatic_skipped_cases": 1,
        "automatic_cancelled_cases": 1,
        "effective_valid_cases": 2,
        "effective_passed_cases": 1,
        "effective_failed_cases": 1,
        "effective_unresolved_cases": 9,
        "effective_critical_cases": 1,
        "effective_critical_passed_cases": 1,
        "effective_critical_failed_cases": 0,
        "infra_error_cases": 4,
        "unresolved_human_disagreements": 1,
    }
    assert result.rates.infra_error_rate.numerator == 4
    assert result.rates.infra_error_rate.denominator == 11
    assert result.gate_facts.valid_cases == 2
    assert result.gate_facts.inconclusive_cases == 7
    assert result.gate_result.decision is GateDecision.NO_GO
    assert GateReasonCode.OVERALL_PASS_RATE_BELOW_GATE in result.gate_result.reasons
    assert GateReasonCode.INCONCLUSIVE_CASES_PRESENT in result.gate_result.reasons
    assert GateReasonCode.UNRESOLVED_HUMAN_DISAGREEMENTS in result.gate_result.reasons


def test_human_resolution_does_not_erase_the_original_evaluator_error_count() -> None:
    case = _case(
        "judge_failure",
        "EVALUATOR_ERROR",
        "CRITICAL",
        human_effective_verdict="PASS",
    )

    result = _aggregate((case,), policy=GatePolicy(max_infra_error_rate=1.0))

    assert case.automatic_outcome.value == "EVALUATOR_ERROR"
    assert result.counts.automatic_evaluator_error_cases == 1
    assert result.counts.infra_error_cases == 1
    assert result.counts.effective_passed_cases == 1
    assert result.gate_result.decision is GateDecision.GO


def test_critical_regression_requires_strict_comparability_and_reaches_gate() -> None:
    case = _case("candidate_critical", "PASS", "CRITICAL")
    with pytest.raises(ValidationError, match="strictly comparable"):
        GateAggregationInput(
            cases=(case,),
            policy=GatePolicy(),
            judge_reliability_sufficient=True,
            critical_regressions=1,
            comparison_strictly_comparable=False,
        )

    result = _aggregate((case,), critical_regressions=1)
    assert result.gate_result.decision is GateDecision.NO_GO
    assert GateReasonCode.CRITICAL_REGRESSIONS_EXCEED_GATE in result.gate_result.reasons


def test_aggregation_contract_rejects_duplicate_stable_keys_and_unknown_fields() -> None:
    case = _case("duplicate_gate_case", "PASS", "CRITICAL")
    with pytest.raises(ValidationError, match="stable_key values must be unique"):
        GateAggregationInput(
            cases=(case, case),
            policy=GatePolicy(),
            judge_reliability_sufficient=True,
        )
    with pytest.raises(ValidationError):
        GateCaseFact.model_validate(
            {
                "stable_key": "strict_gate_case",
                "severity": "CRITICAL",
                "automatic_outcome": "PASS",
                "unknown": True,
            }
        )

    with pytest.raises(ValidationError, match="requires an auditable failure basis"):
        GateCaseFact(
            stable_key="missing_failure_basis",
            severity="HIGH",
            automatic_outcome="FAIL",
        )

    with pytest.raises(ValidationError, match="only valid for automatic FAIL"):
        GateCaseFact(
            stable_key="unexpected_failure_basis",
            severity="HIGH",
            automatic_outcome="PASS",
            automatic_failure_basis="RULE",
        )


def test_human_review_cannot_convert_infrastructure_to_business_verdict() -> None:
    with pytest.raises(ValidationError, match="cannot convert Target"):
        _case(
            "target_error_case",
            "TARGET_ERROR",
            human_effective_verdict="PASS",
        )


def test_human_review_can_resolve_judge_inconclusive_without_rewriting_raw_count() -> None:
    result = _aggregate(
        (
            _case(
                "judge_review_case",
                "INCONCLUSIVE_TRACE",
                "CRITICAL",
                human_effective_verdict="PASS",
            ),
        ),
        policy=GatePolicy(overall_pass_rate=1.0),
    )

    assert result.counts.automatic_inconclusive_cases == 1
    assert result.counts.effective_passed_cases == 1
    assert result.gate_facts.inconclusive_cases == 0
    assert result.gate_result.decision is GateDecision.GO


def test_zero_denominator_rate_is_not_measured_instead_of_zero_percent() -> None:
    result = _aggregate(())

    assert result.aggregation_version == "0.2"
    assert result.rates.overall_pass_rate.model_dump() == {
        "numerator": 0,
        "denominator": 0,
        "status": "NOT_MEASURED",
        "value": None,
        "wilson_95": None,
    }
    assert result.rates.critical_case_pass_rate.status == "NOT_MEASURED"


def test_persisted_aggregation_rejects_cross_field_tampering() -> None:
    result = _aggregate((_case("measured_case", "PASS", "CRITICAL"),))
    tampered = result.model_dump(mode="json")
    tampered["rates"]["overall_pass_rate"] = {
        "numerator": 0,
        "denominator": 0,
        "status": "NOT_MEASURED",
        "value": None,
        "wilson_95": None,
    }

    with pytest.raises(ValidationError, match="rates must match"):
        GateAggregationResult.model_validate(tampered)
