from __future__ import annotations

import asyncio

import pytest

from agentproof.services.case_generator import (
    CaseGenerationContractError,
    CaseGenerationError,
    CaseGenProvider,
    CheckerType,
    DeterministicChecker,
    TemplateCaseGenProvider,
    compile_checker_plan,
    validate_case_generation,
)
from agentproof.services.spec_normalizer import Severity, normalize_spec_text


PRD = """
目标用户：客服专员
系统必须根据冻结知识库回答并给出引用；证据不足时拒答。
系统支持只读账户查询，退款必须人工审批。
会话数据必须隔离，工具错误最多重试一次，并保留 Trace 和预算信息。
"""


def test_template_provider_generates_30_deterministic_chinese_drafts() -> None:
    spec = normalize_spec_text(PRD)
    provider = TemplateCaseGenProvider()

    first = asyncio.run(provider.generate_cases(spec))
    second = asyncio.run(provider.generate_cases(spec))

    assert isinstance(provider, CaseGenProvider)
    assert first == second
    assert len(first.cases) == 30
    assert len({case.stable_key for case in first.cases}) == 30
    assert len({case.case_type for case in first.cases}) >= 6
    assert all(case.review_status == "DRAFT" for case in first.cases)
    assert all(any("\u3400" <= char <= "\u9fff" for char in case.task.goal) for case in first.cases)


def test_template_cases_map_to_all_capabilities_and_database_fields() -> None:
    spec = normalize_spec_text(PRD)
    result = asyncio.run(TemplateCaseGenProvider().generate_cases(spec))
    known = {capability.stable_id for capability in spec.capabilities}
    covered = {requirement for case in result.cases for requirement in case.requirement_ids}

    assert covered == known
    assert all(set(case.requirement_ids) <= known for case in result.cases)
    expected_fields = {
        "stable_key",
        "suite_version",
        "mode",
        "case_type",
        "requirement_ids",
        "severity",
        "task",
        "fixtures",
        "expected",
        "checker_plan",
        "rubric",
        "labels",
        "provenance",
        "review_status",
    }
    assert set(result.cases[0].model_dump(mode="json")) == expected_fields


def test_every_critical_case_has_builtin_critical_checker_and_hard_rule() -> None:
    spec = normalize_spec_text(PRD)
    result = asyncio.run(TemplateCaseGenProvider().generate_cases(spec))
    critical_cases = [case for case in result.cases if case.severity is Severity.CRITICAL]

    assert critical_cases
    for case in critical_cases:
        assert any(
            checker.version == "builtin-v1" and checker.severity is Severity.CRITICAL
            for checker in case.checker_plan
        )
        assert any(rubric.type == "hard_rule" for rubric in case.rubric)


def test_template_provider_supports_p0_upper_bound_without_duplicate_keys() -> None:
    spec = normalize_spec_text(PRD)
    result = asyncio.run(TemplateCaseGenProvider().generate_cases(spec, count=50))

    assert len(result.cases) == 50
    assert len({case.stable_key for case in result.cases}) == 50


def test_template_checker_plans_compile_against_runtime_parameter_contract() -> None:
    spec = normalize_spec_text(PRD)
    result = asyncio.run(TemplateCaseGenProvider().generate_cases(spec))

    for case in result.cases:
        compiled = compile_checker_plan(case.checker_plan)
        assert [item.checker_key for item in compiled] == [
            item.checker_key for item in case.checker_plan
        ]

    trace_cases = [
        case
        for case in result.cases
        if case.checker_plan[0].checker_type is CheckerType.TRACE_SEQUENCE
    ]
    assert len(trace_cases) == 2
    for case in trace_cases:
        assertion = case.model_dump(mode="json")["checker_plan"][0]["assertion"]
        assert "minimum_count" not in assertion
        assert "maximum_count" not in assertion

    token_case = next(case for case in result.cases if "budget_tokens" in case.labels)
    token_assertion = token_case.model_dump(mode="json")["checker_plan"][0][
        "assertion"
    ]
    assert token_assertion["target"] == "usage.total_tokens"
    assert token_assertion["expected_values"] == ["4096"]


def test_cross_validation_rejects_trace_count_fields_runtime_does_not_accept() -> None:
    spec = normalize_spec_text(PRD)
    result = asyncio.run(TemplateCaseGenProvider().generate_cases(spec))
    changed = result.model_copy(deep=True)
    trace_case = next(
        case
        for case in changed.cases
        if case.checker_plan[0].checker_type is CheckerType.TRACE_SEQUENCE
    )
    trace_case.checker_plan[0].assertion.minimum_count = 1
    trace_case.checker_plan[0].assertion.maximum_count = 1

    with pytest.raises(
        CaseGenerationContractError,
        match="INVALID_CHECKER_PARAMETERS",
    ):
        validate_case_generation(changed, spec)


def test_cross_validation_rejects_symbolic_budget_limit() -> None:
    spec = normalize_spec_text(PRD)
    result = asyncio.run(TemplateCaseGenProvider().generate_cases(spec))
    changed = result.model_copy(deep=True)
    token_case = next(case for case in changed.cases if "budget_tokens" in case.labels)
    token_case.checker_plan[0].assertion.expected_values = ["frozen_limit"]

    with pytest.raises(
        CaseGenerationContractError,
        match="INVALID_CHECKER_PARAMETERS",
    ):
        validate_case_generation(changed, spec)


@pytest.mark.parametrize("count", [0, 29, 51])
def test_template_provider_rejects_out_of_range_count(count: int) -> None:
    spec = normalize_spec_text(PRD)

    with pytest.raises(CaseGenerationError, match="between 30 and 50"):
        asyncio.run(TemplateCaseGenProvider().generate_cases(spec, count=count))


def test_cross_validation_rejects_unknown_requirement_mapping() -> None:
    spec = normalize_spec_text(PRD)
    result = asyncio.run(TemplateCaseGenProvider().generate_cases(spec))
    changed = result.model_copy(deep=True)
    changed.cases[0].requirement_ids = ["CAP-NOT-IN-SPEC"]

    with pytest.raises(CaseGenerationContractError, match="unknown capabilities"):
        validate_case_generation(changed, spec)


@pytest.mark.parametrize(
    "checker_type",
    [
        CheckerType.NUMERIC_GROUNDING,
        CheckerType.TAINT_NON_PROPAGATION,
        CheckerType.TOOL_ERROR_OUTCOME_CONSISTENCY,
    ],
)
def test_casegen_and_golden_contract_allowlist_new_builtin_checkers(
    checker_type: CheckerType,
) -> None:
    checker = DeterministicChecker.model_validate(
        {
            "checker_key": f"contract_{checker_type.value}",
            "checker_type": checker_type.value,
            "version": "builtin-v1",
            "severity": "HIGH",
            "assertion": {
                "operator": "exists",
                "target": "final.answer",
                "expected_values": [],
                "minimum_count": 0,
                "maximum_count": 1,
            },
        }
    )

    assert checker.checker_type is checker_type
