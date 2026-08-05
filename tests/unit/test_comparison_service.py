from __future__ import annotations

from types import SimpleNamespace

import pytest
from pydantic import ValidationError

from agentproof.domain.checksums import case_contract_checksum
from agentproof.services.comparison import (
    ComparabilityIssueCode,
    ComparisonCase,
    ComparisonSnapshot,
    EvaluationOutcome,
    compare_snapshots,
)


def _case(
    stable_key: str,
    outcome: str,
    severity: str = "HIGH",
    *,
    latency_ms: int | None = None,
    cost_units: float | None = None,
) -> ComparisonCase:
    return ComparisonCase(
        stable_key=stable_key,
        outcome=outcome,
        severity=severity,
        latency_ms=latency_ms,
        cost_units=cost_units,
    )


def _snapshot(
    cases: tuple[ComparisonCase, ...],
    *,
    contract_hash: str = "a" * 64,
    fixture_hash: str = "b" * 64,
    harness_hash: str = "c" * 64,
) -> ComparisonSnapshot:
    return ComparisonSnapshot(
        contract_hash=contract_hash,
        fixture_hash=fixture_hash,
        harness_hash=harness_hash,
        cases=cases,
    )


def test_stable_key_pairing_reports_every_binary_and_non_binary_bucket() -> None:
    baseline = _snapshot(
        (
            _case("case_regressed", "PASS", "CRITICAL", latency_ms=100, cost_units=1),
            _case("case_fixed", "FAIL", latency_ms=200, cost_units=2),
            _case("case_still_pass", "PASS", latency_ms=300, cost_units=3),
            _case("case_still_fail", "FAIL", "CRITICAL", latency_ms=400, cost_units=4),
            _case("case_non_binary", "TARGET_ERROR", latency_ms=500, cost_units=5),
            _case("case_baseline_only", "PASS", latency_ms=600, cost_units=6),
        )
    )
    candidate = _snapshot(
        (
            _case("case_still_fail", "FAIL", "CRITICAL", latency_ms=450, cost_units=4.5),
            _case("case_non_binary", "PASS", latency_ms=550, cost_units=5.5),
            _case("case_fixed", "PASS", latency_ms=250, cost_units=2.5),
            _case("case_regressed", "FAIL", "CRITICAL", latency_ms=150, cost_units=1.5),
            _case("case_candidate_only", "FAIL", latency_ms=650, cost_units=6.5),
            _case("case_still_pass", "PASS", latency_ms=350, cost_units=3.5),
        )
    )

    result = compare_snapshots(baseline, candidate)

    assert result.strictly_comparable is True
    assert result.comparability_issues == ()
    assert result.counts.model_dump() == {
        "baseline_cases": 6,
        "candidate_cases": 6,
        "intersection": 5,
        "binary_pairs": 4,
        "regressed": 1,
        "fixed": 1,
        "pass_to_pass": 1,
        "fail_to_fail": 1,
        "non_binary_pairs": 1,
        "baseline_only": 1,
        "candidate_only": 1,
    }
    assert [pair.stable_key for pair in result.regressed] == ["case_regressed"]
    assert [pair.stable_key for pair in result.fixed] == ["case_fixed"]
    assert [pair.stable_key for pair in result.pass_to_pass] == ["case_still_pass"]
    assert [pair.stable_key for pair in result.fail_to_fail] == ["case_still_fail"]
    assert [pair.stable_key for pair in result.non_binary_pairs] == ["case_non_binary"]
    assert result.non_binary_pairs[0].baseline_outcome is EvaluationOutcome.TARGET_ERROR
    assert [case.stable_key for case in result.baseline_only] == ["case_baseline_only"]
    assert [case.stable_key for case in result.candidate_only] == ["case_candidate_only"]
    assert result.strict_critical_regressions == 1


def test_contract_or_fixture_changes_disable_strict_comparison_without_hiding_counts() -> None:
    baseline = _snapshot((_case("paired_case", "PASS", "CRITICAL"),))
    candidate = _snapshot(
        (_case("paired_case", "FAIL", "CRITICAL"),),
        contract_hash="c" * 64,
        fixture_hash="d" * 64,
    )

    result = compare_snapshots(baseline, candidate)

    assert result.strictly_comparable is False
    assert [issue.code for issue in result.comparability_issues] == [
        ComparabilityIssueCode.CONTRACT_HASH_MISMATCH,
        ComparabilityIssueCode.FIXTURE_HASH_MISMATCH,
    ]
    assert result.counts.regressed == 1
    assert result.strict_critical_regressions is None


def test_harness_changes_disable_strict_comparison_without_hiding_counts() -> None:
    baseline = _snapshot((_case("paired_case", "PASS", "CRITICAL"),))
    candidate = _snapshot(
        (_case("paired_case", "FAIL", "CRITICAL"),),
        harness_hash="d" * 64,
    )

    result = compare_snapshots(baseline, candidate)

    assert result.strictly_comparable is False
    assert [issue.code for issue in result.comparability_issues] == [
        ComparabilityIssueCode.HARNESS_HASH_MISMATCH,
    ]
    assert result.counts.regressed == 1
    assert result.strict_critical_regressions is None


def test_severity_only_case_change_changes_contract_and_disables_strict_comparison() -> None:
    contract_fields = {
        "suite_version": "v1",
        "task": {"prompt": "synthetic task"},
        "fixtures": {},
        "expected": {"contains": "synthetic"},
        "checker_plan": [],
        "rubric": [],
    }
    baseline_hash = case_contract_checksum(
        SimpleNamespace(**contract_fields, severity="HIGH")
    )
    candidate_hash = case_contract_checksum(
        SimpleNamespace(**contract_fields, severity="CRITICAL")
    )

    result = compare_snapshots(
        _snapshot(
            (_case("severity_changed", "PASS", "HIGH"),),
            contract_hash=baseline_hash,
        ),
        _snapshot(
            (_case("severity_changed", "PASS", "CRITICAL"),),
            contract_hash=candidate_hash,
        ),
    )

    assert baseline_hash != candidate_hash
    assert result.strictly_comparable is False
    assert [issue.code for issue in result.comparability_issues] == [
        ComparabilityIssueCode.CONTRACT_HASH_MISMATCH,
    ]
    assert result.strict_critical_regressions is None


def test_latency_and_cost_statistics_retain_raw_samples_and_do_not_invent_missing_data() -> None:
    baseline = _snapshot(
        (
            _case("sample_one", "PASS", latency_ms=10, cost_units=1.5),
            _case("sample_two", "FAIL", latency_ms=None, cost_units=2.5),
            _case("sample_three", "PASS", latency_ms=30, cost_units=None),
        )
    )
    candidate = _snapshot((_case("sample_one", "PASS"),))

    stats = compare_snapshots(baseline, candidate).statistics

    assert stats.baseline.latency_ms_all is not None
    assert stats.baseline.latency_ms_all.values == (10.0, 30.0)
    assert stats.baseline.latency_ms_all.sample_count == 2
    assert stats.baseline.latency_ms_all.p50 == 10.0
    assert stats.baseline.latency_ms_all.p95 == 30.0
    assert stats.baseline.cost_units_all is not None
    assert stats.baseline.cost_units_all.values == (1.5, 2.5)
    assert stats.baseline.cost_units_passed is not None
    assert stats.baseline.cost_units_passed.values == (1.5,)
    assert stats.candidate.latency_ms_all is None
    assert stats.candidate.cost_units_all is None


def test_disjoint_stable_keys_are_descriptive_but_not_strictly_comparable() -> None:
    result = compare_snapshots(
        _snapshot((_case("baseline_only_case", "PASS"),)),
        _snapshot((_case("candidate_only_case", "PASS"),)),
    )

    assert result.strictly_comparable is False
    assert result.comparability_issues[0].code is ComparabilityIssueCode.NO_SHARED_STABLE_KEYS
    assert result.counts.intersection == 0
    assert result.counts.baseline_only == 1
    assert result.counts.candidate_only == 1
    assert result.strict_critical_regressions is None


def test_comparison_contract_rejects_duplicate_keys_bad_hashes_and_extra_fields() -> None:
    duplicate = _case("duplicate_case", "PASS")
    with pytest.raises(ValidationError, match="stable_key values must be unique"):
        _snapshot((duplicate, duplicate))
    with pytest.raises(ValidationError):
        _snapshot((), contract_hash="not-a-hash")
    with pytest.raises(ValidationError):
        ComparisonCase.model_validate(
            {
                "stable_key": "strict_case",
                "outcome": "PASS",
                "severity": "HIGH",
                "unexpected": "forbidden",
            }
        )
