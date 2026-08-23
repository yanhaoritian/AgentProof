from types import SimpleNamespace

from agentproof.application.report_access import _report_document
from agentproof.domain.enums import GateDecision, GateReasonCode
from agentproof.services.reporting import (
    JudgeCalibrationV01,
    ReportDocumentV01,
    ReportMetricsV01,
    ReportPairedChanges,
    ReportRateV01,
    ReportRiskSummaryV01,
    ReportScope,
    report_checksum_v01,
)


def test_persisted_v01_report_uses_its_original_schema_and_checksum() -> None:
    document = ReportDocumentV01(
        decision=GateDecision.NEEDS_REVIEW,
        confidence="LOW",
        gate_reasons=(GateReasonCode.JUDGE_RELIABILITY_INSUFFICIENT,),
        scope=ReportScope(
            project_id="project-legacy",
            run_id="run-legacy",
            target_version="target-v1",
            baseline_version=None,
            golden_set_version="golden-v1",
            valid_cases=0,
            invalid_cases=0,
            inconclusive_cases=0,
        ),
        metrics=ReportMetricsV01(
            total_cases=0,
            passed_cases=0,
            failed_cases=0,
            target_error_cases=0,
            target_timeout_cases=0,
            evaluator_error_cases=0,
            ambiguous_delivery_cases=0,
            skipped_cases=0,
            cancelled_cases=0,
            overall_pass_rate=ReportRateV01(
                numerator=0,
                denominator=0,
                value=0.0,
            ),
            critical_case_pass_rate=ReportRateV01(
                numerator=0,
                denominator=0,
                value=0.0,
            ),
            infra_error_rate=ReportRateV01(
                numerator=0,
                denominator=0,
                value=0.0,
            ),
        ),
        risk_summary=ReportRiskSummaryV01(
            confirmed_critical_failures=0,
            unresolved_human_disagreements=0,
        ),
        paired_changes=ReportPairedChanges(
            strictly_comparable=False,
            comparability_issues=("NO_BASELINE",),
        ),
        judge_calibration=JudgeCalibrationV01(
            status="NOT_MEASURED",
            labelled_cases=0,
            reliability_sufficient=False,
            methodology_note="Legacy report has no independent human labels.",
        ),
        methodology={"gate_engine": "deterministic-v1"},
        limitations=("Legacy zero-denominator rates used the v0.1 encoding.",),
        artifact_hashes={"golden_set": "a" * 64},
    )
    row = SimpleNamespace(
        report_version="0.1",
        decision=document.decision.value,
        confidence=document.confidence,
        gate_reasons=[reason.value for reason in document.gate_reasons],
        scope=document.scope.model_dump(mode="json"),
        metrics=document.metrics.model_dump(mode="json"),
        risk_summary=document.risk_summary.model_dump(mode="json"),
        paired_changes=document.paired_changes.model_dump(mode="json"),
        judge_calibration=document.judge_calibration.model_dump(mode="json"),
        version_snapshot=None,
        baseline_version_snapshot=None,
        resource_statistics=None,
        methodology=document.methodology,
        limitations=list(document.limitations),
        artifact_hashes={
            **document.artifact_hashes,
            "report_json": report_checksum_v01(document),
            "report_html": "c" * 64,
        },
        csv_artifact_id=None,
        checksum=report_checksum_v01(document),
    )

    loaded = _report_document(row)

    assert loaded == document
    assert loaded.report_version == "0.1"
