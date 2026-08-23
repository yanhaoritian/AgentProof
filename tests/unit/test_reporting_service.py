import csv
import io
import json
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest
from pydantic import ValidationError

from agentproof.domain.enums import GateDecision, GateReasonCode
from agentproof.application.report_access import (
    ReportContractError,
    _legacy_v02_checksum,
    _redacted_report_view,
    _report_document,
)
from agentproof.services.reporting import (
    JudgeCalibration,
    ReportDistribution,
    ReportDocument,
    ReportDocumentV01,
    ReportMetrics,
    ReportMetricsV01,
    ReportPair,
    ReportPairedChanges,
    ReportPopulationStatistics,
    ReportRate,
    ReportRateV01,
    ReportRepresentativeFailure,
    ReportResourceStatistics,
    ReportRiskSummary,
    ReportRunStatistics,
    ReportScope,
    ReportVersionSnapshot,
    report_checksum,
    report_checksum_v01,
    report_csv_bytes,
    report_html_bytes,
    report_json_bytes,
    report_json_bytes_v01,
)
from agentproof.services.metrics import wilson_95_interval


def _rate(numerator: int, denominator: int) -> ReportRate:
    return ReportRate(
        numerator=numerator,
        denominator=denominator,
        status="MEASURED" if denominator else "NOT_MEASURED",
        value=numerator / denominator if denominator else None,
        wilson_95=wilson_95_interval(numerator, denominator),
    )


def _distribution(
    unit: str,
    *values: float,
) -> ReportDistribution:
    if not values:
        return ReportDistribution(
            status="NOT_MEASURED",
            unit=unit,
            sample_count=0,
        )
    ordered = sorted(values)
    return ReportDistribution(
        status="MEASURED",
        unit=unit,
        sample_count=len(ordered),
        minimum=ordered[0],
        maximum=ordered[-1],
        total=sum(ordered),
        p50=ordered[(len(ordered) - 1) // 2],
        p95=ordered[-1],
    )


def _run_statistics() -> ReportRunStatistics:
    return ReportRunStatistics(
        all_cases=ReportPopulationStatistics(
            case_count=2,
            latency_ms=_distribution("milliseconds", 10, 20),
            total_tokens=_distribution("tokens", 5, 7),
            cost_units=_distribution("cost_units", 0, 1),
        ),
        successful_cases=ReportPopulationStatistics(
            case_count=1,
            latency_ms=_distribution("milliseconds", 10),
            total_tokens=_distribution("tokens", 5),
            cost_units=_distribution("cost_units", 0),
        ),
    )


def _version_snapshot() -> ReportVersionSnapshot:
    return ReportVersionSnapshot(
        snapshot_schema_version="agentproof.run-snapshot.v1",
        frozen_snapshot_sha256="1" * 64,
        golden_set_version_id="golden-id",
        golden_set_version_name="golden-v1",
        golden_set_checksum="2" * 64,
        spec_version_id="spec-id",
        spec_checksum="3" * 64,
        rubric_version_id="rubric-id",
        rubric_checksum="4" * 64,
        target_version_id="target-id",
        target_version_name="candidate-v2",
        target_config_sha256="5" * 64,
        target_build_sha="build-v2",
        target_model_name="demo-model",
        target_prompt_version="prompt-v2",
        target_data_version="data-v1",
        endpoint_fingerprint="6" * 64,
        target_evidence_level="E3",
        rule_engine_version="builtin-v1",
        judge_enabled=False,
        agentproof_code_sha="7" * 40,
        agentproof_image_digest="sha256:" + "8" * 64,
        budget_metric="total_tokens",
        limits={"concurrency": 1},
        run_created_at=datetime(2026, 8, 5, tzinfo=UTC),
    )


def test_report_snapshot_requires_honest_guided_scope_counts() -> None:
    smoke = _version_snapshot().model_copy(
        update={
            "evaluation_scope": "SMOKE",
            "selected_case_count": 1,
            "golden_case_count": 30,
        }
    )
    assert ReportVersionSnapshot.model_validate(smoke.model_dump()).evaluation_scope == "SMOKE"

    with pytest.raises(ValidationError, match="SMOKE report scope"):
        ReportVersionSnapshot.model_validate(
            {
                **smoke.model_dump(mode="python"),
                "selected_case_count": 2,
            }
        )

    with pytest.raises(ValidationError, match="FULL report scope"):
        ReportVersionSnapshot.model_validate(
            {
                **smoke.model_dump(mode="python"),
                "evaluation_scope": "FULL",
            }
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
            capability_pass_rates=(),
            dimension_pass_rates=(),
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
        "version_snapshot": _version_snapshot(),
        "baseline_version_snapshot": _version_snapshot().model_copy(
            update={
                "frozen_snapshot_sha256": "9" * 64,
                "target_version_id": "baseline-target-id",
                "target_version_name": "baseline-v1",
                "target_config_sha256": "0" * 64,
            }
        ),
        "resource_statistics": ReportResourceStatistics(
            baseline=_run_statistics(),
            candidate=_run_statistics(),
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


def test_current_v02_checksum_does_not_guess_legacy_from_omitted_defaults() -> None:
    raw = _report().model_dump(mode="json")
    for key in ("version_snapshot", "baseline_version_snapshot"):
        snapshot = raw[key]
        for field_name in (
            "budget_metric",
            "evaluation_scope",
            "selected_case_count",
            "golden_case_count",
        ):
            snapshot.pop(field_name)
    legacy = ReportDocument.model_validate(raw)

    assert report_checksum(legacy) == (
        "f8a9b7d7d200948c21364944e8d5cc1001ad16c6350636fa90ffb96f1e101d7c"
    )
    assert _legacy_v02_checksum(raw) == (
        "0ab674c2d855e2600e620d2597763ccc548e63b78fe0dc27a2e1e38e8f6d8d15"
    )
    parsed = json.loads(report_json_bytes(legacy))
    assert parsed["version_snapshot"]["budget_metric"] == "cost_units"
    assert parsed["version_snapshot"]["evaluation_scope"] is None


def test_report_access_reads_original_v02_row_without_rewriting_checksum() -> None:
    raw = _report().model_dump(mode="json")
    for key in ("version_snapshot", "baseline_version_snapshot"):
        snapshot = raw[key]
        for field_name in (
            "budget_metric",
            "evaluation_scope",
            "selected_case_count",
            "golden_case_count",
        ):
            snapshot.pop(field_name)
    legacy_checksum = (
        "0ab674c2d855e2600e620d2597763ccc548e63b78fe0dc27a2e1e38e8f6d8d15"
    )
    row = SimpleNamespace(
        report_version="0.2",
        decision=raw["decision"],
        confidence=raw["confidence"],
        gate_reasons=raw["gate_reasons"],
        scope=raw["scope"],
        metrics=raw["metrics"],
        risk_summary=raw["risk_summary"],
        paired_changes=raw["paired_changes"],
        judge_calibration=raw["judge_calibration"],
        version_snapshot=raw["version_snapshot"],
        baseline_version_snapshot=raw["baseline_version_snapshot"],
        resource_statistics=raw["resource_statistics"],
        methodology=raw["methodology"],
        limitations=raw["limitations"],
        artifact_hashes={
            **raw["artifact_hashes"],
            "report_json": legacy_checksum,
            "report_html": "b" * 64,
        },
        csv_artifact_id=None,
        checksum=legacy_checksum,
    )

    loaded = _report_document(row)

    assert loaded.report_version == "0.2"
    assert loaded.version_snapshot.evaluation_scope is None
    assert loaded.version_snapshot.budget_metric == "cost_units"

    row.artifact_hashes = {
        **row.artifact_hashes,
        "report_json": "c" * 64,
    }
    with pytest.raises(ReportContractError, match="JSON hash"):
        _report_document(row)
    row.artifact_hashes = {
        **row.artifact_hashes,
        "report_json": legacy_checksum,
    }
    row.version_snapshot = {
        **raw["version_snapshot"],
        "target_version_name": "tampered-target",
    }
    with pytest.raises(ReportContractError, match="checksum"):
        _report_document(row)


def test_legacy_v02_fallback_is_strict_and_uses_fixed_redaction_oracle() -> None:
    digest_with_phone_like_digits = (
        "d290b18678448645fbc23e51fa9c408747bb090819793601fb45c1a33de46eb4"
    )
    raw = _report(
        artifact_hashes={"harness": digest_with_phone_like_digits}
    ).model_dump(mode="json")
    for key in ("version_snapshot", "baseline_version_snapshot"):
        snapshot = raw[key]
        for field_name in (
            "budget_metric",
            "evaluation_scope",
            "selected_case_count",
            "golden_case_count",
        ):
            snapshot.pop(field_name)

    assert _legacy_v02_checksum(raw) == (
        "30490528d9452191562f12cc011ce750de07be3ced227babc8e470a76eba5b8a"
    )
    assert report_checksum(ReportDocument.model_validate(raw)) == (
        "df154136003ea36726fa40621608fa3f8fe937fcc5fbf0be94f432d2521e05a2"
    )

    raw["version_snapshot"]["budget_metric"] = "cost_units"
    assert _legacy_v02_checksum(raw) is None


def test_report_redaction_preserves_machine_hashes_and_uuids() -> None:
    digest_with_phone_like_digits = (
        "d290b18678448645fbc23e51fa9c408747bb090819793601fb45c1a33de46eb4"
    )
    uuid_with_phone_like_digits = "00000000-0000-4000-8000-13812345678a"
    source = _report(
        artifact_hashes={"harness": digest_with_phone_like_digits},
        methodology={
            "gate_engine": "deterministic",
            "token": "sk-proj-secretvalue",
            "contact": "13812345678",
            "opaque_note": "abc13812345678def",
        },
    )
    report = source.model_copy(
        update={
            "scope": source.scope.model_copy(
                update={"run_id": uuid_with_phone_like_digits}
            )
        }
    )

    json_bytes = report_json_bytes(report)
    html_bytes = report_html_bytes(report)
    csv_bytes = report_csv_bytes(report)
    combined = json_bytes + html_bytes + csv_bytes
    parsed = json.loads(json_bytes)

    assert parsed["artifact_hashes"]["harness"] == digest_with_phone_like_digits
    assert parsed["scope"]["run_id"] == uuid_with_phone_like_digits
    assert digest_with_phone_like_digits.encode() in html_bytes + csv_bytes
    assert uuid_with_phone_like_digits.encode() in html_bytes + csv_bytes
    assert b"sk-proj-secretvalue" not in combined
    assert parsed["methodology"]["token"] == "[REDACTED]"
    assert parsed["methodology"]["contact"] == "[REDACTED_PHONE]"
    # This is the committed v0.2 Artifact contract. Read APIs apply the
    # stricter path-aware presentation redaction asserted below.
    assert parsed["methodology"]["opaque_note"] == "abc13812345678def"


def test_report_read_view_preserves_only_schema_typed_machine_tokens() -> None:
    digest_with_phone_like_digits = (
        "d290b18678448645fbc23e51fa9c408747bb090819793601fb45c1a33de46eb4"
    )
    uuid_with_phone_like_digits = "00000000-0000-4000-8000-13812345678a"
    value = _report(
        artifact_hashes={"harness": digest_with_phone_like_digits},
        methodology={
            "gate_engine": "deterministic",
            "opaque_note": "abc13812345678def",
        },
    ).model_dump(mode="json")
    value["scope"]["run_id"] = uuid_with_phone_like_digits
    value["version_snapshot"]["target_build_sha"] = "abc13812345678defabc"
    value.update(
        {
            "id": uuid_with_phone_like_digits,
            "workspace_id": uuid_with_phone_like_digits,
            "run_id": uuid_with_phone_like_digits,
            "comparison_id": uuid_with_phone_like_digits,
            "checksum": digest_with_phone_like_digits,
        }
    )

    safe = _redacted_report_view(value)

    assert safe["artifact_hashes"]["harness"] == digest_with_phone_like_digits
    assert safe["scope"]["run_id"] == uuid_with_phone_like_digits
    assert safe["id"] == uuid_with_phone_like_digits
    assert safe["workspace_id"] == uuid_with_phone_like_digits
    assert safe["run_id"] == uuid_with_phone_like_digits
    assert safe["comparison_id"] == uuid_with_phone_like_digits
    assert safe["checksum"] == digest_with_phone_like_digits
    assert safe["version_snapshot"]["target_build_sha"] == (
        "abc13812345678defabc"
    )
    assert safe["methodology"]["opaque_note"] == "abc[REDACTED_PHONE]def"


def test_report_html_has_no_script_and_discloses_raw_denominators() -> None:
    rendered = report_html_bytes(_report()).decode("utf-8")

    assert "<script" not in rendered.lower()
    assert "1/2 (50.0%; Wilson 95%" in rendered
    assert "1/1 (100.0%; Wilson 95%" in rendered
    assert "JUDGE_RELIABILITY_INSUFFICIENT" in rendered
    assert "Raw pair counts" in rendered
    assert "Frozen version snapshot" in rendered
    assert "Run budget metric" in rendered
    assert "total_tokens" in rendered
    assert "Latency, token, and cost distributions" in rendered


def test_report_html_exposes_the_complete_contract_without_utf8_corruption() -> None:
    pair = ReportPair(
        stable_key="中文用例_001",
        baseline_outcome="FAIL",
        candidate_outcome="PASS",
        severity="HIGH",
    )
    rendered = report_html_bytes(
        _report(
            paired_changes=ReportPairedChanges(
                fixed=(pair,),
                regressed=(pair,),
                persistently_failed=(pair,),
                newly_passed=(pair,),
                pass_to_pass=(pair,),
                non_binary=(pair,),
                baseline_only=("baseline_only_001",),
                candidate_only=("candidate_only_001",),
                raw_pair_counts={"fixed": 1, "intersection": 2},
                strictly_comparable=False,
                comparability_issues=("Golden Set checksum differs",),
            ),
            risk_summary=ReportRiskSummary(
                confirmed_critical_failures=1,
                critical_regressions=None,
                unresolved_human_disagreements=2,
                diagnosis_reason_counts={"WRONG_TOOL": 1},
                representative_failures=(
                    ReportRepresentativeFailure(
                        stable_key="中文用例_001",
                        outcome="FAIL",
                        severity="HIGH",
                        reason="工具选择错误，需人工复核。",
                        owner="TARGET_AGENT",
                        recommendations=("限制工具白名单。",),
                    ),
                ),
            ),
            limitations=("中文限制：仅使用内置演示数据。",),
        )
    ).decode("utf-8")

    assert "�" not in rendered
    assert "中文用例_001" in rendered
    assert "工具选择错误，需人工复核。" in rendered
    assert "中文限制：仅使用内置演示数据。" in rendered
    assert "Raw outcome counts" in rendered
    assert "Target errors" in rendered
    assert "Critical regressions" in rendered
    assert "Representative failures" in rendered
    assert "Newly passed" in rendered
    assert "Pass to pass" in rendered
    assert "Non-binary" in rendered
    assert "baseline_only_001" in rendered
    assert "candidate_only_001" in rendered
    assert "Golden Set checksum differs" in rendered
    assert "Human-labelled cases" in rendered
    assert "Reliability sufficient" in rendered
    assert "delta P50=+0" in rendered


def test_report_csv_neutralizes_spreadsheet_formula_injection() -> None:
    report = _report(
        paired_changes=ReportPairedChanges(
            regressed=(
                ReportPair(
                    stable_key="=2+2",
                    baseline_outcome="@baseline",
                    candidate_outcome="-1+1",
                    severity="+HIGH",
                ),
            ),
            baseline_only=("@baseline-only",),
            comparability_issues=("=checksum mismatch",),
        ),
        risk_summary=ReportRiskSummary(
            confirmed_critical_failures=1,
            critical_regressions=1,
            unresolved_human_disagreements=0,
            representative_failures=(
                ReportRepresentativeFailure(
                    stable_key="=2+2",
                    outcome="@FAIL",
                    severity="+HIGH",
                    reason="=HYPERLINK(\"https://invalid.example\")",
                    owner="@owner",
                    recommendations=("+SUM(1,1)", "中文建议"),
                ),
            ),
        ),
        limitations=("=malicious disclosure",),
    )

    decoded = report_csv_bytes(report).decode("utf-8")
    rows = list(csv.reader(io.StringIO(decoded)))
    cells = [cell for row in rows for cell in row]

    assert "'=2+2" in cells
    assert "'@baseline" in cells
    assert "'-1+1" in cells
    assert "'=HYPERLINK(\"https://invalid.example\")" in cells
    assert "中文建议" in decoded
    for cell in cells:
        assert not cell.lstrip(" \t\r\n\ufeff").startswith(("=", "+", "-", "@"))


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


@pytest.mark.parametrize(
    ("status", "labelled_cases", "agreements", "reliability_sufficient"),
    (
        ("NOT_MEASURED", 0, None, False),
        ("INSUFFICIENT", 1, 1, False),
        ("INSUFFICIENT", 39, 30, False),
        ("DISABLED", 0, None, False),
        ("DISABLED", 40, 27, False),
        ("NEEDS_REVIEW", 40, 28, False),
        ("SUFFICIENT", 40, 34, False),
        ("SUFFICIENT", 40, 34, True),
    ),
)
def test_judge_calibration_v02_accepts_only_defined_status_shapes(
    status: str,
    labelled_cases: int,
    agreements: int | None,
    reliability_sufficient: bool,
) -> None:
    calibration = JudgeCalibration(
        status=status,
        labelled_cases=labelled_cases,
        agreement=_rate(agreements, labelled_cases) if agreements is not None else None,
        reliability_sufficient=reliability_sufficient,
        methodology_note="Frozen independent human-label calibration.",
    )

    assert calibration.status == status


@pytest.mark.parametrize(
    ("status", "labelled_cases", "agreements", "reliability_sufficient"),
    (
        ("MEASURED", 40, 36, True),
        ("NOT_MEASURED", 1, 1, False),
        ("INSUFFICIENT", 40, 36, False),
        ("DISABLED", 40, 28, False),
        ("NEEDS_REVIEW", 40, 27, False),
        ("NEEDS_REVIEW", 40, 34, False),
        ("NEEDS_REVIEW", 40, 30, True),
        ("SUFFICIENT", 40, 33, False),
    ),
)
def test_judge_calibration_v02_rejects_undefined_status_shapes(
    status: str,
    labelled_cases: int,
    agreements: int | None,
    reliability_sufficient: bool,
) -> None:
    with pytest.raises(ValidationError):
        JudgeCalibration(
            status=status,
            labelled_cases=labelled_cases,
            agreement=(
                _rate(agreements, labelled_cases) if agreements is not None else None
            ),
            reliability_sufficient=reliability_sufficient,
            methodology_note="Frozen independent human-label calibration.",
        )


def test_report_rate_cannot_claim_an_unmeasured_percentage() -> None:
    with pytest.raises(ValidationError):
        ReportRate(numerator=1, denominator=3, value=0.9)

    with pytest.raises(ValidationError):
        ReportRate(
            numerator=0,
            denominator=0,
            status="MEASURED",
            value=0.0,
        )

    rate = _rate(0, 0)
    assert rate.status == "NOT_MEASURED"
    assert rate.value is None
    assert rate.wilson_95 is None


def test_go_report_cannot_retain_failure_reasons() -> None:
    measured = JudgeCalibration(
        status="SUFFICIENT",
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


def test_baseline_scope_requires_frozen_snapshot_and_resource_evidence() -> None:
    with pytest.raises(ValidationError, match="baseline version snapshot"):
        _report(baseline_version_snapshot=None)

    without_baseline_scope = _report().scope.model_copy(
        update={"baseline_version": None}
    )
    with pytest.raises(ValidationError, match="baseline scope"):
        _report(scope=without_baseline_scope)


def test_representative_failures_are_capped_at_five() -> None:
    failure = ReportRepresentativeFailure(
        stable_key="case_001",
        outcome="FAIL",
        severity="HIGH",
        reason="Wrong tool selected.",
        owner="TARGET_AGENT",
    )
    with pytest.raises(ValidationError):
        ReportRiskSummary(
            confirmed_critical_failures=0,
            unresolved_human_disagreements=0,
            representative_failures=(failure,) * 6,
        )


def test_legacy_v01_contract_and_checksum_remain_readable() -> None:
    current = _report().model_dump(mode="json")
    current.pop("version_snapshot")
    current.pop("baseline_version_snapshot")
    current.pop("resource_statistics")
    current["report_version"] = "0.1"
    current["risk_summary"].pop("representative_failures")
    current["metrics"].pop("capability_pass_rates")
    current["metrics"].pop("dimension_pass_rates")
    for name in (
        "overall_pass_rate",
        "critical_case_pass_rate",
        "infra_error_rate",
    ):
        rate = current["metrics"][name]
        current["metrics"][name] = {
            "numerator": rate["numerator"],
            "denominator": rate["denominator"],
            "value": rate["value"] if rate["value"] is not None else 0.0,
        }
    legacy = ReportDocumentV01.model_validate(current)

    assert isinstance(legacy.metrics, ReportMetricsV01)
    assert isinstance(legacy.metrics.overall_pass_rate, ReportRateV01)
    payload = json.loads(report_json_bytes_v01(legacy))
    assert payload["report_version"] == "0.1"
    assert "representative_failures" not in payload["risk_summary"]
    assert report_checksum_v01(legacy) == (
        "09d7632b6de9a3cd709ee123a7ea1619653a3b5590f1c74b6746245a9d4c2e8e"
    )
