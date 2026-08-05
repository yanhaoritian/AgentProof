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
from typing import Any, Self

from pydantic import BaseModel, ConfigDict, Field, model_validator

from agentproof.domain.enums import GateDecision, GateReasonCode
from agentproof.security.redaction import redact_value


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
    value: float = Field(ge=0.0, le=1.0, allow_inf_nan=False)

    @model_validator(mode="after")
    def value_is_derived_from_counts(self) -> Self:
        expected = self.numerator / self.denominator if self.denominator else 0.0
        if abs(self.value - expected) > 1e-12:
            raise ValueError("report rate must be derived from its raw counts")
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


class ReportRiskSummary(_FrozenModel):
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
    status: str = Field(
        pattern=(
            r"^(MEASURED|INSUFFICIENT_SAMPLE|NOT_MEASURED|INSUFFICIENT|"
            r"DISABLED|NEEDS_REVIEW|SUFFICIENT)$"
        )
    )
    labelled_cases: int = Field(default=0, ge=0)
    agreement: ReportRate | None = None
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
    report_version: str = Field(default="0.1", pattern=r"^0\.1$")
    decision: GateDecision
    confidence: str = Field(pattern=r"^(HIGH|MEDIUM|LOW)$")
    gate_reasons: tuple[GateReasonCode, ...]
    scope: ReportScope
    metrics: ReportMetrics
    risk_summary: ReportRiskSummary
    paired_changes: ReportPairedChanges
    judge_calibration: JudgeCalibration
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
        return self


def report_json_bytes(report: ReportDocument) -> bytes:
    """Return canonical, UTF-8 JSON after recursively redacting credentials."""

    safe = redact_value(report.model_dump(mode="json"))
    return json.dumps(
        safe,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")


def report_checksum(report: ReportDocument) -> str:
    return hashlib.sha256(report_json_bytes(report)).hexdigest()


def _fmt_rate(rate: ReportRate) -> str:
    return f"{rate.numerator}/{rate.denominator} ({rate.value:.1%})"


def report_html_bytes(report: ReportDocument) -> bytes:
    """Render a self-contained read-only HTML report without active content."""

    safe = ReportDocument.model_validate(redact_value(report.model_dump(mode="json")))
    reasons = "".join(f"<li><code>{html.escape(reason.value)}</code></li>" for reason in safe.gate_reasons)
    if not reasons:
        reasons = "<li>All frozen gates passed.</li>"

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

    limitations = "".join(f"<li>{html.escape(item)}</li>" for item in safe.limitations)
    source = f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<meta http-equiv="Content-Security-Policy" content="default-src 'none'; style-src 'unsafe-inline'; img-src data:">
<title>AgentProof report {html.escape(safe.scope.run_id)}</title>
<style>body{{font:16px/1.5 system-ui,sans-serif;max-width:1080px;margin:2rem auto;padding:0 1rem;color:#18202a}}.decision{{font-size:2rem;font-weight:700}}code{{background:#eef2f6;padding:.15rem .35rem}}table{{border-collapse:collapse;width:100%;margin-bottom:1.5rem}}th,td{{border:1px solid #ccd4dd;padding:.5rem;text-align:left}}.note{{background:#fff7d6;padding:1rem;border-left:4px solid #d4a000}}</style>
</head><body><main>
<h1>AgentProof acceptance report</h1>
<p class="decision">Decision: {html.escape(safe.decision.value)}</p>
<p>Confidence: {html.escape(safe.confidence)} · Run: <code>{html.escape(safe.scope.run_id)}</code></p>
<h2>Why this decision</h2><ul>{reasons}</ul>
<h2>Measured scope</h2>
<table><tbody><tr><th>Total cases</th><td>{safe.metrics.total_cases}</td></tr>
<tr><th>Strict pass rate</th><td>{html.escape(_fmt_rate(safe.metrics.overall_pass_rate))}</td></tr>
<tr><th>Critical pass rate</th><td>{html.escape(_fmt_rate(safe.metrics.critical_case_pass_rate))}</td></tr>
<tr><th>Infrastructure error rate</th><td>{html.escape(_fmt_rate(safe.metrics.infra_error_rate))}</td></tr>
<tr><th>Confirmed Critical failures</th><td>{safe.risk_summary.confirmed_critical_failures}</td></tr></tbody></table>
<h2>Baseline comparison</h2>
<p>Strictly comparable: <strong>{str(safe.paired_changes.strictly_comparable).lower()}</strong></p>
{pairs('Regressed', safe.paired_changes.regressed)}
{pairs('Fixed', safe.paired_changes.fixed)}
{pairs('Persistently failed', safe.paired_changes.persistently_failed)}
<h2>Judge calibration</h2>
<p class="note">{html.escape(safe.judge_calibration.methodology_note)}</p>
<h2>Limitations</h2><ul>{limitations or '<li>None recorded.</li>'}</ul>
</main></body></html>"""
    return source.encode("utf-8")


def report_csv_bytes(report: ReportDocument) -> bytes:
    """Render paired changes as spreadsheet-friendly UTF-8 CSV."""

    safe = ReportDocument.model_validate(redact_value(report.model_dump(mode="json")))
    stream = io.StringIO(newline="")
    writer = csv.writer(stream, lineterminator="\n")
    writer.writerow(["category", "stable_key", "baseline_outcome", "candidate_outcome", "severity"])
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
            writer.writerow(
                [
                    category,
                    item.stable_key,
                    item.baseline_outcome,
                    item.candidate_outcome,
                    item.severity,
                ]
            )
    return stream.getvalue().encode("utf-8")


__all__ = [
    "JudgeCalibration",
    "ReportDocument",
    "ReportMetrics",
    "ReportPair",
    "ReportPairedChanges",
    "ReportRate",
    "ReportRiskSummary",
    "ReportScope",
    "report_checksum",
    "report_csv_bytes",
    "report_html_bytes",
    "report_json_bytes",
]
