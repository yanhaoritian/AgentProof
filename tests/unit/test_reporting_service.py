import json

import pytest
from pydantic import ValidationError

from agentproof.domain.enums import GateDecision, GateReasonCode
from agentproof.services.reporting import (
    JudgeCalibration,
    ReportDocument,
    ReportMetrics,
    ReportPair,
    ReportPairedChanges,
    ReportRate,
    ReportRiskSummary,
    ReportScope,
    report_checksum,
    report_csv_bytes,
    report_html_bytes,
    report_json_bytes,
)


def _rate(numerator: int, denominator: int) -> ReportRate:
    return ReportRate(
        numerator=numerator,
        denominator=denominator,
        value=numerator / denominator if denominator else 0.0,
    )


def _report(**overrides: object) -> ReportDocument:
    values: dict[str, object] = {
        "decision": GateDecision.NEEDS_REVIEW,
        "confidence": "LOW",
        "gate_reasons": (GateReasonCode.JUDGE_RELIABILITY_INSUFFICIENT,),
        "scope": ReportScope(
            project_id="project-1",
            run_id="run-1",
            target_version="candidate-v2",
            baseline_version="baseline-v1",
            golden_set_version="golden-v1",
            valid_cases=2,
            invalid_cases=0,
            inconclusive_cases=0,
        ),
        "metrics": ReportMetrics(
            total_cases=2,
            passed_cases=1,
            failed_cases=1,
            target_error_cases=0,
            target_timeout_cases=0,
            evaluator_error_cases=0,
            ambiguous_delivery_cases=0,
            skipped_cases=0,
            cancelled_cases=0,
            overall_pass_rate=_rate(1, 2),
            critical_case_pass_rate=_rate(1, 1),
            infra_error_rate=_rate(0, 2),
        ),
        "risk_summary": ReportRiskSummary(
            confirmed_critical_failures=0,
            critical_regressions=0,
            unresolved_human_disagreements=0,
            diagnosis_reason_counts={"WRONG_TOOL": 1},
        ),
        "paired_changes": ReportPairedChanges(
            fixed=(
                ReportPair(
                    stable_key="tool_case_001",
                    baseline_outcome="FAIL",
                    candidate_outcome="PASS",
                    severity="HIGH",
                ),
            ),
            raw_pair_counts={"fixed": 1, "intersection": 2},
        ),
        "judge_calibration": JudgeCalibration(
            status="NOT_MEASURED",
            labelled_cases=0,
            reliability_sufficient=False,
            methodology_note="No independent human-labelled calibration set has been measured.",
        ),
        "methodology": {"gate_engine": "deterministic", "token": "sk-proj-secretvalue"},
        "limitations": ("Judge agreement has not been measured.",),
        "artifact_hashes": {"golden_set": "a" * 64},
    }
    values.update(overrides)
    return ReportDocument(**values)


def test_report_contract_renders_canonical_secret_safe_artifacts() -> None:
    report = _report()

    json_bytes = report_json_bytes(report)
    html_bytes = report_html_bytes(report)
    csv_bytes = report_csv_bytes(report)

    parsed = json.loads(json_bytes)
    assert parsed["decision"] == "NEEDS_REVIEW"
    assert parsed["methodology"]["token"] == "[REDACTED]"
    assert b"sk-proj-secretvalue" not in json_bytes + html_bytes + csv_bytes
    assert b"tool_case_001" in html_bytes
    assert csv_bytes.startswith(b"category,stable_key")
    assert report_checksum(report) == report_checksum(report)
    assert len(report_checksum(report)) == 64


def test_report_html_has_no_script_and_discloses_raw_denominators() -> None:
    rendered = report_html_bytes(_report()).decode("utf-8")

    assert "<script" not in rendered.lower()
    assert "1/2 (50.0%)" in rendered
    assert "1/1 (100.0%)" in rendered
    assert "JUDGE_RELIABILITY_INSUFFICIENT" in rendered


def test_unmeasured_judge_cannot_be_marked_reliable_or_hidden_from_gate() -> None:
    with pytest.raises(ValidationError):
        JudgeCalibration(
            status="NOT_MEASURED",
            labelled_cases=0,
            reliability_sufficient=True,
            methodology_note="not measured",
        )

    with pytest.raises(ValidationError):
        _report(gate_reasons=())


def test_report_rate_cannot_claim_an_unmeasured_percentage() -> None:
    with pytest.raises(ValidationError):
        ReportRate(numerator=1, denominator=3, value=0.9)


def test_go_report_cannot_retain_failure_reasons() -> None:
    measured = JudgeCalibration(
        status="MEASURED",
        labelled_cases=40,
        agreement=_rate(36, 40),
        reliability_sufficient=True,
        methodology_note="Independent labels compared to frozen Judge outputs.",
    )
    with pytest.raises(ValidationError):
        _report(
            decision=GateDecision.GO,
            judge_calibration=measured,
            gate_reasons=(GateReasonCode.OVERALL_PASS_RATE_BELOW_GATE,),
        )


def test_artifact_hashes_must_be_sha256() -> None:
    with pytest.raises(ValidationError):
        _report(artifact_hashes={"golden_set": "not-a-digest"})
