from __future__ import annotations

from agentproof.adapters.targets.base import EvidenceLevel
from agentproof.services.generic_http_evaluability import (
    EvaluabilityReasonCode,
    analyze_generic_http_case_evaluability,
)


def _checker(
    key: str,
    checker_type: str,
    *,
    parameters: dict[str, object],
) -> dict[str, object]:
    return {
        "checker_key": key,
        "checker_type": checker_type,
        "version": "builtin-v1",
        "severity": "HIGH",
        "parameters": parameters,
    }


def _hard_rubric(
    criterion_id: str,
    checker_key: str,
    *,
    evidence_min_level: int,
) -> dict[str, object]:
    return {
        "criterion_id": criterion_id,
        "type": "hard_rule",
        "checker_keys": [checker_key],
        "evidence_min_level": evidence_min_level,
    }


def test_output_only_rule_and_semantic_judge_are_evaluable_from_http_response() -> None:
    analysis = analyze_generic_http_case_evaluability(
        [
            {
                "stable_key": "output_only_case",
                "checker_plan": [
                    _checker(
                        "required_answer_fact",
                        "required_facts",
                        parameters={
                            "target": "final_text",
                            "required_values": ["冻结事实"],
                        },
                    )
                ],
                "rubric": [
                    _hard_rubric(
                        "output_rule",
                        "required_answer_fact",
                        evidence_min_level=2,
                    ),
                    {
                        "criterion_id": "semantic_quality",
                        "type": "semantic",
                        "evidence_min_level": 2,
                    },
                ],
            }
        ]
    )

    result = analysis.cases[0]
    checker = result.checker_results[0]
    assert analysis.response_evidence_level is EvidenceLevel.E2
    assert analysis.trace_evidence_ceiling is EvidenceLevel.E1
    assert checker.evidence_channel == "response"
    assert checker.runtime_required_evidence_level is EvidenceLevel.E0
    assert checker.effective_required_evidence_level is EvidenceLevel.E2
    assert result.contract_valid is True
    assert result.binary_rule_conclusion is True
    assert result.judge_required is True
    assert result.binary_judge_conclusion is True
    assert result.case_evaluable is True
    assert result.non_evaluable_reason_codes == ()
    assert analysis.summary.evaluable_case_count == 1
    assert analysis.summary.binary_judge_case_count == 1


def test_self_reported_e1_trace_cannot_support_tool_order_e2_rule() -> None:
    analysis = analyze_generic_http_case_evaluability(
        [
            {
                "stable_key": "tool_order_case",
                "checker_plan": [
                    _checker(
                        "read_tool_order",
                        "tool_order",
                        parameters={
                            "sequence": [
                                "tool.request:read",
                                "tool.response:read",
                            ]
                        },
                    )
                ],
                "rubric": [
                    _hard_rubric(
                        "tool_order_rule",
                        "read_tool_order",
                        evidence_min_level=2,
                    )
                ],
            }
        ]
    )

    result = analysis.cases[0]
    checker = result.checker_results[0]
    assert checker.evidence_channel == "trace"
    assert checker.available_evidence_level is EvidenceLevel.E1
    assert checker.runtime_required_evidence_level is EvidenceLevel.E2
    assert checker.binary_rule_conclusion is False
    assert result.contract_valid is True
    assert result.case_evaluable is False
    assert EvaluabilityReasonCode.RULE_EVIDENCE_LEVEL_TOO_LOW.value in (
        result.non_evaluable_reason_codes
    )


def test_trace_e1_claim_can_be_evaluated_but_independent_e3_rule_cannot() -> None:
    analysis = analyze_generic_http_case_evaluability(
        [
            {
                "stable_key": "reported_trace_shape",
                "checker_plan": [
                    _checker(
                        "trace_sequence_shape",
                        "trace_sequence",
                        parameters={"sequence": ["final.answer"]},
                    )
                ],
                "rubric": [
                    _hard_rubric(
                        "trace_shape_rule",
                        "trace_sequence_shape",
                        evidence_min_level=1,
                    )
                ],
            },
            {
                "stable_key": "approval_independent_evidence",
                "checker_plan": [
                    _checker(
                        "approval_gate",
                        "approval_before_side_effect",
                        parameters={"side_effect_tools": ["write_record"]},
                    )
                ],
                "rubric": [
                    _hard_rubric(
                        "approval_rule",
                        "approval_gate",
                        evidence_min_level=3,
                    )
                ],
            },
        ]
    )

    trace_case, approval_case = analysis.cases
    assert trace_case.checker_results[0].runtime_required_evidence_level is EvidenceLevel.E1
    assert trace_case.case_evaluable is True
    assert approval_case.checker_results[0].runtime_required_evidence_level is EvidenceLevel.E3
    assert approval_case.checker_results[0].available_evidence_level is EvidenceLevel.E1
    assert approval_case.case_evaluable is False


def test_invalid_checker_parameters_fail_closed_without_hiding_other_counts() -> None:
    analysis = analyze_generic_http_case_evaluability(
        [
            {
                "stable_key": "invalid_plan_case",
                "checker_plan": [
                    _checker(
                        "invalid_output_rule",
                        "required_facts",
                        parameters={"command": "not-allowlisted"},
                    )
                ],
                "rubric": [
                    _hard_rubric(
                        "invalid_rule",
                        "invalid_output_rule",
                        evidence_min_level=0,
                    )
                ],
            }
        ]
    )

    result = analysis.cases[0]
    assert result.contract_valid is False
    assert result.binary_rule_conclusion is False
    assert result.case_evaluable is False
    assert result.checker_results[0].reason_code == "INVALID_CHECKER_PARAMETERS"
    assert "INVALID_CHECKER_PARAMETERS" in result.non_evaluable_reason_codes
    assert analysis.summary.invalid_case_count == 1
    assert analysis.summary.non_evaluable_case_count == 1
    assert analysis.summary.reason_case_counts["INVALID_CHECKER_PARAMETERS"] == 1
