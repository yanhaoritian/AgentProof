"""Deterministic, secret-safe report contract and renderers.

The release decision and all numeric facts are supplied by the code-only Gate
aggregation.  This module deliberately has no model/provider dependency; a
future prose assistant may only populate separately labelled suggestions.
"""

from __future__ import annotations

import csv
import hashlib
import html
import io
import json
import re
from datetime import datetime
from typing import Any, Literal, Self, TypeAlias

from pydantic import BaseModel, ConfigDict, Field, model_validator

from agentproof.domain.enums import GateDecision, GateReasonCode
from agentproof.security.redaction import redact_value
from agentproof.services.metrics import (
    MINIMUM_HUMAN_LABELS,
    WilsonInterval,
    wilson_95_interval,
)


class _FrozenModel(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, str_strip_whitespace=True)


class ReportScope(_FrozenModel):
    project_id: str = Field(min_length=1, max_length=100)
    run_id: str = Field(min_length=1, max_length=100)
    target_version: str = Field(min_length=1, max_length=200)
    baseline_version: str | None = Field(default=None, max_length=200)
    golden_set_version: str = Field(min_length=1, max_length=200)
    valid_cases: int = Field(ge=0)
    invalid_cases: int = Field(ge=0)
    inconclusive_cases: int = Field(ge=0)


class ReportRate(_FrozenModel):
    numerator: int = Field(ge=0)
    denominator: int = Field(ge=0)
    status: Literal["MEASURED", "NOT_MEASURED"]
    value: float | None = Field(default=None, ge=0.0, le=1.0, allow_inf_nan=False)
    wilson_95: WilsonInterval | None = None

    @model_validator(mode="after")
    def value_is_derived_from_counts(self) -> Self:
        if self.numerator > self.denominator:
            raise ValueError("report rate numerator cannot exceed denominator")
        if self.denominator == 0:
            if (
                self.numerator != 0
                or self.status != "NOT_MEASURED"
                or self.value is not None
                or self.wilson_95 is not None
            ):
                raise ValueError(
                    "zero-denominator report rate must be NOT_MEASURED and null"
                )
            return self
        expected = self.numerator / self.denominator
        expected_interval = wilson_95_interval(self.numerator, self.denominator)
        if (
            self.status != "MEASURED"
            or self.value is None
            or abs(self.value - expected) > 1e-12
            or self.wilson_95 is None
            or expected_interval is None
            or abs(self.wilson_95.lower - expected_interval.lower) > 1e-12
            or abs(self.wilson_95.upper - expected_interval.upper) > 1e-12
        ):
            raise ValueError(
                "measured report rate must match raw counts and its Wilson 95% interval"
            )
        return self


class ReportRateV01(_FrozenModel):
    """Frozen Day 5 report-rate contract retained for immutable v0.1 rows."""

    numerator: int = Field(ge=0)
    denominator: int = Field(ge=0)
    value: float = Field(ge=0.0, le=1.0, allow_inf_nan=False)

    @model_validator(mode="after")
    def value_is_derived_from_counts(self) -> Self:
        expected = self.numerator / self.denominator if self.denominator else 0.0
        if abs(self.value - expected) > 1e-12:
            raise ValueError("v0.1 report rate must be derived from its raw counts")
        return self


class ReportBreakdown(_FrozenModel):
    stable_id: str = Field(min_length=1, max_length=160)
    name: str = Field(min_length=1, max_length=300)
    basis: Literal[
        "EFFECTIVE_CASE_OUTCOME",
        "JUDGE_CRITERION",
        "RUBRIC_CRITERIA",
    ]
    assigned_cases: int = Field(ge=0)
    measured_cases: int = Field(ge=0)
    passed_cases: int = Field(ge=0)
    failed_cases: int = Field(ge=0)
    unresolved_cases: int = Field(ge=0)
    pass_rate: ReportRate

    @model_validator(mode="after")
    def counts_are_consistent(self) -> Self:
        if self.measured_cases != self.passed_cases + self.failed_cases:
            raise ValueError("breakdown measured cases must equal pass and fail counts")
        if self.assigned_cases != self.measured_cases + self.unresolved_cases:
            raise ValueError("breakdown assigned cases must include unresolved cases")
        if (
            self.pass_rate.numerator != self.passed_cases
            or self.pass_rate.denominator != self.measured_cases
        ):
            raise ValueError("breakdown pass rate must match its raw case counts")
        return self


class ReportMetrics(_FrozenModel):
    total_cases: int = Field(ge=0)
    passed_cases: int = Field(ge=0)
    failed_cases: int = Field(ge=0)
    target_error_cases: int = Field(ge=0)
    target_timeout_cases: int = Field(ge=0)
    evaluator_error_cases: int = Field(ge=0)
    ambiguous_delivery_cases: int = Field(ge=0)
    skipped_cases: int = Field(ge=0)
    cancelled_cases: int = Field(ge=0)
    overall_pass_rate: ReportRate
    critical_case_pass_rate: ReportRate
    infra_error_rate: ReportRate
    capability_pass_rates: tuple[ReportBreakdown, ...]
    dimension_pass_rates: tuple[ReportBreakdown, ...]


class ReportMetricsV01(_FrozenModel):
    total_cases: int = Field(ge=0)
    passed_cases: int = Field(ge=0)
    failed_cases: int = Field(ge=0)
    target_error_cases: int = Field(ge=0)
    target_timeout_cases: int = Field(ge=0)
    evaluator_error_cases: int = Field(ge=0)
    ambiguous_delivery_cases: int = Field(ge=0)
    skipped_cases: int = Field(ge=0)
    cancelled_cases: int = Field(ge=0)
    overall_pass_rate: ReportRateV01
    critical_case_pass_rate: ReportRateV01
    infra_error_rate: ReportRateV01


class ReportDistribution(_FrozenModel):
    """Nearest-rank distribution with an explicit missing-data state."""

    status: Literal["MEASURED", "NOT_MEASURED"]
    unit: Literal["milliseconds", "tokens", "cost_units"]
    sample_count: int = Field(ge=0)
    minimum: float | None = Field(default=None, ge=0, allow_inf_nan=False)
    maximum: float | None = Field(default=None, ge=0, allow_inf_nan=False)
    total: float | None = Field(default=None, ge=0, allow_inf_nan=False)
    p50: float | None = Field(default=None, ge=0, allow_inf_nan=False)
    p95: float | None = Field(default=None, ge=0, allow_inf_nan=False)

    @model_validator(mode="after")
    def distribution_shape_is_consistent(self) -> Self:
        values = (self.minimum, self.maximum, self.total, self.p50, self.p95)
        if self.sample_count == 0:
            if self.status != "NOT_MEASURED" or any(value is not None for value in values):
                raise ValueError(
                    "empty report distribution must be NOT_MEASURED with null statistics"
                )
            return self
        if self.status != "MEASURED" or any(value is None for value in values):
            raise ValueError("non-empty report distribution must contain all statistics")
        assert self.minimum is not None
        assert self.maximum is not None
        assert self.total is not None
        assert self.p50 is not None
        assert self.p95 is not None
        if not self.minimum <= self.p50 <= self.p95 <= self.maximum:
            raise ValueError("report distribution percentiles are not ordered")
        if self.total + 1e-12 < self.maximum:
            raise ValueError("report distribution total cannot be below its maximum")
        return self


class ReportPopulationStatistics(_FrozenModel):
    case_count: int = Field(ge=0)
    latency_ms: ReportDistribution
    total_tokens: ReportDistribution
    cost_units: ReportDistribution

    @model_validator(mode="after")
    def sample_counts_do_not_exceed_cases(self) -> Self:
        if any(
            distribution.sample_count > self.case_count
            for distribution in (self.latency_ms, self.total_tokens, self.cost_units)
        ):
            raise ValueError("resource distribution samples cannot exceed case_count")
        return self


class ReportRunStatistics(_FrozenModel):
    all_cases: ReportPopulationStatistics
    successful_cases: ReportPopulationStatistics

    @model_validator(mode="after")
    def successful_population_is_a_subset(self) -> Self:
        if self.successful_cases.case_count > self.all_cases.case_count:
            raise ValueError("successful cases cannot exceed all cases")
        return self


class ReportResourceStatistics(_FrozenModel):
    candidate: ReportRunStatistics
    baseline: ReportRunStatistics | None = None


class ReportVersionSnapshot(_FrozenModel):
    snapshot_schema_version: str = Field(min_length=1, max_length=100)
    frozen_snapshot_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    golden_set_version_id: str = Field(min_length=1, max_length=100)
    golden_set_version_name: str = Field(min_length=1, max_length=200)
    golden_set_checksum: str = Field(pattern=r"^[0-9a-f]{64}$")
    spec_version_id: str | None = Field(default=None, max_length=100)
    spec_checksum: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")
    rubric_version_id: str | None = Field(default=None, max_length=100)
    rubric_checksum: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")
    target_version_id: str = Field(min_length=1, max_length=100)
    target_version_name: str = Field(min_length=1, max_length=200)
    target_config_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    target_build_sha: str | None = Field(default=None, max_length=200)
    target_image_digest: str | None = Field(default=None, max_length=200)
    target_model_name: str | None = Field(default=None, max_length=200)
    target_prompt_version: str | None = Field(default=None, max_length=200)
    target_data_version: str | None = Field(default=None, max_length=200)
    target_tool_version: str | None = Field(default=None, max_length=200)
    random_seed: str | None = Field(default=None, max_length=200)
    endpoint_fingerprint: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")
    target_evidence_level: str = Field(min_length=1, max_length=20)
    rule_engine_version: str = Field(min_length=1, max_length=100)
    judge_enabled: bool
    judge_provider: str | None = Field(default=None, max_length=100)
    judge_model: str | None = Field(default=None, max_length=200)
    judge_prompt_version: str | None = Field(default=None, max_length=100)
    judge_prompt_sha256: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")
    judge_evaluator_fingerprint: str | None = Field(
        default=None, pattern=r"^[0-9a-f]{64}$"
    )
    agentproof_code_sha: str = Field(min_length=1, max_length=200)
    agentproof_image_digest: str = Field(min_length=1, max_length=200)
    budget_metric: Literal["cost_units", "total_tokens"] = "cost_units"
    evaluation_scope: Literal["SMOKE", "FULL"] | None = None
    selected_case_count: int | None = Field(default=None, ge=1, le=50)
    golden_case_count: int | None = Field(default=None, ge=1, le=50)
    limits: dict[str, Any]
    run_created_at: datetime

    @model_validator(mode="after")
    def judge_snapshot_is_consistent(self) -> Self:
        judge_values = (
            self.judge_provider,
            self.judge_model,
            self.judge_prompt_version,
            self.judge_prompt_sha256,
            self.judge_evaluator_fingerprint,
        )
        if self.judge_enabled and any(value is None for value in judge_values):
            raise ValueError("enabled Judge snapshot requires complete provenance")
        if not self.judge_enabled and any(value is not None for value in judge_values):
            raise ValueError("disabled Judge snapshot cannot contain provider provenance")
        if self.evaluation_scope is None:
            if self.golden_case_count is not None:
                raise ValueError(
                    "Golden Case count is only available for a typed evaluation scope"
                )
        else:
            if self.selected_case_count is None or self.golden_case_count is None:
                raise ValueError(
                    "typed evaluation scope requires selected and Golden Case counts"
                )
            if self.selected_case_count > self.golden_case_count:
                raise ValueError("selected Case count cannot exceed Golden Case count")
            if self.evaluation_scope == "SMOKE" and self.selected_case_count != 1:
                raise ValueError("SMOKE report scope requires exactly one selected Case")
            if (
                self.evaluation_scope == "FULL"
                and self.selected_case_count != self.golden_case_count
            ):
                raise ValueError("FULL report scope must cover the entire Golden Set")
        return self


class ReportRepresentativeFailure(_FrozenModel):
    stable_key: str = Field(min_length=1, max_length=160)
    outcome: str = Field(min_length=1, max_length=32)
    severity: str = Field(min_length=1, max_length=16)
    reason: str = Field(min_length=1, max_length=2_000)
    owner: str = Field(min_length=1, max_length=32)
    recommendations: tuple[str, ...] = Field(default=(), max_length=10)

    @model_validator(mode="after")
    def recommendations_are_bounded(self) -> Self:
        if any(not item or len(item) > 1_000 for item in self.recommendations):
            raise ValueError(
                "representative failure recommendations must be nonempty and bounded"
            )
        return self


class ReportRiskSummary(_FrozenModel):
    confirmed_critical_failures: int = Field(ge=0)
    critical_regressions: int | None = Field(default=None, ge=0)
    unresolved_human_disagreements: int = Field(ge=0)
    diagnosis_reason_counts: dict[str, int] = Field(default_factory=dict)
    representative_failures: tuple[ReportRepresentativeFailure, ...] = Field(
        default=(), max_length=5
    )

    @model_validator(mode="after")
    def counts_are_nonnegative(self) -> Self:
        if any(not key or value < 0 for key, value in self.diagnosis_reason_counts.items()):
            raise ValueError("diagnosis reason counts must have names and nonnegative values")
        return self


class ReportRiskSummaryV01(_FrozenModel):
    """Frozen v0.1 risk contract without v0.2 representative failures."""

    confirmed_critical_failures: int = Field(ge=0)
    critical_regressions: int | None = Field(default=None, ge=0)
    unresolved_human_disagreements: int = Field(ge=0)
    diagnosis_reason_counts: dict[str, int] = Field(default_factory=dict)

    @model_validator(mode="after")
    def counts_are_nonnegative(self) -> Self:
        if any(not key or value < 0 for key, value in self.diagnosis_reason_counts.items()):
            raise ValueError("diagnosis reason counts must have names and nonnegative values")
        return self


class ReportPair(_FrozenModel):
    stable_key: str = Field(min_length=1, max_length=160)
    baseline_outcome: str = Field(min_length=1, max_length=32)
    candidate_outcome: str = Field(min_length=1, max_length=32)
    severity: str = Field(min_length=1, max_length=16)


class ReportPairedChanges(_FrozenModel):
    fixed: tuple[ReportPair, ...] = ()
    regressed: tuple[ReportPair, ...] = ()
    persistently_failed: tuple[ReportPair, ...] = ()
    newly_passed: tuple[ReportPair, ...] = ()
    pass_to_pass: tuple[ReportPair, ...] = ()
    non_binary: tuple[ReportPair, ...] = ()
    baseline_only: tuple[str, ...] = ()
    candidate_only: tuple[str, ...] = ()
    raw_pair_counts: dict[str, int] = Field(default_factory=dict)
    strictly_comparable: bool = True
    comparability_issues: tuple[str, ...] = ()

    @model_validator(mode="after")
    def raw_counts_are_nonnegative(self) -> Self:
        if any(not key or value < 0 for key, value in self.raw_pair_counts.items()):
            raise ValueError("raw pair counts must have names and nonnegative values")
        return self


class JudgeCalibration(_FrozenModel):
    status: Literal[
        "NOT_MEASURED",
        "INSUFFICIENT",
        "DISABLED",
        "NEEDS_REVIEW",
        "SUFFICIENT",
    ]
    labelled_cases: int = Field(default=0, ge=0)
    agreement: ReportRate | None = None
    reliability_sufficient: bool = False
    methodology_note: str = Field(min_length=1, max_length=1_000)

    @model_validator(mode="after")
    def status_matches_measurement_and_thresholds(self) -> Self:
        if self.agreement is not None and self.agreement.denominator != self.labelled_cases:
            raise ValueError("Judge agreement denominator must equal labelled_cases")

        agreement_value = self.agreement.value if self.agreement is not None else None
        if self.status == "NOT_MEASURED":
            if (
                self.labelled_cases != 0
                or self.agreement is not None
                or self.reliability_sufficient
            ):
                raise ValueError(
                    "NOT_MEASURED Judge calibration must have no labels or agreement"
                )
        elif self.status == "INSUFFICIENT":
            if (
                not 0 < self.labelled_cases < MINIMUM_HUMAN_LABELS
                or self.agreement is None
                or self.reliability_sufficient
            ):
                raise ValueError(
                    "INSUFFICIENT Judge calibration requires 1-39 measured labels"
                )
        elif self.status == "DISABLED":
            disabled_judge = self.labelled_cases == 0 and self.agreement is None
            low_agreement = (
                self.labelled_cases >= MINIMUM_HUMAN_LABELS
                and agreement_value is not None
                and agreement_value < 0.70
            )
            if (
                not (disabled_judge or low_agreement)
                or self.reliability_sufficient
            ):
                raise ValueError(
                    "DISABLED Judge calibration requires a disabled Judge or agreement below 70%"
                )
        elif self.status == "NEEDS_REVIEW":
            if (
                self.labelled_cases < MINIMUM_HUMAN_LABELS
                or agreement_value is None
                or not 0.70 <= agreement_value < 0.85
                or self.reliability_sufficient
            ):
                raise ValueError(
                    "NEEDS_REVIEW Judge calibration requires 40+ labels and 70%-85% agreement"
                )
        elif (
            self.labelled_cases < MINIMUM_HUMAN_LABELS
            or agreement_value is None
            or agreement_value < 0.85
        ):
            raise ValueError(
                "SUFFICIENT Judge calibration requires 40+ labels and at least 85% agreement"
            )
        return self


class JudgeCalibrationV01(_FrozenModel):
    status: str = Field(
        pattern=(
            r"^(MEASURED|INSUFFICIENT_SAMPLE|NOT_MEASURED|INSUFFICIENT|"
            r"DISABLED|NEEDS_REVIEW|SUFFICIENT)$"
        )
    )
    labelled_cases: int = Field(default=0, ge=0)
    agreement: ReportRateV01 | None = None
    reliability_sufficient: bool = False
    methodology_note: str = Field(min_length=1, max_length=1_000)

    @model_validator(mode="after")
    def measured_status_has_rate(self) -> Self:
        if self.labelled_cases > 0 and self.agreement is None:
            raise ValueError("labelled Judge calibration requires an agreement rate")
        if self.status == "MEASURED" and self.agreement is None:
            raise ValueError("measured Judge calibration requires an agreement rate")
        if self.agreement is not None and self.agreement.denominator != self.labelled_cases:
            raise ValueError("Judge agreement denominator must equal labelled_cases")
        if self.status == "NOT_MEASURED" and self.labelled_cases:
            raise ValueError("unmeasured Judge calibration cannot contain labelled cases")
        if self.status not in {"MEASURED", "SUFFICIENT"} and self.reliability_sufficient:
            raise ValueError("unmeasured Judge reliability cannot be sufficient")
        return self


class ReportDocument(_FrozenModel):
    report_version: Literal["0.2"] = "0.2"
    decision: GateDecision
    confidence: str = Field(pattern=r"^(HIGH|MEDIUM|LOW)$")
    gate_reasons: tuple[GateReasonCode, ...]
    scope: ReportScope
    metrics: ReportMetrics
    risk_summary: ReportRiskSummary
    paired_changes: ReportPairedChanges
    judge_calibration: JudgeCalibration
    version_snapshot: ReportVersionSnapshot
    baseline_version_snapshot: ReportVersionSnapshot | None = None
    resource_statistics: ReportResourceStatistics
    methodology: dict[str, Any]
    limitations: tuple[str, ...]
    artifact_hashes: dict[str, str]

    @model_validator(mode="after")
    def hashes_are_sha256_and_uncertainty_is_disclosed(self) -> Self:
        if any(
            not name or len(digest) != 64 or any(ch not in "0123456789abcdef" for ch in digest)
            for name, digest in self.artifact_hashes.items()
        ):
            raise ValueError("artifact hashes must be lowercase SHA-256 values")
        if (
            not self.judge_calibration.reliability_sufficient
            and GateReasonCode.JUDGE_RELIABILITY_INSUFFICIENT not in self.gate_reasons
        ):
            raise ValueError("insufficient Judge reliability must be disclosed as a Gate reason")
        if self.decision is GateDecision.GO and self.gate_reasons:
            raise ValueError("GO reports cannot contain Gate failure/review reasons")
        has_baseline = self.scope.baseline_version is not None
        if has_baseline != (self.baseline_version_snapshot is not None):
            raise ValueError(
                "baseline scope and baseline version snapshot must be present together"
            )
        if has_baseline != (self.resource_statistics.baseline is not None):
            raise ValueError(
                "baseline scope and baseline resource statistics must be present together"
            )
        return self


class ReportDocumentV01(_FrozenModel):
    """Exact immutable report contract emitted before Wilson-aware v0.2."""

    report_version: Literal["0.1"] = "0.1"
    decision: GateDecision
    confidence: str = Field(pattern=r"^(HIGH|MEDIUM|LOW)$")
    gate_reasons: tuple[GateReasonCode, ...]
    scope: ReportScope
    metrics: ReportMetricsV01
    risk_summary: ReportRiskSummaryV01
    paired_changes: ReportPairedChanges
    judge_calibration: JudgeCalibrationV01
    methodology: dict[str, Any]
    limitations: tuple[str, ...]
    artifact_hashes: dict[str, str]

    @model_validator(mode="after")
    def hashes_are_sha256_and_uncertainty_is_disclosed(self) -> Self:
        if any(
            not name
            or len(digest) != 64
            or any(ch not in "0123456789abcdef" for ch in digest)
            for name, digest in self.artifact_hashes.items()
        ):
            raise ValueError("artifact hashes must be lowercase SHA-256 values")
        if (
            not self.judge_calibration.reliability_sufficient
            and GateReasonCode.JUDGE_RELIABILITY_INSUFFICIENT not in self.gate_reasons
        ):
            raise ValueError("insufficient Judge reliability must be disclosed as a Gate reason")
        if self.decision is GateDecision.GO and self.gate_reasons:
            raise ValueError("GO reports cannot contain Gate failure/review reasons")
        return self


ReportDocumentLike: TypeAlias = ReportDocument | ReportDocumentV01


_REPORT_MACHINE_TOKEN = re.compile(
    r"(?<![0-9A-Za-z])(?:"
    r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-"
    r"[0-9a-fA-F]{4}-[0-9a-fA-F]{12}"
    r"|[0-9a-fA-F]{16,64}"
    r")(?![0-9A-Za-z])"
)


def _protect_report_machine_tokens(value: Any, tokens: list[str]) -> Any:
    """Hide typed UUID/hash material from free-text PII false positives.

    Report provenance intentionally contains UUIDs and cryptographic digests.  A
    digest can randomly contain an 11-digit substring that resembles a phone
    number; mutating it would make the checksum-bound report irreproducible.
    Purely numeric strings are not protected, so actual phone-like free text is
    still redacted.  Sensitive mapping names remain authoritative in
    ``redact_value`` and replace their complete value after this pass.
    """

    if isinstance(value, dict):
        return {
            _protect_report_machine_tokens(str(key), tokens): (
                _protect_report_machine_tokens(item, tokens)
            )
            for key, item in value.items()
        }
    if isinstance(value, list):
        return [_protect_report_machine_tokens(item, tokens) for item in value]
    if not isinstance(value, str):
        return value

    def replace(match: re.Match[str]) -> str:
        token = match.group(0)
        if "-" not in token and re.search(r"[a-fA-F]", token) is None:
            return token
        marker = f"\ue000{len(tokens):x}\ue001"
        tokens.append(token)
        return marker

    return _REPORT_MACHINE_TOKEN.sub(replace, value)


def _restore_report_machine_tokens(value: Any, tokens: list[str]) -> Any:
    if isinstance(value, dict):
        return {
            _restore_report_machine_tokens(str(key), tokens): (
                _restore_report_machine_tokens(item, tokens)
            )
            for key, item in value.items()
        }
    if isinstance(value, list):
        return [_restore_report_machine_tokens(item, tokens) for item in value]
    if not isinstance(value, str):
        return value
    restored = value
    for index, token in enumerate(tokens):
        restored = restored.replace(f"\ue000{index:x}\ue001", token)
    return restored


def _redacted_report_payload(report: ReportDocumentLike) -> dict[str, Any]:
    tokens: list[str] = []
    protected = _protect_report_machine_tokens(
        report.model_dump(mode="json"),
        tokens,
    )
    redacted = redact_value(protected)
    restored = _restore_report_machine_tokens(redacted, tokens)
    if not isinstance(restored, dict):  # pragma: no cover - model_dump is a mapping
        raise ValueError("report payload must be a mapping")
    return restored


def _canonical_report_json_bytes(report: ReportDocumentLike) -> bytes:
    """Return canonical, UTF-8 JSON after recursively redacting credentials."""

    # v0.1 predates machine-token shielding and remains byte-for-byte frozen.
    # Current v0.2 reports retain the committed shielding contract.
    safe = (
        redact_value(report.model_dump(mode="json"))
        if isinstance(report, ReportDocumentV01)
        else _redacted_report_payload(report)
    )
    return json.dumps(
        safe,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")


def report_json_bytes(report: ReportDocument) -> bytes:
    return _canonical_report_json_bytes(report)


def report_checksum(report: ReportDocument) -> str:
    return hashlib.sha256(report_json_bytes(report)).hexdigest()


def report_json_bytes_v01(report: ReportDocumentV01) -> bytes:
    return _canonical_report_json_bytes(report)


def report_checksum_v01(report: ReportDocumentV01) -> str:
    return hashlib.sha256(report_json_bytes_v01(report)).hexdigest()


def _fmt_rate(rate: ReportRate) -> str:
    if rate.value is None or rate.wilson_95 is None:
        return f"{rate.numerator}/{rate.denominator} (NOT_MEASURED; Wilson 95% unavailable)"
    return (
        f"{rate.numerator}/{rate.denominator} ({rate.value:.1%}; Wilson 95% "
        f"[{rate.wilson_95.lower:.1%}, {rate.wilson_95.upper:.1%}])"
    )


def _fmt_distribution(distribution: ReportDistribution) -> str:
    if distribution.status == "NOT_MEASURED":
        return "NOT_MEASURED (0 samples)"
    assert distribution.p50 is not None
    assert distribution.p95 is not None
    assert distribution.minimum is not None
    assert distribution.maximum is not None
    assert distribution.total is not None
    return (
        f"n={distribution.sample_count}; min={distribution.minimum:g}; "
        f"P50={distribution.p50:g}; P95={distribution.p95:g}; "
        f"max={distribution.maximum:g}; total={distribution.total:g} "
        f"{distribution.unit}"
    )


def _fmt_change(
    candidate: ReportDistribution,
    baseline: ReportDistribution | None,
) -> str:
    if (
        baseline is None
        or baseline.status == "NOT_MEASURED"
        or candidate.status == "NOT_MEASURED"
    ):
        return "NOT_MEASURED"
    assert baseline.p50 is not None and baseline.p95 is not None
    assert candidate.p50 is not None and candidate.p95 is not None
    return (
        f"delta P50={candidate.p50 - baseline.p50:+g}; "
        f"delta P95={candidate.p95 - baseline.p95:+g} {candidate.unit}"
    )


def report_html_bytes(report: ReportDocument) -> bytes:
    """Render a self-contained read-only HTML report without active content."""

    safe = ReportDocument.model_validate(_redacted_report_payload(report))
    reasons = "".join(
        f"<li><code>{html.escape(reason.value)}</code></li>"
        for reason in safe.gate_reasons
    )
    if not reasons:
        reasons = "<li>All frozen gates passed.</li>"

    def key_value_rows(values: tuple[tuple[str, object], ...]) -> str:
        return "".join(
            f"<tr><th>{html.escape(label)}</th><td>{html.escape(str(value))}</td></tr>"
            for label, value in values
        )

    def string_items(title: str, values: tuple[str, ...]) -> str:
        items = "".join(f"<li><code>{html.escape(value)}</code></li>" for value in values)
        return (
            f"<h3>{html.escape(title)}</h3><ul>"
            f"{items or '<li>None</li>'}</ul>"
        )

    def pairs(title: str, values: tuple[ReportPair, ...]) -> str:
        rows = "".join(
            "<tr>"
            f"<td>{html.escape(item.stable_key)}</td>"
            f"<td>{html.escape(item.baseline_outcome)}</td>"
            f"<td>{html.escape(item.candidate_outcome)}</td>"
            f"<td>{html.escape(item.severity)}</td>"
            "</tr>"
            for item in values
        )
        if not rows:
            rows = '<tr><td colspan="4">None</td></tr>'
        return (
            f"<h3>{html.escape(title)}</h3><table><thead><tr><th>Stable key</th>"
            "<th>Baseline</th><th>Candidate</th><th>Severity</th></tr></thead>"
            f"<tbody>{rows}</tbody></table>"
        )

    def breakdowns(title: str, values: tuple[ReportBreakdown, ...]) -> str:
        rows = "".join(
            "<tr>"
            f"<td><code>{html.escape(item.stable_id)}</code></td>"
            f"<td>{html.escape(item.name)}</td>"
            f"<td>{item.assigned_cases}</td>"
            f"<td>{item.unresolved_cases}</td>"
            f"<td>{html.escape(_fmt_rate(item.pass_rate))}</td>"
            "</tr>"
            for item in values
        )
        if not rows:
            rows = '<tr><td colspan="5">NOT_MEASURED</td></tr>'
        return (
            f"<h3>{html.escape(title)}</h3><table><thead><tr><th>ID</th>"
            "<th>Name</th><th>Assigned</th><th>Unresolved</th><th>Pass rate</th>"
            f"</tr></thead><tbody>{rows}</tbody></table>"
        )

    limitations = "".join(f"<li>{html.escape(item)}</li>" for item in safe.limitations)
    calibration_rate = (
        _fmt_rate(safe.judge_calibration.agreement)
        if safe.judge_calibration.agreement is not None
        else f"0/{safe.judge_calibration.labelled_cases} (NOT_MEASURED)"
    )
    raw_pair_rows = "".join(
        f"<tr><td>{html.escape(name)}</td><td>{count}</td></tr>"
        for name, count in sorted(safe.paired_changes.raw_pair_counts.items())
    ) or '<tr><td colspan="2">No baseline pair counts.</td></tr>'
    artifact_hash_rows = "".join(
        f"<tr><td>{html.escape(name)}</td><td><code>{html.escape(digest)}</code></td></tr>"
        for name, digest in sorted(safe.artifact_hashes.items())
    ) or '<tr><td colspan="2">None recorded.</td></tr>'
    diagnosis_rows = "".join(
        f"<tr><td><code>{html.escape(name)}</code></td><td>{count}</td></tr>"
        for name, count in sorted(safe.risk_summary.diagnosis_reason_counts.items())
    ) or '<tr><td colspan="2">None recorded.</td></tr>'
    representative_failure_rows = ""
    for failure in safe.risk_summary.representative_failures:
        recommendations = "".join(
            f"<li>{html.escape(item)}</li>" for item in failure.recommendations
        ) or "<li>None recorded.</li>"
        representative_failure_rows += (
            "<tr>"
            f"<td><code>{html.escape(failure.stable_key)}</code></td>"
            f"<td>{html.escape(failure.outcome)}</td>"
            f"<td>{html.escape(failure.severity)}</td>"
            f"<td>{html.escape(failure.reason)}</td>"
            f"<td>{html.escape(failure.owner)}</td>"
            f"<td><ul>{recommendations}</ul></td>"
            "</tr>"
        )
    if not representative_failure_rows:
        representative_failure_rows = '<tr><td colspan="6">None recorded.</td></tr>'

    def snapshot_table(title: str, snapshot: ReportVersionSnapshot) -> str:
        rows = key_value_rows(
            (
                ("Snapshot schema", snapshot.snapshot_schema_version),
                ("Frozen snapshot SHA-256", snapshot.frozen_snapshot_sha256),
                ("Golden Set version ID", snapshot.golden_set_version_id),
                ("Golden Set version name", snapshot.golden_set_version_name),
                ("Golden Set checksum", snapshot.golden_set_checksum),
                ("Spec version ID", snapshot.spec_version_id or "NOT_MEASURED"),
                ("Spec checksum", snapshot.spec_checksum or "NOT_MEASURED"),
                ("Rubric version ID", snapshot.rubric_version_id or "NOT_MEASURED"),
                ("Rubric checksum", snapshot.rubric_checksum or "NOT_MEASURED"),
                ("Target version ID", snapshot.target_version_id),
                ("Target version name", snapshot.target_version_name),
                ("Target config SHA-256", snapshot.target_config_sha256),
                ("Target build", snapshot.target_build_sha or "NOT_MEASURED"),
                ("Target image", snapshot.target_image_digest or "NOT_MEASURED"),
                ("Target model", snapshot.target_model_name or "NOT_MEASURED"),
                ("Target prompt", snapshot.target_prompt_version or "NOT_MEASURED"),
                ("Target data", snapshot.target_data_version or "NOT_MEASURED"),
                ("Target tools", snapshot.target_tool_version or "NOT_MEASURED"),
                ("Random seed", snapshot.random_seed or "NOT_MEASURED"),
                ("Endpoint fingerprint", snapshot.endpoint_fingerprint or "NOT_MEASURED"),
                ("Target evidence level", snapshot.target_evidence_level),
                ("Rule engine", snapshot.rule_engine_version),
                ("Judge enabled", str(snapshot.judge_enabled).lower()),
                ("Judge provider", snapshot.judge_provider or "NOT_MEASURED"),
                ("Judge model", snapshot.judge_model or "NOT_MEASURED"),
                ("Judge prompt version", snapshot.judge_prompt_version or "NOT_MEASURED"),
                ("Judge prompt SHA-256", snapshot.judge_prompt_sha256 or "NOT_MEASURED"),
                (
                    "Judge evaluator fingerprint",
                    snapshot.judge_evaluator_fingerprint or "NOT_MEASURED",
                ),
                ("AgentProof code", snapshot.agentproof_code_sha),
                ("AgentProof image", snapshot.agentproof_image_digest),
                ("Run budget metric", snapshot.budget_metric),
                (
                    "Run limits",
                    json.dumps(snapshot.limits, ensure_ascii=False, sort_keys=True),
                ),
                ("Run created at", snapshot.run_created_at.isoformat()),
            )
        )
        return f"<h3>{html.escape(title)}</h3><table><tbody>{rows}</tbody></table>"

    snapshot_tables = snapshot_table("Candidate Run snapshot", safe.version_snapshot)
    baseline_snapshot = getattr(safe, "baseline_version_snapshot", None)
    if baseline_snapshot is not None:
        snapshot_tables += snapshot_table("Baseline Run snapshot", baseline_snapshot)

    def statistics_rows(
        run_label: str,
        statistics: ReportRunStatistics,
        baseline: ReportRunStatistics | None,
    ) -> str:
        rows: list[str] = []
        for population_name, population, baseline_population in (
            (
                "all",
                statistics.all_cases,
                baseline.all_cases if baseline is not None else None,
            ),
            (
                "successful",
                statistics.successful_cases,
                baseline.successful_cases if baseline is not None else None,
            ),
        ):
            for metric_name, distribution, baseline_distribution in (
                (
                    "latency",
                    population.latency_ms,
                    baseline_population.latency_ms if baseline_population else None,
                ),
                (
                    "total tokens",
                    population.total_tokens,
                    baseline_population.total_tokens if baseline_population else None,
                ),
                (
                    "cost",
                    population.cost_units,
                    baseline_population.cost_units if baseline_population else None,
                ),
            ):
                rows.append(
                    "<tr>"
                    f"<td>{html.escape(run_label)}</td>"
                    f"<td>{html.escape(population_name)} ({population.case_count} cases)</td>"
                    f"<td>{html.escape(metric_name)}</td>"
                    f"<td>{html.escape(_fmt_distribution(distribution))}</td>"
                    f"<td>{html.escape(_fmt_change(distribution, baseline_distribution))}</td>"
                    "</tr>"
                )
        return "".join(rows)

    resource_rows = ""
    if safe.resource_statistics.baseline is not None:
        resource_rows += statistics_rows(
            "baseline",
            safe.resource_statistics.baseline,
            None,
        )
    resource_rows += statistics_rows(
        "candidate",
        safe.resource_statistics.candidate,
        safe.resource_statistics.baseline,
    )
    methodology_json = json.dumps(
        safe.methodology,
        ensure_ascii=False,
        sort_keys=True,
        indent=2,
    )
    scope_rows = key_value_rows(
        (
            ("Project ID", safe.scope.project_id),
            ("Run ID", safe.scope.run_id),
            ("Target version", safe.scope.target_version),
            ("Baseline version", safe.scope.baseline_version or "NOT_MEASURED"),
            ("Golden Set version", safe.scope.golden_set_version),
            ("Valid cases", safe.scope.valid_cases),
            ("Invalid cases", safe.scope.invalid_cases),
            ("Inconclusive cases", safe.scope.inconclusive_cases),
        )
    )
    outcome_rows = key_value_rows(
        (
            ("Total cases", safe.metrics.total_cases),
            ("Passed", safe.metrics.passed_cases),
            ("Failed", safe.metrics.failed_cases),
            ("Target errors", safe.metrics.target_error_cases),
            ("Target timeouts", safe.metrics.target_timeout_cases),
            ("Evaluator errors", safe.metrics.evaluator_error_cases),
            ("Ambiguous deliveries", safe.metrics.ambiguous_delivery_cases),
            ("Skipped", safe.metrics.skipped_cases),
            ("Cancelled", safe.metrics.cancelled_cases),
        )
    )
    rate_rows = key_value_rows(
        (
            ("Strict pass rate", _fmt_rate(safe.metrics.overall_pass_rate)),
            ("Critical pass rate", _fmt_rate(safe.metrics.critical_case_pass_rate)),
            ("Infrastructure error rate", _fmt_rate(safe.metrics.infra_error_rate)),
        )
    )
    risk_rows = key_value_rows(
        (
            ("Confirmed Critical failures", safe.risk_summary.confirmed_critical_failures),
            (
                "Critical regressions",
                safe.risk_summary.critical_regressions
                if safe.risk_summary.critical_regressions is not None
                else "NOT_MEASURED",
            ),
            (
                "Unresolved human disagreements",
                safe.risk_summary.unresolved_human_disagreements,
            ),
        )
    )
    calibration_rows = key_value_rows(
        (
            ("Status", safe.judge_calibration.status),
            ("Human-labelled cases", safe.judge_calibration.labelled_cases),
            ("Agreement", calibration_rate),
            (
                "Reliability sufficient",
                str(safe.judge_calibration.reliability_sufficient).lower(),
            ),
        )
    )
    source = f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<meta http-equiv="Content-Security-Policy" content="default-src 'none'; style-src 'unsafe-inline'; img-src data:">
<title>AgentProof report {html.escape(safe.scope.run_id)}</title>
<style>body{{font:16px/1.5 system-ui,sans-serif;max-width:1080px;margin:2rem auto;padding:0 1rem;color:#18202a}}.decision{{font-size:2rem;font-weight:700}}code{{background:#eef2f6;padding:.15rem .35rem}}table{{border-collapse:collapse;width:100%;margin-bottom:1.5rem}}th,td{{border:1px solid #ccd4dd;padding:.5rem;text-align:left}}.note{{background:#fff7d6;padding:1rem;border-left:4px solid #d4a000}}</style>
</head><body><main>
<h1>AgentProof acceptance report</h1>
<p class="decision">Decision: {html.escape(safe.decision.value)}</p>
<p>Confidence: {html.escape(safe.confidence)} | Run: <code>{html.escape(safe.scope.run_id)}</code></p>
<p>Report contract: <code>{html.escape(safe.report_version)}</code></p>
<h2>Why this decision</h2><ul>{reasons}</ul>
<h2>Measured scope</h2>
<table><tbody>{scope_rows}</tbody></table>
<h2>Raw outcome counts</h2><table><tbody>{outcome_rows}</tbody></table>
<h2>Measured rates</h2><table><tbody>{rate_rows}</tbody></table>
<h2>Risk summary</h2><table><tbody>{risk_rows}</tbody></table>
<h3>Diagnosis reason counts</h3>
<table><thead><tr><th>Reason</th><th>Count</th></tr></thead><tbody>{diagnosis_rows}</tbody></table>
<h3>Representative failures</h3>
<table><thead><tr><th>Stable key</th><th>Outcome</th><th>Severity</th><th>Reason</th><th>Owner</th><th>Recommendations</th></tr></thead><tbody>{representative_failure_rows}</tbody></table>
<h2>Capability and evaluation-dimension results</h2>
{breakdowns('Capability pass rates', safe.metrics.capability_pass_rates)}
{breakdowns('Judge criterion pass rates', safe.metrics.dimension_pass_rates)}
<h2>Baseline comparison</h2>
<p>Strictly comparable: <strong>{str(safe.paired_changes.strictly_comparable).lower()}</strong></p>
<h3>Raw pair counts</h3>
<table><thead><tr><th>Transition</th><th>Count</th></tr></thead><tbody>{raw_pair_rows}</tbody></table>
{pairs('Regressed', safe.paired_changes.regressed)}
{pairs('Fixed', safe.paired_changes.fixed)}
{pairs('Persistently failed', safe.paired_changes.persistently_failed)}
{pairs('Newly passed', safe.paired_changes.newly_passed)}
{pairs('Pass to pass', safe.paired_changes.pass_to_pass)}
{pairs('Non-binary', safe.paired_changes.non_binary)}
{string_items('Baseline-only stable keys', safe.paired_changes.baseline_only)}
{string_items('Candidate-only stable keys', safe.paired_changes.candidate_only)}
{string_items('Comparability issues', safe.paired_changes.comparability_issues)}
<h2>Latency, token, and cost distributions</h2>
<p>All and successful populations use nearest-rank P50/P95. Missing telemetry remains NOT_MEASURED.</p>
<table><thead><tr><th>Run</th><th>Population</th><th>Metric</th><th>Distribution</th><th>Change vs baseline</th></tr></thead><tbody>{resource_rows}</tbody></table>
<h2>Judge calibration</h2>
<table><tbody>{calibration_rows}</tbody></table>
<p class="note">{html.escape(safe.judge_calibration.methodology_note)}</p>
<h2>Frozen version snapshots</h2>{snapshot_tables}
<h3>Artifact and evidence hashes</h3>
<table><thead><tr><th>Name</th><th>SHA-256</th></tr></thead><tbody>{artifact_hash_rows}</tbody></table>
<h3>Methodology and provenance</h3><pre>{html.escape(methodology_json)}</pre>
<h2>Limitations</h2><ul>{limitations or '<li>None recorded.</li>'}</ul>
</main></body></html>"""
    return source.encode("utf-8")


def _csv_safe_cell(value: object) -> object:
    """Neutralize strings that spreadsheet applications can execute as formulae."""

    if not isinstance(value, str) or not value:
        return value
    formula_probe = value.lstrip(" \t\r\n\ufeff")
    if value[0] in "\t\r\n" or formula_probe.startswith(("=", "+", "-", "@")):
        return f"'{value}"
    return value


def report_csv_bytes(report: ReportDocument) -> bytes:
    """Render a spreadsheet-safe, UTF-8 report surface."""

    safe = ReportDocument.model_validate(_redacted_report_payload(report))
    stream = io.StringIO(newline="")
    writer = csv.writer(stream, lineterminator="\n")
    column_count = 8

    def write_row(values: list[object]) -> None:
        if len(values) > column_count:
            raise ValueError("report CSV row exceeds the declared column count")
        padded = [*values, *([""] * (column_count - len(values)))]
        writer.writerow([_csv_safe_cell(value) for value in padded])

    write_row(
        [
            "category",
            "stable_key",
            "baseline_outcome",
            "candidate_outcome",
            "severity",
            "detail",
            "owner",
            "recommendations",
        ]
    )
    categories = (
        ("REGRESSED", safe.paired_changes.regressed),
        ("FIXED", safe.paired_changes.fixed),
        ("PERSISTENTLY_FAILED", safe.paired_changes.persistently_failed),
        ("NEWLY_PASSED", safe.paired_changes.newly_passed),
        ("PASS_TO_PASS", safe.paired_changes.pass_to_pass),
        ("NON_BINARY", safe.paired_changes.non_binary),
    )
    for category, items in categories:
        for item in items:
            write_row(
                [
                    category,
                    item.stable_key,
                    item.baseline_outcome,
                    item.candidate_outcome,
                    item.severity,
                ]
            )
    for category, stable_keys in (
        ("BASELINE_ONLY", safe.paired_changes.baseline_only),
        ("CANDIDATE_ONLY", safe.paired_changes.candidate_only),
    ):
        for stable_key in stable_keys:
            write_row([category, stable_key])
    for issue in safe.paired_changes.comparability_issues:
        write_row(["COMPARABILITY_ISSUE", "", "", "", "", issue])
    write_row(
        [
            "COMPARABILITY",
            "strictly_comparable",
            "",
            str(safe.paired_changes.strictly_comparable).lower(),
        ]
    )
    for name, value in (
        ("project_id", safe.scope.project_id),
        ("run_id", safe.scope.run_id),
        ("target_version", safe.scope.target_version),
        ("baseline_version", safe.scope.baseline_version or "NOT_MEASURED"),
        ("golden_set_version", safe.scope.golden_set_version),
        ("valid_cases", safe.scope.valid_cases),
        ("invalid_cases", safe.scope.invalid_cases),
        ("inconclusive_cases", safe.scope.inconclusive_cases),
    ):
        write_row(["SCOPE", name, "", value])
    for name, count in (
        ("total", safe.metrics.total_cases),
        ("passed", safe.metrics.passed_cases),
        ("failed", safe.metrics.failed_cases),
        ("target_error", safe.metrics.target_error_cases),
        ("target_timeout", safe.metrics.target_timeout_cases),
        ("evaluator_error", safe.metrics.evaluator_error_cases),
        ("ambiguous_delivery", safe.metrics.ambiguous_delivery_cases),
        ("skipped", safe.metrics.skipped_cases),
        ("cancelled", safe.metrics.cancelled_cases),
    ):
        write_row(["OUTCOME_COUNT", name, "", count])
    for name, rate in (
        ("overall_pass_rate", safe.metrics.overall_pass_rate),
        ("critical_case_pass_rate", safe.metrics.critical_case_pass_rate),
        ("infra_error_rate", safe.metrics.infra_error_rate),
    ):
        write_row(["RATE", name, "", _fmt_rate(rate), ""])
    for category, items in (
        ("CAPABILITY_RATE", safe.metrics.capability_pass_rates),
        ("DIMENSION_RATE", safe.metrics.dimension_pass_rates),
    ):
        for item in items:
            write_row(
                [
                    category,
                    item.stable_id,
                    item.name,
                    _fmt_rate(item.pass_rate),
                    f"assigned={item.assigned_cases}; unresolved={item.unresolved_cases}",
                ]
            )
    for name, count in sorted(safe.paired_changes.raw_pair_counts.items()):
        write_row(["RAW_PAIR_COUNT", name, "", count, ""])
    for name, value in (
        ("confirmed_critical_failures", safe.risk_summary.confirmed_critical_failures),
        (
            "critical_regressions",
            safe.risk_summary.critical_regressions
            if safe.risk_summary.critical_regressions is not None
            else "NOT_MEASURED",
        ),
        (
            "unresolved_human_disagreements",
            safe.risk_summary.unresolved_human_disagreements,
        ),
    ):
        write_row(["RISK_COUNT", name, "", value])
    for name, count in sorted(safe.risk_summary.diagnosis_reason_counts.items()):
        write_row(["DIAGNOSIS_REASON_COUNT", name, "", count])
    for failure in safe.risk_summary.representative_failures:
        write_row(
            [
                "REPRESENTATIVE_FAILURE",
                failure.stable_key,
                "",
                failure.outcome,
                failure.severity,
                failure.reason,
                failure.owner,
                "; ".join(failure.recommendations),
            ]
        )
    for name, value in (
        ("status", safe.judge_calibration.status),
        ("labelled_cases", safe.judge_calibration.labelled_cases),
        (
            "agreement",
            _fmt_rate(safe.judge_calibration.agreement)
            if safe.judge_calibration.agreement is not None
            else "NOT_MEASURED",
        ),
        ("reliability_sufficient", safe.judge_calibration.reliability_sufficient),
    ):
        write_row(["JUDGE_CALIBRATION", name, "", value])

    def write_run_statistics(label: str, statistics: ReportRunStatistics) -> None:
        for population_name, population in (
            ("all", statistics.all_cases),
            ("successful", statistics.successful_cases),
        ):
            for metric_name, distribution in (
                ("latency", population.latency_ms),
                ("total_tokens", population.total_tokens),
                ("cost", population.cost_units),
            ):
                write_row(
                    [
                        "RESOURCE_DISTRIBUTION",
                        f"{label}.{population_name}.{metric_name}",
                        "",
                        _fmt_distribution(distribution),
                        "",
                    ]
                )

    if safe.resource_statistics.baseline is not None:
        write_run_statistics("baseline", safe.resource_statistics.baseline)
    write_run_statistics("candidate", safe.resource_statistics.candidate)
    write_row(
        [
            "SNAPSHOT",
            "candidate_run_snapshot_sha256",
            "",
            safe.version_snapshot.frozen_snapshot_sha256,
            "",
        ]
    )
    baseline_snapshot = getattr(safe, "baseline_version_snapshot", None)
    if baseline_snapshot is not None:
        write_row(
            [
                "SNAPSHOT",
                "baseline_run_snapshot_sha256",
                "",
                baseline_snapshot.frozen_snapshot_sha256,
            ]
        )
    for name, digest in sorted(safe.artifact_hashes.items()):
        write_row(["ARTIFACT_HASH", name, "", digest, ""])
    for limitation in safe.limitations:
        write_row(["DISCLOSURE", "", "", limitation, ""])
    return stream.getvalue().encode("utf-8")


__all__ = [
    "JudgeCalibration",
    "JudgeCalibrationV01",
    "ReportBreakdown",
    "ReportDistribution",
    "ReportDocument",
    "ReportDocumentLike",
    "ReportDocumentV01",
    "ReportMetrics",
    "ReportMetricsV01",
    "ReportPair",
    "ReportPairedChanges",
    "ReportPopulationStatistics",
    "ReportRate",
    "ReportRateV01",
    "ReportRepresentativeFailure",
    "ReportResourceStatistics",
    "ReportRiskSummary",
    "ReportRiskSummaryV01",
    "ReportRunStatistics",
    "ReportScope",
    "ReportVersionSnapshot",
    "report_checksum",
    "report_checksum_v01",
    "report_csv_bytes",
    "report_html_bytes",
    "report_json_bytes",
    "report_json_bytes_v01",
]
