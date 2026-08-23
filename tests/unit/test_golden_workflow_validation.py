from types import SimpleNamespace

import pytest

from agentproof.application.golden_workflow import (
    GoldenWorkflowError,
    compute_capability_coverage,
    validate_suite_for_review,
)


CASE_TYPES = ("rag", "tool", "security", "state", "trace", "budget")


def _checker(*, severity: str = "HIGH", version: str = "builtin-v1") -> dict[str, object]:
    return {
        "checker_key": "required_facts",
        "checker_type": "required_facts",
        "version": version,
        "severity": severity,
        "assertion": {
            "operator": "contains_all",
            "target": "final.answer",
            "expected_values": ["有据事实"],
            "minimum_count": 1,
            "maximum_count": 10,
        },
    }


def _valid_suite() -> tuple[list[SimpleNamespace], list[SimpleNamespace], dict[str, list[str]]]:
    capabilities = [
        SimpleNamespace(stable_id=f"CAP-{index}", priority="HIGH")
        for index in range(6)
    ]
    cases: list[SimpleNamespace] = []
    mappings: dict[str, list[str]] = {}
    for index in range(30):
        stable_key = f"case_{index:02d}"
        capability_id = capabilities[index % len(capabilities)].stable_id
        severity = "CRITICAL" if index == 0 else "HIGH"
        cases.append(
            SimpleNamespace(
                stable_key=stable_key,
                case_type=CASE_TYPES[index % len(CASE_TYPES)],
                severity=severity,
                requirement_ids=[capability_id],
                checker_plan=[_checker(severity=severity)],
            )
        )
        mappings[stable_key] = [capability_id]
    return cases, capabilities, mappings


def test_review_validator_accepts_30_cases_six_categories_and_real_core_mappings() -> None:
    cases, capabilities, mappings = _valid_suite()

    coverage = validate_suite_for_review(cases, capabilities, mappings)

    assert coverage == {f"CAP-{index}": 5 for index in range(6)}


def test_review_validator_rejects_out_of_range_case_count() -> None:
    cases, capabilities, mappings = _valid_suite()

    with pytest.raises(GoldenWorkflowError, match="between 30 and 50"):
        validate_suite_for_review(cases[:-1], capabilities, mappings)


def test_review_validator_rejects_missing_core_capability_coverage() -> None:
    cases, capabilities, mappings = _valid_suite()
    capabilities.append(SimpleNamespace(stable_id="CAP-UNMAPPED", priority="CRITICAL"))

    with pytest.raises(GoldenWorkflowError, match="does not cover core capabilities"):
        validate_suite_for_review(cases, capabilities, mappings)


def test_review_validator_rejects_snapshot_join_table_drift() -> None:
    cases, capabilities, mappings = _valid_suite()
    cases[0].requirement_ids = ["CAP-1"]

    with pytest.raises(GoldenWorkflowError, match="snapshot does not match"):
        validate_suite_for_review(cases, capabilities, mappings)


def test_review_validator_rejects_non_builtin_critical_checker() -> None:
    cases, capabilities, mappings = _valid_suite()
    cases[0].checker_plan = [_checker(severity="CRITICAL", version="provider-v1")]

    with pytest.raises(GoldenWorkflowError, match="legal builtin-v1 checker"):
        validate_suite_for_review(cases, capabilities, mappings)


def test_review_validator_statically_rejects_trace_sequence_count_fields() -> None:
    cases, capabilities, mappings = _valid_suite()
    cases[0].checker_plan = [
        {
            "checker_key": "trace_sequence_contract",
            "checker_type": "trace_sequence",
            "version": "builtin-v1",
            "severity": "CRITICAL",
            "assertion": {
                "operator": "ordered",
                "target": "trace.events",
                "expected_values": ["approval.result", "tool.request"],
                "minimum_count": 1,
                "maximum_count": 1,
            },
        }
    ]

    with pytest.raises(GoldenWorkflowError, match="INVALID_CHECKER_PARAMETERS"):
        validate_suite_for_review(cases, capabilities, mappings)


def test_review_validator_statically_rejects_symbolic_budget_limit() -> None:
    cases, capabilities, mappings = _valid_suite()
    cases[1].checker_plan = [
        {
            "checker_key": "budget_tokens_contract",
            "checker_type": "budget_limit",
            "version": "builtin-v1",
            "severity": "HIGH",
            "assertion": {
                "operator": "less_than_or_equal",
                "target": "usage.total_tokens",
                "expected_values": ["frozen_limit"],
                "minimum_count": 1,
                "maximum_count": 1,
            },
        }
    ]

    with pytest.raises(GoldenWorkflowError, match="INVALID_CHECKER_PARAMETERS"):
        validate_suite_for_review(cases, capabilities, mappings)


def test_review_validator_accepts_existing_parameters_declaration_shape() -> None:
    cases, capabilities, mappings = _valid_suite()
    cases[0].checker_plan = [
        {
            "checker_key": "required_facts_parameters",
            "checker_type": "required_facts",
            "version": "builtin-v1",
            "severity": "CRITICAL",
            "parameters": {
                "target": "final_text",
                "required_values": ["有据事实"],
            },
        }
    ]

    coverage = validate_suite_for_review(cases, capabilities, mappings)

    assert coverage == {f"CAP-{index}": 5 for index in range(6)}


def test_coverage_ignores_unknown_ids_but_keeps_uncovered_capabilities() -> None:
    capabilities = [
        SimpleNamespace(stable_id="CAP-A"),
        SimpleNamespace(stable_id="CAP-B"),
    ]

    assert compute_capability_coverage(
        capabilities,
        {"case-a": ["CAP-A", "CAP-A", "CAP-UNKNOWN"]},
    ) == {"CAP-A": 1, "CAP-B": 0}
