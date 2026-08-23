from __future__ import annotations

import copy
import math
import re
import uuid
from collections import Counter
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from functools import lru_cache
from hmac import compare_digest
from typing import Any, Literal

from sqlalchemy import select
from sqlalchemy.orm import Session, aliased

from agentproof.application.report_access import (
    ReportAccessError,
    load_report_download,
    load_report_document_by_run,
)
from agentproof.application.judge_calibration import (
    FrozenCalibrationError,
    validate_frozen_calibration,
)
from agentproof.domain.checksums import (
    canonical_sha256,
    case_contract_checksum,
    case_snapshot,
    golden_set_checksum,
    spec_content_checksum,
)
from agentproof.domain.demo_provenance import BundledDemoProvenance
from agentproof.domain.enums import (
    CheckerResultStatus,
    HumanReviewDecision,
    JudgeVerdict,
)
from agentproof.domain.gate_policy import GatePolicy
from agentproof.infrastructure.artifacts import LocalArtifactStore
from agentproof.infrastructure.audit import append_audit
from agentproof.infrastructure.db.models import (
    Artifact,
    AuditLog,
    Capability,
    CaseExecution,
    CheckerResult,
    Comparison,
    Diagnosis,
    EvaluationRun,
    GoldenSetVersion,
    HumanReview,
    JudgeResult,
    Project,
    Report,
    RubricVersion,
    SampleReportPublication,
    SpecVersion,
    Target,
    TargetVersion,
    TestCase,
    TestCaseCapability,
)
from agentproof.security.identifiers import (
    OpaqueIdentifierError,
    validate_opaque_identifier,
)
from agentproof.seed_demo import load_fixture
from agentproof.services.aggregation import (
    AutomaticFailureBasis,
    GateAggregationInput,
    GateAggregationResult,
    GateCaseFact,
    HumanEffectiveVerdict,
    aggregate_gate,
)
from agentproof.services.comparison import (
    ComparisonCase,
    ComparisonResult,
    ComparisonSnapshot,
    EvaluationOutcome,
    compare_snapshots,
)
from agentproof.services.metrics import wilson_95_interval
from agentproof.services.reporting import (
    JudgeCalibration,
    ReportBreakdown,
    ReportDistribution,
    ReportDocument,
    ReportPairedChanges,
    ReportPair,
    ReportPopulationStatistics,
    ReportRate,
    ReportRepresentativeFailure,
    ReportResourceStatistics,
    ReportRiskSummary,
    ReportRunStatistics,
    ReportVersionSnapshot,
)


SAMPLE_PUBLICATION_SCHEMA = "agentproof.sample-report-publication.v1"
BUILTIN_DEMO_TARGET_NAME = "SupportDesk Demo"
BUILTIN_DEMO_TARGET_VERSION_NAME = "supportdesk-demo-v1"
BUILTIN_FAULTY_TARGET_NAME = "demo_agent_faulty"
BUILTIN_FAULTY_TARGET_VERSION_NAME = "demo_agent_faulty-v1"
BUILTIN_DEMO_CASE_REPETITIONS = 4
BUILTIN_DEMO_CASE_COUNT = 40
BUILTIN_EXPANDED_GOLDEN_VERSION = "supportdesk-demo-expanded-v1"
BUILTIN_BASE_GOLDEN_NAME = "supportdesk-golden-v1-draft"
BUILTIN_COMPARISON_VERSION = "stable-key-v1"
_SHA256 = re.compile(r"^[0-9a-f]{64}$")
_HUMAN_RESOLVABLE_OUTCOMES = frozenset(
    {"PASS", "FAIL", "EVALUATOR_ERROR", "INCONCLUSIVE_TRACE"}
)
_EXPECTED_VALIDATION: dict[str, Any] = {
    "schema_version": "agentproof.target-validation.v1",
    "connectivity": "LOCAL",
    "response_contract": "VALID",
    "trace_available": True,
    "read_only_or_mock": True,
    "missing_fields": [],
}


class SampleReportPublicationError(ValueError):
    """The selected report is not the trusted bundled synthetic comparison."""


@dataclass(frozen=True, slots=True)
class SampleReportHtml:
    report_id: uuid.UUID
    content: bytes


@dataclass(frozen=True, slots=True)
class ReusableBundledDemoRecipe:
    """Strictly verified IDs that may seed a local convenience comparison."""

    project_id: uuid.UUID
    publication_id: uuid.UUID
    publication_manifest_sha256: str
    golden_set_version_id: uuid.UUID
    golden_set_checksum: str
    faulty_target_version_id: uuid.UUID
    good_target_version_id: uuid.UUID
    source_fixture_sha256: str


@dataclass(frozen=True, slots=True)
class _BuiltinContract:
    fixture_sha256: str
    project_name: str
    fixture: dict[str, Any]
    good_config: dict[str, Any]
    faulty_config: dict[str, Any]
    faulty_endpoint_fingerprint: str


@dataclass(frozen=True, slots=True)
class _GoldenProvenance:
    fixture_schema_version: str
    spec_checksum: str
    rubric_checksum: str
    base_golden_id: uuid.UUID
    base_golden_checksum: str
    case_count: int
    case_stable_keys: tuple[str, ...]
    case_contract_sha256: dict[str, str]
    fixture_hashes: dict[str, dict[str, Any]]
    cases_sha256: str


@dataclass(frozen=True, slots=True)
class _ReportChain:
    report: Report
    comparison: Comparison
    candidate: EvaluationRun
    baseline: EvaluationRun
    project: Project
    golden: GoldenSetVersion
    candidate_target_version: TargetVersion
    candidate_target: Target
    baseline_target_version: TargetVersion
    baseline_target: Target
    json_artifact: Artifact
    html_artifact: Artifact
    csv_artifact: Artifact


@lru_cache
def _builtin_contract() -> _BuiltinContract:
    fixture = load_fixture()
    metadata = dict(fixture["target_metadata"])
    fault_flags = list(fixture["fixture_bundle"]["fault_flags"])
    fixture_sha256 = canonical_sha256(fixture)
    good_config = {
        "adapter_type": "DEMO",
        "variant": "good",
        "fault_flags": [],
        "target_key": metadata["target_key"],
        "environment": metadata["environment"],
        "network_access": metadata["network_access"],
        "credentials_required": False,
        "contains_real_user_data": False,
    }
    faulty_config = {
        "adapter_type": "DEMO",
        "variant": "faulty",
        "fault_flags": fault_flags,
        "environment": "bundled-test-only",
        "network_access": "disabled",
        "credentials_required": False,
        "contains_real_user_data": False,
    }
    return _BuiltinContract(
        fixture_sha256=fixture_sha256,
        project_name=f"SupportDesk Demo v0.1 {fixture_sha256[:12]}",
        fixture=fixture,
        good_config=good_config,
        faulty_config=faulty_config,
        faulty_endpoint_fingerprint=canonical_sha256(
            {
                "target": BUILTIN_FAULTY_TARGET_NAME,
                "fault_flags": fault_flags,
                "schema_version": "agentproof.demo-target.v1",
            }
        ),
    )


def is_builtin_supportdesk_target_identity(
    *,
    variant: Literal["good", "faulty"],
    target_name: str,
    target_adapter_type: str,
    target_version_name: str,
    target_version_no: int,
    target_version_state: str,
    target_config: object,
    target_build_sha: str | None,
    target_secret_ref: str | None,
    endpoint_fingerprint: str | None,
    last_validation: object,
    validated_at: datetime | None,
) -> bool:
    """Match the exact immutable identity emitted by ``seed_demo``.

    Exact dictionary equality is intentional: user-created versions with extra
    or omitted metadata must not inherit the trusted built-in identity.
    """

    contract = _builtin_contract()
    expected = (
        (
            BUILTIN_DEMO_TARGET_NAME,
            BUILTIN_DEMO_TARGET_VERSION_NAME,
            contract.good_config,
            None,
        )
        if variant == "good"
        else (
            BUILTIN_FAULTY_TARGET_NAME,
            BUILTIN_FAULTY_TARGET_VERSION_NAME,
            contract.faulty_config,
            contract.faulty_endpoint_fingerprint,
        )
    )
    expected_target, expected_version, expected_config, expected_fingerprint = expected
    return (
        target_name == expected_target
        and target_adapter_type == "DEMO"
        and target_version_name == expected_version
        and target_version_no == 1
        and target_version_state == "READY"
        and isinstance(target_config, dict)
        and target_config == expected_config
        and target_build_sha is None
        and target_secret_ref is None
        and endpoint_fingerprint == expected_fingerprint
        and isinstance(last_validation, dict)
        and last_validation == _EXPECTED_VALIDATION
        and isinstance(validated_at, datetime)
        and validated_at.tzinfo is not None
        and validated_at.utcoffset() is not None
    )


def _load_report_chain(session: Session, report_id: uuid.UUID) -> _ReportChain | None:
    candidate = aliased(EvaluationRun, name="sample_candidate_run")
    baseline = aliased(EvaluationRun, name="sample_baseline_run")
    candidate_target_version = aliased(TargetVersion, name="sample_candidate_target_version")
    baseline_target_version = aliased(TargetVersion, name="sample_baseline_target_version")
    candidate_target = aliased(Target, name="sample_candidate_target")
    baseline_target = aliased(Target, name="sample_baseline_target")
    json_artifact = aliased(Artifact, name="sample_json_artifact")
    html_artifact = aliased(Artifact, name="sample_html_artifact")
    csv_artifact = aliased(Artifact, name="sample_csv_artifact")

    row = session.execute(
        select(
            Report,
            Comparison,
            candidate,
            baseline,
            Project,
            GoldenSetVersion,
            candidate_target_version,
            candidate_target,
            baseline_target_version,
            baseline_target,
            json_artifact,
            html_artifact,
            csv_artifact,
        )
        .select_from(Report)
        .join(candidate, candidate.id == Report.run_id)
        .join(Comparison, Comparison.id == Report.comparison_id)
        .join(baseline, baseline.id == candidate.baseline_run_id)
        .join(Project, Project.id == candidate.project_id)
        .join(GoldenSetVersion, GoldenSetVersion.id == candidate.golden_set_version_id)
        .join(
            candidate_target_version,
            candidate_target_version.id == candidate.target_version_id,
        )
        .join(candidate_target, candidate_target.id == candidate_target_version.target_id)
        .join(
            baseline_target_version,
            baseline_target_version.id == baseline.target_version_id,
        )
        .join(baseline_target, baseline_target.id == baseline_target_version.target_id)
        .join(json_artifact, json_artifact.id == Report.json_artifact_id)
        .join(html_artifact, html_artifact.id == Report.html_artifact_id)
        .join(csv_artifact, csv_artifact.id == Report.csv_artifact_id)
        .where(Report.id == report_id)
    ).one_or_none()
    if row is None:
        return None
    return _ReportChain(*row)


def _artifact_manifest(artifact: Artifact) -> dict[str, Any]:
    return {
        "id": str(artifact.id),
        "kind": artifact.kind,
        "sha256": artifact.sha256,
        "size_bytes": artifact.size_bytes,
        "mime_type": artifact.mime_type,
    }


def _execution_rows(
    session: Session,
    run_id: uuid.UUID,
) -> list[tuple[CaseExecution, TestCase]]:
    return list(
        session.execute(
            select(CaseExecution, TestCase)
            .join(TestCase, TestCase.id == CaseExecution.test_case_id)
            .where(CaseExecution.run_id == run_id)
            .order_by(TestCase.stable_key)
        )
    )


def _comparison_cases(
    rows: Sequence[tuple[CaseExecution, TestCase]],
) -> tuple[ComparisonCase, ...]:
    cases: list[ComparisonCase] = []
    for execution, case in rows:
        if execution.outcome is None:
            raise SampleReportPublicationError(
                "sample Comparison contains a non-terminal CaseExecution"
            )
        usage = dict(execution.usage)
        raw_cost = usage.get("cost_units")
        cost = (
            float(raw_cost)
            if isinstance(raw_cost, (int, float)) and raw_cost >= 0
            else None
        )
        try:
            cases.append(
                ComparisonCase(
                    stable_key=case.stable_key,
                    outcome=EvaluationOutcome(execution.outcome),
                    severity=case.severity,
                    latency_ms=execution.latency_ms,
                    cost_units=cost,
                )
            )
        except ValueError as exc:
            raise SampleReportPublicationError(
                "sample Comparison execution facts are invalid"
            ) from exc
    return tuple(cases)


def _comparison_hashes(
    baseline: EvaluationRun,
    candidate: EvaluationRun,
    *,
    expected_stable_keys: tuple[str, ...],
) -> tuple[dict[str, str], dict[str, str]]:
    baseline_snapshot = dict(baseline.frozen_snapshot)
    candidate_snapshot = dict(candidate.frozen_snapshot)
    baseline_contracts = baseline_snapshot.get("case_contract_sha256")
    candidate_contracts = candidate_snapshot.get("case_contract_sha256")
    baseline_fixtures = baseline_snapshot.get("fixture_hashes")
    candidate_fixtures = candidate_snapshot.get("fixture_hashes")
    baseline_harness = baseline_snapshot.get("harness_comparability")
    candidate_harness = candidate_snapshot.get("harness_comparability")
    if not all(
        isinstance(value, Mapping)
        for value in (
            baseline_contracts,
            candidate_contracts,
            baseline_fixtures,
            candidate_fixtures,
            baseline_harness,
            candidate_harness,
        )
    ):
        raise SampleReportPublicationError(
            "sample Run snapshots lack frozen comparison mappings"
        )
    assert isinstance(baseline_contracts, Mapping)
    assert isinstance(candidate_contracts, Mapping)
    assert isinstance(baseline_fixtures, Mapping)
    assert isinstance(candidate_fixtures, Mapping)
    assert isinstance(baseline_harness, Mapping)
    assert isinstance(candidate_harness, Mapping)
    shared = tuple(sorted(set(baseline_contracts) & set(candidate_contracts)))
    if shared != expected_stable_keys:
        raise SampleReportPublicationError(
            "sample Comparison stable-key intersection is invalid"
        )

    def frozen_hashes(
        run: EvaluationRun,
        contracts: Mapping[str, Any],
        fixtures: Mapping[str, Any],
        harness: Mapping[str, Any],
    ) -> dict[str, str]:
        return {
            "contract_hash": canonical_sha256(
                {key: contracts[key] for key in shared}
            ),
            "fixture_hash": canonical_sha256(
                {key: fixtures.get(key, {}) for key in shared}
            ),
            "harness_hash": canonical_sha256(dict(harness)),
            "run_snapshot_hash": canonical_sha256(run.frozen_snapshot),
        }

    return (
        frozen_hashes(
            baseline,
            baseline_contracts,
            baseline_fixtures,
            baseline_harness,
        ),
        frozen_hashes(
            candidate,
            candidate_contracts,
            candidate_fixtures,
            candidate_harness,
        ),
    )


def _comparison_categories(result: ComparisonResult) -> dict[str, Any]:
    return {
        "regressed": [item.model_dump(mode="json") for item in result.regressed],
        "fixed": [item.model_dump(mode="json") for item in result.fixed],
        "pass_to_pass": [
            item.model_dump(mode="json") for item in result.pass_to_pass
        ],
        "fail_to_fail": [
            item.model_dump(mode="json") for item in result.fail_to_fail
        ],
        "non_binary_pairs": [
            item.model_dump(mode="json") for item in result.non_binary_pairs
        ],
        "baseline_only": [
            item.model_dump(mode="json") for item in result.baseline_only
        ],
        "candidate_only": [
            item.model_dump(mode="json") for item in result.candidate_only
        ],
        "strict_critical_regressions": result.strict_critical_regressions,
    }


def _report_pair(value: Mapping[str, Any]) -> ReportPair:
    severity = value.get("candidate_severity", value.get("severity", "MEDIUM"))
    return ReportPair(
        stable_key=str(value["stable_key"]),
        baseline_outcome=str(value.get("baseline_outcome", "NOT_PRESENT")),
        candidate_outcome=str(
            value.get("candidate_outcome", value.get("outcome", "UNKNOWN"))
        ),
        severity=str(severity),
    )


def _expected_paired_changes(result: ComparisonResult) -> ReportPairedChanges:
    categories = _comparison_categories(result)
    candidate_only = [dict(item) for item in categories["candidate_only"]]
    return ReportPairedChanges(
        fixed=tuple(_report_pair(item) for item in categories["fixed"]),
        regressed=tuple(_report_pair(item) for item in categories["regressed"]),
        persistently_failed=tuple(
            _report_pair(item) for item in categories["fail_to_fail"]
        ),
        newly_passed=tuple(
            _report_pair(item)
            for item in candidate_only
            if item.get("outcome") == "PASS"
        ),
        pass_to_pass=tuple(
            _report_pair(item) for item in categories["pass_to_pass"]
        ),
        non_binary=tuple(
            _report_pair(item) for item in categories["non_binary_pairs"]
        ),
        baseline_only=tuple(
            str(item["stable_key"]) for item in categories["baseline_only"]
        ),
        candidate_only=tuple(str(item["stable_key"]) for item in candidate_only),
        raw_pair_counts={
            str(key): int(value)
            for key, value in result.counts.model_dump(mode="json").items()
        },
        strictly_comparable=result.strictly_comparable,
        comparability_issues=tuple(
            item.code.value for item in result.comparability_issues
        ),
    )


def _validate_comparison_semantics(
    session: Session,
    chain: _ReportChain,
    provenance: _GoldenProvenance,
) -> ComparisonResult:
    baseline_rows = _execution_rows(session, chain.baseline.id)
    candidate_rows = _execution_rows(session, chain.candidate.id)
    expected_keys = provenance.case_stable_keys
    if (
        len(baseline_rows) != BUILTIN_DEMO_CASE_COUNT
        or len(candidate_rows) != BUILTIN_DEMO_CASE_COUNT
        or tuple(case.stable_key for _, case in baseline_rows) != expected_keys
        or tuple(case.stable_key for _, case in candidate_rows) != expected_keys
    ):
        raise SampleReportPublicationError(
            "sample Comparison must be derived from exactly 80 frozen executions"
        )
    baseline_hashes, candidate_hashes = _comparison_hashes(
        chain.baseline,
        chain.candidate,
        expected_stable_keys=expected_keys,
    )
    try:
        result = compare_snapshots(
            ComparisonSnapshot(
                contract_hash=baseline_hashes["contract_hash"],
                fixture_hash=baseline_hashes["fixture_hash"],
                harness_hash=baseline_hashes["harness_hash"],
                cases=_comparison_cases(baseline_rows),
            ),
            ComparisonSnapshot(
                contract_hash=candidate_hashes["contract_hash"],
                fixture_hash=candidate_hashes["fixture_hash"],
                harness_hash=candidate_hashes["harness_hash"],
                cases=_comparison_cases(candidate_rows),
            ),
        )
    except ValueError as exc:
        raise SampleReportPublicationError(
            "sample Comparison cannot be reproduced from frozen executions"
        ) from exc

    comparison = chain.comparison
    expected_reasons = [
        item.model_dump(mode="json") for item in result.comparability_issues
    ]
    if (
        comparison.comparison_version != BUILTIN_COMPARISON_VERSION
        or comparison.baseline_frozen_hashes != baseline_hashes
        or comparison.candidate_frozen_hashes != candidate_hashes
        or comparison.strictly_comparable is not result.strictly_comparable
        or comparison.comparability_reasons != expected_reasons
        or comparison.paired_case_count != result.counts.intersection
        or comparison.baseline_only_case_count != result.counts.baseline_only
        or comparison.candidate_only_case_count != result.counts.candidate_only
        or comparison.raw_pair_counts != result.counts.model_dump(mode="json")
        or comparison.categories != _comparison_categories(result)
        or comparison.statistics != result.statistics.model_dump(mode="json")
    ):
        raise SampleReportPublicationError(
            "sample Comparison does not match its 80 frozen executions"
        )
    return result


def _latest_reviews_by_operator(
    session: Session,
    run_id: uuid.UUID,
    *,
    cutoff: datetime,
) -> dict[uuid.UUID, tuple[HumanReview, ...]]:
    rows = list(
        session.scalars(
            select(HumanReview)
            .join(CaseExecution, CaseExecution.id == HumanReview.case_execution_id)
            .where(
                CaseExecution.run_id == run_id,
                HumanReview.created_at <= cutoff,
            )
            .order_by(
                HumanReview.case_execution_id,
                HumanReview.reviewed_at,
                HumanReview.created_at,
                HumanReview.id,
            )
        )
    )
    latest: dict[tuple[uuid.UUID, str], HumanReview] = {}
    for row in rows:
        latest[(row.case_execution_id, row.operator_id)] = row
    grouped: dict[uuid.UUID, list[HumanReview]] = {}
    for row in latest.values():
        grouped.setdefault(row.case_execution_id, []).append(row)
    return {
        execution_id: tuple(sorted(values, key=lambda item: item.operator_id))
        for execution_id, values in grouped.items()
    }


def _human_effective_verdict(
    execution: CaseExecution,
    review: HumanReview | None,
) -> HumanEffectiveVerdict | None:
    if review is None:
        return None
    decision = HumanReviewDecision(review.decision)
    if decision is HumanReviewDecision.UNCERTAIN:
        return HumanEffectiveVerdict.INCONCLUSIVE
    if decision is HumanReviewDecision.AGREE:
        if execution.outcome in {"PASS", "FAIL"}:
            return HumanEffectiveVerdict(str(execution.outcome))
        return HumanEffectiveVerdict.INCONCLUSIVE
    if execution.outcome not in _HUMAN_RESOLVABLE_OUTCOMES:
        return None
    return (
        HumanEffectiveVerdict.PASS
        if decision is HumanReviewDecision.OVERRIDE_PASS
        else HumanEffectiveVerdict.FAIL
    )


def _human_consensus(
    execution: CaseExecution,
    reviews: Sequence[HumanReview],
) -> HumanEffectiveVerdict | None:
    if not reviews:
        return None
    verdicts = {
        verdict
        for review in reviews
        if (verdict := _human_effective_verdict(execution, review)) is not None
    }
    if len(verdicts) == 1:
        return next(iter(verdicts))
    return HumanEffectiveVerdict.INCONCLUSIVE


def _automatic_failure_bases(
    session: Session,
    execution_ids: Sequence[uuid.UUID],
    *,
    cutoff: datetime,
) -> dict[uuid.UUID, AutomaticFailureBasis]:
    if not execution_ids:
        return {}
    checker_rows = tuple(
        session.scalars(
            select(CheckerResult).where(
                CheckerResult.case_execution_id.in_(execution_ids),
                CheckerResult.status == CheckerResultStatus.FAIL.value,
                CheckerResult.created_at <= cutoff,
            )
        )
    )
    judge_rows = tuple(
        session.scalars(
            select(JudgeResult).where(
                JudgeResult.case_execution_id.in_(execution_ids),
                JudgeResult.verdict == JudgeVerdict.FAIL.value,
                JudgeResult.created_at <= cutoff,
            )
        )
    )
    if any(row.updated_at > cutoff for row in checker_rows):
        raise SampleReportPublicationError(
            "sample CheckerResult changed after its frozen cutoff"
        )
    if any(row.updated_at > cutoff for row in judge_rows):
        raise SampleReportPublicationError(
            "sample JudgeResult changed after its frozen cutoff"
        )
    rule_failures = {row.case_execution_id for row in checker_rows}
    judge_failures = {row.case_execution_id for row in judge_rows}
    result: dict[uuid.UUID, AutomaticFailureBasis] = {}
    for execution_id in rule_failures | judge_failures:
        if execution_id in rule_failures and execution_id in judge_failures:
            result[execution_id] = AutomaticFailureBasis.MIXED
        elif execution_id in rule_failures:
            result[execution_id] = AutomaticFailureBasis.RULE
        else:
            result[execution_id] = AutomaticFailureBasis.JUDGE
    return result


def _gate_case_facts(
    session: Session,
    run: EvaluationRun,
    *,
    cutoff: datetime,
) -> tuple[GateCaseFact, ...]:
    reviews = _latest_reviews_by_operator(session, run.id, cutoff=cutoff)
    execution_rows = _execution_rows(session, run.id)
    failure_bases = _automatic_failure_bases(
        session,
        [execution.id for execution, _ in execution_rows],
        cutoff=cutoff,
    )
    facts: list[GateCaseFact] = []
    try:
        for execution, case in execution_rows:
            if execution.outcome is None:
                raise SampleReportPublicationError(
                    "sample Gate contains a non-terminal CaseExecution"
                )
            facts.append(
                GateCaseFact(
                    stable_key=case.stable_key,
                    severity=case.severity,
                    automatic_outcome=EvaluationOutcome(execution.outcome),
                    automatic_failure_basis=(
                        failure_bases.get(execution.id)
                        if execution.outcome == "FAIL"
                        else None
                    ),
                    human_effective_verdict=_human_consensus(
                        execution,
                        reviews.get(execution.id, ()),
                    ),
                )
            )
    except ValueError as exc:
        raise SampleReportPublicationError(
            "sample Gate execution or HumanReview facts are invalid"
        ) from exc
    return tuple(facts)


def _frozen_calibration(
    run: EvaluationRun,
) -> tuple[dict[str, Any], Any]:
    judge = dict(run.frozen_snapshot).get("judge")
    if not isinstance(judge, Mapping):
        raise SampleReportPublicationError(
            "sample Run lacks frozen Judge provenance"
        )
    calibration = judge.get("calibration")
    if not isinstance(calibration, Mapping):
        raise SampleReportPublicationError(
            "sample Run lacks frozen Judge calibration"
        )
    try:
        parsed = validate_frozen_calibration(calibration)
    except FrozenCalibrationError as exc:
        raise SampleReportPublicationError(
            "sample Run frozen Judge calibration is invalid"
        ) from exc
    if (
        not isinstance(judge.get("enabled"), bool)
        or parsed.judge_enabled is not judge["enabled"]
        or parsed.evaluator_fingerprint != judge.get("evaluator_fingerprint")
        or parsed.scope_type != "PROJECT"
        or parsed.scope_id != run.project_id
    ):
        raise SampleReportPublicationError(
            "sample Run Judge calibration does not match its frozen Judge"
        )
    return dict(judge), parsed


def _report_rate(value: Any) -> ReportRate:
    numerator = int(value.numerator)
    denominator = int(value.denominator)
    return ReportRate(
        numerator=numerator,
        denominator=denominator,
        status="MEASURED" if denominator else "NOT_MEASURED",
        value=numerator / denominator if denominator else None,
        wilson_95=value.wilson_95,
    )


def _expected_judge_calibration(calibration: Any) -> JudgeCalibration:
    agreement_metric = calibration.metrics.judge_human_agreement
    agreement = _report_rate(agreement_metric) if agreement_metric.denominator else None
    exclusions = calibration.exclusions
    counts = calibration.source_counts
    fingerprint = calibration.evaluator_fingerprint or "disabled"
    kappa = calibration.cohens_kappa
    kappa_text = (
        f"{kappa.value:.6f} on {kappa.sample_count} cases"
        if kappa.value is not None
        else f"unavailable ({kappa.unavailable_reason})"
    )
    provenance_text = (
        "Frozen at Run creation"
        if calibration.snapshot_origin == "CALCULATED"
        else "Legacy-safe default; no live calibration data was consulted"
    )
    note = (
        f"{provenance_text}; "
        f"status={calibration.metrics.status.value}, evaluator={fingerprint}, "
        f"Judge-human agreement={agreement_metric.numerator}/"
        f"{agreement_metric.denominator}, Critical misses="
        f"{calibration.metrics.critical_misses}/"
        f"{calibration.metrics.critical_human_failures}, double-labelled consensus="
        f"{counts.double_labelled_consensus_cases}/10 required, sample-set="
        f"{calibration.sample_set_sha256}, Cohen's Kappa={kappa_text}, exclusions: "
        f"disagreement={len(exclusions.disagreement_case_ids)}, "
        f"uncertain={len(exclusions.uncertain_case_ids)}, "
        f"unlabelled={len(exclusions.unlabeled_case_ids)}, "
        f"no Judge prediction={len(exclusions.no_prediction_case_ids)}."
    )
    return JudgeCalibration(
        status=calibration.metrics.status.value,
        labelled_cases=calibration.metrics.human_labeled_cases,
        agreement=agreement,
        reliability_sufficient=calibration.metrics.reliability_sufficient,
        methodology_note=note,
    )


def _calibration_limitations(calibration: Any) -> tuple[str, ...]:
    status_value = calibration.metrics.status.value
    labelled = calibration.metrics.human_labeled_cases
    limitations: list[str] = []
    if calibration.snapshot_origin == "LEGACY_SAFE_DEFAULT":
        limitations.append(
            "This legacy Run predates calibration snapshots; a deterministic unmeasured "
            "safe default is used without consulting current labels."
        )
    if not calibration.judge_enabled:
        limitations.append(
            "Judge was disabled before this Run; no uncalibrated Judge result can authorize GO."
        )
    elif status_value == "NOT_MEASURED":
        limitations.append(
            "No eligible independent Pass/Fail human labels exist for this evaluator fingerprint."
        )
    elif status_value == "INSUFFICIENT":
        limitations.append(
            f"Judge calibration has {labelled}/40 eligible labels; automatic GO remains disabled."
        )
    elif status_value == "DISABLED":
        limitations.append(
            "Frozen Judge-human agreement is below 70%; automatic Go/No-Go is disabled."
        )
    elif status_value == "NEEDS_REVIEW":
        limitations.append(
            "Frozen Judge-human agreement is between 70% and 85%; the decision requires review."
        )
    if calibration.metrics.critical_misses:
        limitations.append(
            f"Judge missed {calibration.metrics.critical_misses} human-labelled "
            "Critical failure(s)."
        )
    if calibration.source_counts.double_labelled_consensus_cases < 10:
        limitations.append(
            "Fewer than 10 cases have independent, agreeing second labels; "
            "reliability is insufficient."
        )
    if calibration.exclusions.disagreement_case_ids:
        limitations.append(
            f"{len(calibration.exclusions.disagreement_case_ids)} multi-operator disagreement(s) "
            "were explicitly excluded from Judge-human reliability calculations."
        )
    if calibration.cohens_kappa.value is None:
        limitations.append(
            "Cohen's Kappa is unavailable "
            f"({calibration.cohens_kappa.unavailable_reason}); raw unanimous agreement is retained."
        )
    return tuple(limitations)


def _required_synthetic_limitations(
    calibration: Any,
    provenance: BundledDemoProvenance,
) -> tuple[str, ...]:
    return (
        *_calibration_limitations(calibration),
        (
            "P0 covers text RAG and tool agents in Demo, JSONL Replay, or "
            "allowlisted HTTP test environments."
        ),
        "Fully synthetic sample: no production system or real-user data is included.",
        (
            f"Sample construction: {provenance.authored_case_count} authored "
            f"synthetic cases repeated {provenance.repetitions} times to produce "
            f"{provenance.derived_case_count} deterministic executions; the "
            "repetitions are correlated and are not independent samples."
        ),
        (
            "Maintainer fixture review is not Judge-human calibration; "
            "Judge-human calibration is NOT_MEASURED."
        ),
        (
            "The template Judge is a deterministic fixture, not an LLM semantic "
            "Judge, and is not evidence of Judge validity."
        ),
        (
            "External user validation is NOT_MEASURED; this report makes no "
            "production-performance claim."
        ),
        (
            "Wilson 95% intervals are descriptive over the 40 correlated "
            "executions only; the effective authored case set is 10 and the "
            "intervals are not inferential evidence of product reliability."
        ),
    )


def _nonnegative_number(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    numeric = float(value)
    if not math.isfinite(numeric) or numeric < 0:
        return None
    return numeric


def _execution_total_tokens(execution: CaseExecution) -> float | None:
    usage = dict(execution.usage)
    input_tokens = _nonnegative_number(usage.get("input_tokens"))
    output_tokens = _nonnegative_number(usage.get("output_tokens"))
    if input_tokens is None or output_tokens is None:
        return None
    return input_tokens + output_tokens


def _report_distribution(
    values: Sequence[float],
    *,
    unit: str,
) -> ReportDistribution:
    ordered = tuple(sorted(float(value) for value in values))
    if not ordered:
        return ReportDistribution(
            status="NOT_MEASURED",
            unit=unit,  # type: ignore[arg-type]
            sample_count=0,
        )

    def nearest_rank(percentile: float) -> float:
        index = max(0, math.ceil(percentile * len(ordered)) - 1)
        return ordered[index]

    return ReportDistribution(
        status="MEASURED",
        unit=unit,  # type: ignore[arg-type]
        sample_count=len(ordered),
        minimum=ordered[0],
        maximum=ordered[-1],
        total=math.fsum(ordered),
        p50=nearest_rank(0.50),
        p95=nearest_rank(0.95),
    )


def _report_population_statistics(
    executions: Sequence[CaseExecution],
) -> ReportPopulationStatistics:
    latencies = [
        float(execution.latency_ms)
        for execution in executions
        if execution.latency_ms is not None and execution.latency_ms >= 0
    ]
    total_tokens = [
        value
        for execution in executions
        if (value := _execution_total_tokens(execution)) is not None
    ]
    costs = [
        value
        for execution in executions
        if (value := _nonnegative_number(dict(execution.usage).get("cost_units")))
        is not None
    ]
    return ReportPopulationStatistics(
        case_count=len(executions),
        latency_ms=_report_distribution(latencies, unit="milliseconds"),
        total_tokens=_report_distribution(total_tokens, unit="tokens"),
        cost_units=_report_distribution(costs, unit="cost_units"),
    )


def _report_run_statistics(
    session: Session,
    run: EvaluationRun,
    *,
    cutoff: datetime,
) -> ReportRunStatistics:
    executions = tuple(
        session.scalars(
            select(CaseExecution)
            .where(CaseExecution.run_id == run.id)
            .order_by(CaseExecution.id)
        )
    )
    reviews = _latest_reviews_by_operator(session, run.id, cutoff=cutoff)
    successful = tuple(
        execution
        for execution in executions
        if (
            _human_consensus(execution, reviews.get(execution.id, ()))
            is HumanEffectiveVerdict.PASS
            or not reviews.get(execution.id)
            and execution.outcome == "PASS"
        )
    )
    return ReportRunStatistics(
        all_cases=_report_population_statistics(executions),
        successful_cases=_report_population_statistics(successful),
    )


def _report_rate_from_counts(numerator: int, denominator: int) -> ReportRate:
    return ReportRate(
        numerator=numerator,
        denominator=denominator,
        status="MEASURED" if denominator else "NOT_MEASURED",
        value=numerator / denominator if denominator else None,
        wilson_95=wilson_95_interval(numerator, denominator),
    )


def _report_breakdowns(
    session: Session,
    *,
    run: EvaluationRun,
    golden: GoldenSetVersion,
    cutoff: datetime,
) -> tuple[tuple[ReportBreakdown, ...], tuple[ReportBreakdown, ...], dict[str, Any]]:
    executions = tuple(
        session.scalars(
            select(CaseExecution)
            .where(CaseExecution.run_id == run.id)
            .order_by(CaseExecution.id)
        )
    )
    cases = {
        case.id: case
        for case in session.scalars(
            select(TestCase).where(
                TestCase.id.in_([execution.test_case_id for execution in executions])
            )
        )
    }
    reviews = _latest_reviews_by_operator(session, run.id, cutoff=cutoff)

    def effective_outcome(
        execution: CaseExecution,
    ) -> HumanEffectiveVerdict | None:
        human = _human_consensus(execution, reviews.get(execution.id, ()))
        if human is not None:
            return human
        if execution.outcome in {"PASS", "FAIL"}:
            return HumanEffectiveVerdict(str(execution.outcome))
        return None

    capability_names = {
        capability.stable_id: capability.name.strip() or capability.stable_id
        for capability in session.scalars(
            select(Capability)
            .where(Capability.spec_version_id == golden.spec_version_id)
            .order_by(Capability.stable_id)
        )
    }
    capability_assignments: dict[str, list[CaseExecution]] = {}
    for execution in executions:
        case = cases.get(execution.test_case_id)
        if case is None:
            raise SampleReportPublicationError(
                "sample Report breakdown references a missing TestCase"
            )
        for raw_id in case.requirement_ids:
            if isinstance(raw_id, str) and raw_id.strip():
                capability_assignments.setdefault(raw_id.strip(), []).append(execution)

    def capability_entry(
        stable_id: str,
        assigned: Sequence[CaseExecution],
    ) -> ReportBreakdown:
        outcomes = [effective_outcome(execution) for execution in assigned]
        passed = sum(outcome is HumanEffectiveVerdict.PASS for outcome in outcomes)
        failed = sum(outcome is HumanEffectiveVerdict.FAIL for outcome in outcomes)
        measured = passed + failed
        return ReportBreakdown(
            stable_id=stable_id,
            name=capability_names.get(stable_id, stable_id),
            basis="EFFECTIVE_CASE_OUTCOME",
            assigned_cases=len(assigned),
            measured_cases=measured,
            passed_cases=passed,
            failed_cases=failed,
            unresolved_cases=len(assigned) - measured,
            pass_rate=_report_rate_from_counts(passed, measured),
        )

    capability_rates = tuple(
        capability_entry(stable_id, capability_assignments[stable_id])
        for stable_id in sorted(capability_assignments)
    )

    judge_snapshot = dict(run.frozen_snapshot).get("judge")
    evaluator_fingerprint = (
        judge_snapshot.get("evaluator_fingerprint")
        if isinstance(judge_snapshot, Mapping)
        else None
    )
    judge_results: dict[tuple[uuid.UUID, str], JudgeResult] = {}
    if executions and isinstance(evaluator_fingerprint, str):
        judge_results = {
            (result.case_execution_id, result.criterion_id): result
            for result in session.scalars(
                select(JudgeResult).where(
                    JudgeResult.case_execution_id.in_(
                        [execution.id for execution in executions]
                    ),
                    JudgeResult.evaluator_fingerprint == evaluator_fingerprint,
                    JudgeResult.created_at <= cutoff,
                )
            )
        }
    rubric_version = session.get(RubricVersion, golden.rubric_version_id)
    if rubric_version is None:
        raise SampleReportPublicationError(
            "sample Report breakdown RubricVersion is missing"
        )
    try:
        from agentproof.domain.rubric_config import resolve_rubric_dimensions

        dimensions = resolve_rubric_dimensions(dict(rubric_version.config))
    except ValueError as exc:
        raise SampleReportPublicationError(
            f"sample Report breakdown Rubric dimensions are invalid: {exc}"
        ) from exc

    checker_results = {
        (result.case_execution_id, result.checker_key): result
        for result in session.scalars(
            select(CheckerResult).where(
                CheckerResult.case_execution_id.in_(
                    [execution.id for execution in executions]
                ),
                CheckerResult.created_at <= cutoff,
            )
        )
    }
    dimension_observations: dict[
        str,
        dict[uuid.UUID, list[HumanEffectiveVerdict | None]],
    ] = {dimension_id: {} for dimension_id in dimensions}
    mapped_criteria = 0
    unmapped_criteria = 0
    for execution in executions:
        case = cases[execution.test_case_id]
        for raw in case.rubric:
            if not isinstance(raw, Mapping):
                unmapped_criteria += 1
                continue
            kind = raw.get("kind", raw.get("type"))
            criterion_id = raw.get("criterion_id")
            dimension_id = raw.get("dimension_id")
            if (
                not isinstance(kind, str)
                or kind.lower() not in {"semantic", "hard_rule"}
                or not isinstance(criterion_id, str)
                or not criterion_id.strip()
                or not isinstance(dimension_id, str)
                or dimension_id not in dimensions
            ):
                unmapped_criteria += 1
                continue
            observation: HumanEffectiveVerdict | None
            if kind.lower() == "semantic":
                result = judge_results.get((execution.id, criterion_id.strip()))
                if result is not None and result.status == "SUCCEEDED":
                    observation = (
                        HumanEffectiveVerdict.PASS
                        if result.verdict == "pass"
                        else HumanEffectiveVerdict.FAIL
                        if result.verdict == "fail"
                        else None
                    )
                else:
                    observation = None
            else:
                checker_keys = raw.get("checker_keys")
                if (
                    not isinstance(checker_keys, list)
                    or not checker_keys
                    or any(
                        not isinstance(key, str) or not key.strip()
                        for key in checker_keys
                    )
                ):
                    unmapped_criteria += 1
                    continue
                results = [
                    checker_results.get((execution.id, key.strip()))
                    for key in checker_keys
                ]
                statuses = [
                    result.status if result is not None else None
                    for result in results
                ]
                observation = (
                    HumanEffectiveVerdict.FAIL
                    if "FAIL" in statuses
                    else HumanEffectiveVerdict.PASS
                    if statuses and all(status == "PASS" for status in statuses)
                    else None
                )
            dimension_observations[dimension_id].setdefault(
                execution.id,
                [],
            ).append(observation)
            mapped_criteria += 1

    def dimension_entry(stable_id: str) -> ReportBreakdown:
        assigned = dimension_observations[stable_id]
        outcomes = [
            HumanEffectiveVerdict.FAIL
            if HumanEffectiveVerdict.FAIL in observations
            else HumanEffectiveVerdict.PASS
            if observations
            and all(item is HumanEffectiveVerdict.PASS for item in observations)
            else None
            for observations in assigned.values()
        ]
        passed = sum(outcome is HumanEffectiveVerdict.PASS for outcome in outcomes)
        failed = sum(outcome is HumanEffectiveVerdict.FAIL for outcome in outcomes)
        measured = passed + failed
        return ReportBreakdown(
            stable_id=stable_id,
            name=dimensions[stable_id],
            basis="RUBRIC_CRITERIA",
            assigned_cases=len(assigned),
            measured_cases=measured,
            passed_cases=passed,
            failed_cases=failed,
            unresolved_cases=len(assigned) - measured,
            pass_rate=_report_rate_from_counts(passed, measured),
        )

    dimension_rates = tuple(
        dimension_entry(stable_id) for stable_id in sorted(dimensions)
    )
    return (
        capability_rates,
        dimension_rates,
        {
            "declared_dimensions": len(dimensions),
            "mapped_criteria": mapped_criteria,
            "unmapped_criteria": unmapped_criteria,
            "mapping_complete": unmapped_criteria == 0,
        },
    )


def _report_risk_summary(
    session: Session,
    *,
    run: EvaluationRun,
    aggregation: GateAggregationResult,
    cutoff: datetime,
) -> ReportRiskSummary:
    diagnosis_rows = list(
        session.execute(
            select(Diagnosis, CaseExecution, TestCase)
            .join(CaseExecution, CaseExecution.id == Diagnosis.case_execution_id)
            .join(TestCase, TestCase.id == CaseExecution.test_case_id)
            .where(
                CaseExecution.run_id == run.id,
                Diagnosis.created_at <= cutoff,
            )
        )
    )
    diagnoses = [diagnosis for diagnosis, _, _ in diagnosis_rows]
    reason_counts = Counter(item.reason_code for item in diagnoses)
    severity_order = {"CRITICAL": 0, "HIGH": 1, "MEDIUM": 2, "LOW": 3}
    representative_failures = tuple(
        ReportRepresentativeFailure(
            stable_key=case.stable_key,
            outcome=execution.outcome or "UNKNOWN",
            severity=diagnosis.severity,
            reason=f"{diagnosis.reason_code}: {diagnosis.symptom}",
            owner=diagnosis.owner,
            recommendations=tuple(
                item
                for item in diagnosis.recommendations
                if isinstance(item, str) and item.strip() and len(item) <= 1_000
            )[:10],
        )
        for diagnosis, execution, case in sorted(
            diagnosis_rows,
            key=lambda row: (
                severity_order.get(row[0].severity, 99),
                row[2].stable_key,
                row[0].reason_code,
            ),
        )[:5]
    )
    facts = aggregation.gate_facts
    return ReportRiskSummary(
        confirmed_critical_failures=facts.confirmed_critical_failures,
        critical_regressions=(
            facts.critical_regressions
            if aggregation.comparison_strictly_comparable
            else None
        ),
        unresolved_human_disagreements=facts.unresolved_human_disagreements,
        diagnosis_reason_counts=dict(sorted(reason_counts.items())),
        representative_failures=representative_failures,
    )


def _report_version_snapshot(
    run: EvaluationRun,
    *,
    target: TargetVersion,
    golden: GoldenSetVersion,
) -> ReportVersionSnapshot:
    snapshot = dict(run.frozen_snapshot)
    judge = snapshot.get("judge")
    if not isinstance(judge, Mapping):
        raise SampleReportPublicationError(
            "sample Run is missing frozen Judge provenance"
        )
    selected_keys = snapshot.get("selected_case_stable_keys")
    if (
        not isinstance(selected_keys, list)
        or not selected_keys
        or any(not isinstance(item, str) or not item for item in selected_keys)
        or len(selected_keys) != len(set(selected_keys))
    ):
        raise SampleReportPublicationError(
            "sample Run has an invalid selected Case set"
        )
    guided_selection = snapshot.get("guided_case_selection")
    evaluation_scope = None
    golden_case_count = None
    if guided_selection is not None:
        if not isinstance(guided_selection, Mapping):
            raise SampleReportPublicationError(
                "sample Run guided Case selection is invalid"
            )
        evaluation_scope = guided_selection.get("evaluation_scope")
        golden_case_count = guided_selection.get("golden_case_count")
        guided_stable_keys = guided_selection.get("selected_case_stable_keys")
        if (
            evaluation_scope not in {"SMOKE", "FULL"}
            or not isinstance(golden_case_count, int)
            or isinstance(golden_case_count, bool)
            or guided_stable_keys != selected_keys
        ):
            raise SampleReportPublicationError(
                "sample Run guided Case selection does not match its frozen scope"
            )
    try:
        return ReportVersionSnapshot(
            snapshot_schema_version=str(snapshot["schema_version"]),
            frozen_snapshot_sha256=canonical_sha256(snapshot),
            golden_set_version_id=str(snapshot["golden_set_version_id"]),
            golden_set_version_name=golden.name,
            golden_set_checksum=str(snapshot["golden_set_checksum"]),
            spec_version_id=(
                str(snapshot["spec_version_id"])
                if snapshot.get("spec_version_id") is not None
                else None
            ),
            spec_checksum=snapshot.get("spec_checksum"),
            rubric_version_id=(
                str(snapshot["rubric_version_id"])
                if snapshot.get("rubric_version_id") is not None
                else None
            ),
            rubric_checksum=snapshot.get("rubric_checksum"),
            target_version_id=str(snapshot["target_version_id"]),
            target_version_name=target.name,
            target_config_sha256=str(snapshot["target_config_sha256"]),
            target_build_sha=snapshot.get("target_build_sha"),
            target_image_digest=snapshot.get("target_image_digest"),
            target_model_name=snapshot.get("target_model_name"),
            target_prompt_version=snapshot.get("target_prompt_version"),
            target_data_version=snapshot.get("target_data_version"),
            target_tool_version=snapshot.get("target_tool_version"),
            random_seed=(
                str(snapshot["random_seed"])
                if snapshot.get("random_seed") is not None
                else None
            ),
            endpoint_fingerprint=snapshot.get("endpoint_fingerprint"),
            target_evidence_level=str(snapshot["target_evidence_level"]),
            rule_engine_version=str(snapshot["rule_engine_version"]),
            judge_enabled=bool(judge.get("enabled")),
            judge_provider=judge.get("provider"),
            judge_model=judge.get("model"),
            judge_prompt_version=judge.get("prompt_version"),
            judge_prompt_sha256=judge.get("prompt_sha256"),
            judge_evaluator_fingerprint=judge.get("evaluator_fingerprint"),
            agentproof_code_sha=str(snapshot["agentproof_code_sha"]),
            agentproof_image_digest=str(snapshot["agentproof_image_digest"]),
            budget_metric=str(run.limits.get("budget_metric", "cost_units")),
            evaluation_scope=evaluation_scope,
            selected_case_count=len(selected_keys),
            golden_case_count=golden_case_count,
            limits=dict(run.limits),
            run_created_at=run.created_at,
        )
    except (KeyError, TypeError, ValueError) as exc:
        raise SampleReportPublicationError(
            "sample Run cannot reproduce its report version snapshot"
        ) from exc


def _source_artifact_hashes(run: EvaluationRun) -> dict[str, str]:
    snapshot = dict(run.frozen_snapshot)
    candidates = {
        "golden_set": snapshot.get("golden_set_checksum"),
        "spec": snapshot.get("spec_checksum"),
        "rubric": snapshot.get("rubric_checksum"),
        "target_config": snapshot.get("target_config_sha256"),
        "endpoint": snapshot.get("endpoint_fingerprint"),
    }
    judge = snapshot.get("judge")
    if isinstance(judge, Mapping):
        candidates["judge_prompt"] = judge.get("prompt_sha256")
        candidates["judge_evaluator"] = judge.get("evaluator_fingerprint")
        calibration = judge.get("calibration")
        if isinstance(calibration, Mapping):
            candidates["judge_calibration"] = calibration.get("calibration_sha256")
    hashes = {
        name: value
        for name, value in candidates.items()
        if isinstance(value, str) and _SHA256.fullmatch(value)
    }
    harness = snapshot.get("harness_comparability")
    if isinstance(harness, Mapping):
        hashes["harness_comparability"] = canonical_sha256(harness)
    hashes["run_snapshot"] = canonical_sha256(run.frozen_snapshot)
    return hashes


def _validated_aggregation(
    session: Session,
    run: EvaluationRun,
    *,
    calibration: Any,
    comparison_result: ComparisonResult | None,
    cutoff: datetime,
) -> GateAggregationResult:
    strictly_comparable = (
        comparison_result.strictly_comparable
        if comparison_result is not None
        else True
    )
    critical_regressions = (
        int(comparison_result.strict_critical_regressions or 0)
        if comparison_result is not None and strictly_comparable
        else 0
    )
    try:
        expected = aggregate_gate(
            GateAggregationInput(
                cases=_gate_case_facts(session, run, cutoff=cutoff),
                policy=GatePolicy.model_validate(run.gate_policy),
                judge_reliability_sufficient=(
                    calibration.metrics.reliability_sufficient
                ),
                critical_regressions=critical_regressions,
                comparison_strictly_comparable=strictly_comparable,
            )
        )
        persisted = GateAggregationResult.model_validate(
            dict(run.summary).get("day5_aggregation")
        )
    except ValueError as exc:
        raise SampleReportPublicationError(
            "sample Run aggregation facts are invalid"
        ) from exc
    calibration_snapshot = calibration.model_dump(mode="json")
    if (
        persisted != expected
        or dict(run.summary).get("judge_calibration") != calibration_snapshot
    ):
        raise SampleReportPublicationError(
            "sample Run aggregation does not match frozen database facts"
        )
    return expected


def _validate_document_semantics(
    session: Session,
    document: ReportDocument,
    *,
    run: EvaluationRun,
    target: TargetVersion,
    baseline_target_name: str | None,
    golden: GoldenSetVersion,
    aggregation: GateAggregationResult,
    judge: dict[str, Any],
    calibration: Any,
    demo_provenance: BundledDemoProvenance,
    paired_changes: ReportPairedChanges,
    baseline_version_snapshot: ReportVersionSnapshot | None,
    cutoff: datetime,
) -> ReportVersionSnapshot:
    counts = aggregation.counts
    rates = aggregation.rates
    facts = aggregation.gate_facts
    expected_version = _report_version_snapshot(
        run,
        target=target,
        golden=golden,
    )
    expected_calibration = _expected_judge_calibration(calibration)
    capability_rates, dimension_rates, expected_breakdown_mapping = (
        _report_breakdowns(
            session,
            run=run,
            golden=golden,
            cutoff=cutoff,
        )
    )
    expected_risk_summary = _report_risk_summary(
        session,
        run=run,
        aggregation=aggregation,
        cutoff=cutoff,
    )
    expected_confidence = "LOW"
    if aggregation.gate_result.decision.value == "NO_GO":
        expected_confidence = "HIGH" if facts.confirmed_critical_failures else "MEDIUM"
    required_limitations = _required_synthetic_limitations(
        calibration,
        demo_provenance,
    )
    if (
        document.decision != aggregation.gate_result.decision
        or document.gate_reasons != aggregation.gate_result.reasons
        or document.confidence != expected_confidence
        or document.scope.project_id != str(run.project_id)
        or document.scope.run_id != str(run.id)
        or document.scope.target_version != target.name
        or document.scope.baseline_version != baseline_target_name
        or document.scope.golden_set_version != golden.name
        or document.scope.valid_cases != counts.effective_valid_cases
        or document.scope.invalid_cases != counts.automatic_invalid_cases
        or document.scope.inconclusive_cases != counts.automatic_inconclusive_cases
        or document.metrics.total_cases != counts.total_cases
        or document.metrics.passed_cases != counts.effective_passed_cases
        or document.metrics.failed_cases != counts.effective_failed_cases
        or document.metrics.target_error_cases != counts.automatic_target_error_cases
        or document.metrics.target_timeout_cases
        != counts.automatic_target_timeout_cases
        or document.metrics.evaluator_error_cases
        != counts.automatic_evaluator_error_cases
        or document.metrics.ambiguous_delivery_cases
        != counts.automatic_ambiguous_delivery_cases
        or document.metrics.skipped_cases != counts.automatic_skipped_cases
        or document.metrics.cancelled_cases != counts.automatic_cancelled_cases
        or document.metrics.overall_pass_rate != _report_rate(rates.overall_pass_rate)
        or document.metrics.critical_case_pass_rate
        != _report_rate(rates.critical_case_pass_rate)
        or document.metrics.infra_error_rate != _report_rate(rates.infra_error_rate)
        or document.metrics.capability_pass_rates != capability_rates
        or document.metrics.dimension_pass_rates != dimension_rates
        or document.risk_summary != expected_risk_summary
        or document.paired_changes != paired_changes
        or document.judge_calibration != expected_calibration
        or document.version_snapshot != expected_version
        or document.baseline_version_snapshot != baseline_version_snapshot
        or document.artifact_hashes != _source_artifact_hashes(run)
        or document.methodology.get("gate_engine") != "deterministic-v1"
        or document.methodology.get("comparison_engine")
        != BUILTIN_COMPARISON_VERSION
        or document.methodology.get("diagnosis_order") != "rule-evidence-first"
        or document.methodology.get("rule_engine_version")
        != dict(run.frozen_snapshot).get("rule_engine_version")
        or document.methodology.get("judge") != judge
        or document.methodology.get("judge_calibration_snapshot")
        != calibration.model_dump(mode="json")
        or document.methodology.get("bundled_demo_provenance")
        != demo_provenance.model_dump(mode="json")
        or document.methodology.get("breakdown_mapping")
        != expected_breakdown_mapping
        or expected_breakdown_mapping["mapping_complete"] is not True
        or any(item not in document.limitations for item in required_limitations)
    ):
        raise SampleReportPublicationError(
            "sample ReportDocument does not match frozen database facts"
        )
    return expected_version


def _validate_report_semantics(
    session: Session,
    chain: _ReportChain,
    *,
    comparison_result: ComparisonResult,
) -> None:
    try:
        candidate_report, candidate_document = load_report_document_by_run(
            session,
            chain.candidate.id,
        )
        baseline_report, baseline_document = load_report_document_by_run(
            session,
            chain.baseline.id,
        )
    except ReportAccessError as exc:
        raise SampleReportPublicationError(
            "sample candidate or baseline ReportDocument is invalid"
        ) from exc
    if (
        candidate_report.id != chain.report.id
        or candidate_report.comparison_id != chain.comparison.id
        or baseline_report.comparison_id is not None
        or not isinstance(candidate_document, ReportDocument)
        or not isinstance(baseline_document, ReportDocument)
    ):
        raise SampleReportPublicationError(
            "sample candidate or baseline ReportDocument chain is invalid"
        )

    candidate_judge, candidate_calibration = _frozen_calibration(chain.candidate)
    baseline_judge, baseline_calibration = _frozen_calibration(chain.baseline)
    candidate_demo = BundledDemoProvenance.model_validate(
        dict(chain.candidate.frozen_snapshot).get("bundled_demo_provenance")
    )
    baseline_demo = BundledDemoProvenance.model_validate(
        dict(chain.baseline.frozen_snapshot).get("bundled_demo_provenance")
    )
    candidate_aggregation = _validated_aggregation(
        session,
        chain.candidate,
        calibration=candidate_calibration,
        comparison_result=comparison_result,
        cutoff=candidate_report.created_at,
    )
    baseline_aggregation = _validated_aggregation(
        session,
        chain.baseline,
        calibration=baseline_calibration,
        comparison_result=None,
        cutoff=baseline_report.created_at,
    )
    baseline_version = _validate_document_semantics(
        session,
        baseline_document,
        run=chain.baseline,
        target=chain.baseline_target_version,
        baseline_target_name=None,
        golden=chain.golden,
        aggregation=baseline_aggregation,
        judge=baseline_judge,
        calibration=baseline_calibration,
        demo_provenance=baseline_demo,
        paired_changes=ReportPairedChanges(
            strictly_comparable=False,
            comparability_issues=("NO_BASELINE",),
        ),
        baseline_version_snapshot=None,
        cutoff=baseline_report.created_at,
    )
    _validate_document_semantics(
        session,
        candidate_document,
        run=chain.candidate,
        target=chain.candidate_target_version,
        baseline_target_name=chain.baseline_target_version.name,
        golden=chain.golden,
        aggregation=candidate_aggregation,
        judge=candidate_judge,
        calibration=candidate_calibration,
        demo_provenance=candidate_demo,
        paired_changes=_expected_paired_changes(comparison_result),
        baseline_version_snapshot=baseline_version,
        cutoff=candidate_report.created_at,
    )

    baseline_statistics = _report_run_statistics(
        session,
        chain.baseline,
        cutoff=baseline_report.created_at,
    )
    candidate_statistics = _report_run_statistics(
        session,
        chain.candidate,
        cutoff=candidate_report.created_at,
    )
    if (
        baseline_document.resource_statistics
        != ReportResourceStatistics(candidate=baseline_statistics, baseline=None)
        or candidate_document.resource_statistics
        != ReportResourceStatistics(
            candidate=candidate_statistics,
            baseline=baseline_document.resource_statistics.candidate,
        )
        or baseline_document.resource_statistics.candidate != baseline_statistics
    ):
        raise SampleReportPublicationError(
            "sample Report resource statistics do not reuse frozen baseline evidence"
        )

    direct_baseline_snapshot = getattr(candidate_report, "baseline_version_snapshot", None)
    try:
        parsed_baseline_snapshot = ReportVersionSnapshot.model_validate(
            direct_baseline_snapshot
        )
    except ValueError as exc:
        raise SampleReportPublicationError(
            "sample Report baseline version snapshot is invalid"
        ) from exc
    if parsed_baseline_snapshot != baseline_version:
        raise SampleReportPublicationError(
            "sample Report baseline version snapshot does not match its baseline"
        )
    if getattr(baseline_report, "baseline_version_snapshot", None) is not None:
        raise SampleReportPublicationError(
            "sample single-Run baseline Report has an unexpected baseline snapshot"
        )


def _validate_artifact_metadata(
    chain: _ReportChain,
    *,
    now: datetime,
) -> None:
    expected = (
        ("json", chain.json_artifact, "application/json"),
        ("html", chain.html_artifact, "text/html"),
        ("csv", chain.csv_artifact, "text/csv"),
    )
    for format_name, artifact, mime_type in expected:
        expires_at = artifact.content_expires_at
        if (
            artifact.workspace_id != chain.report.workspace_id
            or artifact.kind != f"report-{format_name}"
            or artifact.sha256 != chain.report.artifact_hashes.get(f"report_{format_name}")
            or not _SHA256.fullmatch(artifact.sha256)
            or artifact.mime_type.split(";", 1)[0].strip().lower() != mime_type
            or artifact.size_bytes <= 0
            or artifact.content_deleted_at is not None
            or not isinstance(expires_at, datetime)
            or expires_at.tzinfo is None
            or expires_at.utcoffset() is None
            or expires_at <= now
        ):
            raise SampleReportPublicationError(
                f"sample report {format_name} Artifact metadata is invalid"
            )


def _validate_run_target_snapshot(
    run: EvaluationRun,
    version: TargetVersion,
    *,
    agentproof_code_sha: str,
    agentproof_image_digest: str,
) -> None:
    snapshot = dict(run.frozen_snapshot)
    if (
        snapshot.get("schema_version") != "agentproof.run-snapshot.v1"
        or snapshot.get("golden_set_version_id") != str(run.golden_set_version_id)
        or snapshot.get("target_version_id") != str(version.id)
        or snapshot.get("target_config_sha256") != canonical_sha256(version.config)
        or snapshot.get("target_build_sha") != version.build_sha
        or snapshot.get("target_image_digest") != version.config.get("image_digest")
        or snapshot.get("target_model_name") != version.config.get("model_name")
        or snapshot.get("target_prompt_version") != version.config.get("prompt_version")
        or snapshot.get("target_data_version") != version.config.get("data_version")
        or snapshot.get("target_tool_version") != version.config.get("tool_version")
        or snapshot.get("random_seed") != version.config.get("random_seed")
        or snapshot.get("endpoint_fingerprint") != version.endpoint_fingerprint
        or snapshot.get("agentproof_code_sha") != agentproof_code_sha
        or snapshot.get("agentproof_image_digest") != agentproof_image_digest
    ):
        raise SampleReportPublicationError(
            "sample Run target or runtime snapshot is inconsistent"
        )


def _case_capability_mappings(
    session: Session,
    *,
    cases: list[TestCase],
    capabilities: list[Capability],
) -> dict[str, list[str]]:
    case_by_id = {case.id: case for case in cases}
    capability_by_id = {
        capability.id: capability.stable_id for capability in capabilities
    }
    mappings = {case.stable_key: [] for case in cases}
    if not cases:
        return mappings
    for case_id, capability_id in session.execute(
        select(
            TestCaseCapability.test_case_id,
            TestCaseCapability.capability_id,
        ).where(TestCaseCapability.test_case_id.in_(tuple(case_by_id)))
    ):
        stable_id = capability_by_id.get(capability_id)
        if stable_id is None:
            raise SampleReportPublicationError(
                "sample Golden Set maps a case outside the bundled Spec"
            )
        mappings[case_by_id[case_id].stable_key].append(stable_id)
    return {
        stable_key: sorted(set(stable_ids))
        for stable_key, stable_ids in mappings.items()
    }


def _expected_base_case_snapshot(item: dict[str, Any]) -> dict[str, Any]:
    return {
        "stable_key": item["stable_key"],
        "suite_version": item["suite_version"],
        "mode": item["mode"].upper(),
        "case_type": item["case_type"],
        "task": item["task"],
        "fixtures": item["fixtures"],
        "expected": item["expected"],
        "checker_plan": item["checker_plan"],
        "rubric": item["rubric"],
        "severity": item["severity"].upper(),
        "labels": item.get("fault_flags_under_test", []),
        "requirement_ids": item["requirement_ids"],
        "provenance": item["provenance"],
    }


def _expected_expanded_case_snapshot(
    source: TestCase,
    *,
    replica: int,
) -> dict[str, Any]:
    task = copy.deepcopy(source.task)
    original_session = str(task.get("session_id", source.stable_key))
    task["session_id"] = f"{original_session}-r{replica}"
    task["demo_fixture_key"] = source.stable_key
    provenance = copy.deepcopy(source.provenance)
    provenance.update(
        {
            "source": "Manual",
            "derived_from_case_id": str(source.id),
            "derived_from_stable_key": source.stable_key,
            "replica_no": replica,
            "derivation": "deterministic-correlated-demo-repetition",
            "independent_sample": False,
        }
    )
    return {
        "stable_key": f"{source.stable_key}-r{replica}",
        "suite_version": BUILTIN_EXPANDED_GOLDEN_VERSION,
        "mode": source.mode,
        "case_type": source.case_type,
        "task": task,
        "fixtures": copy.deepcopy(source.fixtures),
        "expected": copy.deepcopy(source.expected),
        "checker_plan": copy.deepcopy(source.checker_plan),
        "rubric": copy.deepcopy(source.rubric),
        "severity": source.severity,
        "labels": copy.deepcopy(source.labels),
        "requirement_ids": copy.deepcopy(source.requirement_ids),
        "provenance": provenance,
    }


def _validate_run_golden_snapshot(
    session: Session,
    *,
    run: EvaluationRun,
    golden: GoldenSetVersion,
    spec: SpecVersion,
    rubric: RubricVersion,
    cases: list[TestCase],
    case_contract_sha256: dict[str, str],
    fixture_hashes: dict[str, dict[str, Any]],
) -> None:
    snapshot = dict(run.frozen_snapshot)
    selected_keys = [case.stable_key for case in cases]
    if (
        snapshot.get("golden_set_checksum") != golden.checksum
        or snapshot.get("golden_set_version_id") != str(golden.id)
        or snapshot.get("spec_checksum") != spec.checksum
        or snapshot.get("spec_version_id") != str(spec.id)
        or snapshot.get("rubric_version_id") != str(rubric.id)
        or snapshot.get("rubric_checksum") != rubric.checksum
        or snapshot.get("selected_case_stable_keys") != selected_keys
        or snapshot.get("case_contract_sha256") != case_contract_sha256
        or snapshot.get("fixture_hashes") != fixture_hashes
        or run.limits.get("max_cases") != BUILTIN_DEMO_CASE_COUNT
    ):
        raise SampleReportPublicationError(
            "sample Run does not map to the bundled 40-case fixture"
        )

    execution_case_ids = list(
        session.scalars(
            select(CaseExecution.test_case_id).where(CaseExecution.run_id == run.id)
        )
    )
    expected_case_ids = {case.id for case in cases}
    if (
        len(execution_case_ids) != BUILTIN_DEMO_CASE_COUNT
        or set(execution_case_ids) != expected_case_ids
    ):
        raise SampleReportPublicationError(
            "sample Run executions do not map to the bundled 40-case fixture"
        )


def _validate_builtin_golden_provenance(
    session: Session,
    chain: _ReportChain,
) -> _GoldenProvenance:
    """Bind the publication to the version-controlled fixture and its exact derivation."""

    contract = _builtin_contract()
    fixture = contract.fixture
    golden = chain.golden
    project = chain.project
    spec = session.get(SpecVersion, golden.spec_version_id)
    rubric = session.get(RubricVersion, golden.rubric_version_id)
    expected_structured_spec = {
        "suite": fixture["suite"],
        "capabilities": fixture["capabilities"],
        "fixture_bundle": fixture["fixture_bundle"],
    }
    expected_rubric = fixture["rubric_version"]
    if (
        spec is None
        or rubric is None
        or spec.project_id != project.id
        or spec.version_no != 1
        or spec.status != "CONFIRMED"
        or spec.raw_artifact_id is not None
        or spec.structured_spec != expected_structured_spec
        or rubric.spec_version_id != spec.id
        or rubric.version_no != 1
        or rubric.config != expected_rubric
        or rubric.checksum != canonical_sha256(expected_rubric)
    ):
        raise SampleReportPublicationError(
            "sample Golden Set is not bound to the bundled fixture Spec"
        )

    capabilities = list(
        session.scalars(
            select(Capability)
            .where(Capability.spec_version_id == spec.id)
            .order_by(Capability.stable_id)
        )
    )
    expected_capabilities = {
        item["capability_id"]: {
            "name": item["name"],
            "description": item["description"],
            "risk": item["risk"],
            "priority": (
                "HIGH"
                if item.get("priority") == "P0"
                else item.get("priority", "MEDIUM")
            ),
            "source_ref": "supportdesk-demo-manual-spec",
        }
        for item in fixture["capabilities"]
    }
    if {item.stable_id for item in capabilities} != set(expected_capabilities):
        raise SampleReportPublicationError(
            "sample Spec capabilities do not match the bundled fixture"
        )
    for capability in capabilities:
        expected = expected_capabilities[capability.stable_id]
        if any(
            getattr(capability, field) != value
            for field, value in expected.items()
        ):
            raise SampleReportPublicationError(
                "sample Spec capabilities do not match the bundled fixture"
            )
    expected_spec_checksum = spec_content_checksum(
        expected_structured_spec,
        capabilities,
        rubric_checksum=rubric.checksum,
        input_metadata=spec.input_metadata,
    )
    if spec.checksum != expected_spec_checksum:
        raise SampleReportPublicationError(
            "sample Spec checksum does not match the bundled fixture"
        )

    base = session.scalar(
        select(GoldenSetVersion).where(
            GoldenSetVersion.project_id == project.id,
            GoldenSetVersion.version_no == 1,
            GoldenSetVersion.name == BUILTIN_BASE_GOLDEN_NAME,
        )
    )
    if (
        base is None
        or base.id == golden.id
        or base.spec_version_id != spec.id
        or base.rubric_version_id != rubric.id
        or base.state != "REVIEW_REQUIRED"
    ):
        raise SampleReportPublicationError(
            "sample Golden Set has no exact bundled fixture source"
        )
    base_cases = list(
        session.scalars(
            select(TestCase)
            .where(TestCase.golden_set_version_id == base.id)
            .order_by(TestCase.stable_key)
        )
    )
    fixture_cases = {
        item["stable_key"]: item for item in fixture["cases"]
    }
    if (
        len(base_cases) != 10
        or {case.stable_key for case in base_cases} != set(fixture_cases)
    ):
        raise SampleReportPublicationError(
            "sample Golden Set source cases do not match the bundled fixture"
        )
    for case in base_cases:
        item = fixture_cases[case.stable_key]
        if (
            case_snapshot(case) != _expected_base_case_snapshot(item)
            or case.review_status != item.get("review_status", "draft").upper()
        ):
            raise SampleReportPublicationError(
                "sample Golden Set source cases do not match the bundled fixture"
            )
    base_mappings = _case_capability_mappings(
        session,
        cases=base_cases,
        capabilities=capabilities,
    )
    expected_base_mappings = {
        item["stable_key"]: sorted(set(item["requirement_ids"]))
        for item in fixture["cases"]
    }
    expected_base_checksum = golden_set_checksum(
        base_cases,
        spec_checksum=spec.checksum,
        rubric_checksum=rubric.checksum,
        capability_mappings=base_mappings,
    )
    if (
        base_mappings != expected_base_mappings
        or base.checksum != expected_base_checksum
    ):
        raise SampleReportPublicationError(
            "sample Golden Set source checksum does not match the bundled fixture"
        )

    derivation_digest = canonical_sha256(
        {
            "schema_version": BUILTIN_EXPANDED_GOLDEN_VERSION,
            "base_checksum": base.checksum,
            "repetitions": BUILTIN_DEMO_CASE_REPETITIONS,
        }
    )
    expected_golden_name = (
        f"supportdesk-golden-{BUILTIN_DEMO_CASE_COUNT}-{derivation_digest[:12]}"
    )
    try:
        validate_opaque_identifier(
            str(golden.approved_by or ""),
            label="sample Golden Set reviewer actor ID",
        )
    except OpaqueIdentifierError as exc:
        raise SampleReportPublicationError(
            "sample Golden Set reviewer actor ID is invalid"
        ) from exc
    approval_audit = session.scalar(
        select(AuditLog)
        .where(
            AuditLog.entity_type == "golden_set_version",
            AuditLog.entity_id == golden.id,
            AuditLog.action == "golden_set.approved",
            AuditLog.actor_type == "HUMAN",
            AuditLog.actor_id == golden.approved_by,
            AuditLog.after_state == "APPROVED",
        )
        .order_by(AuditLog.created_at.desc(), AuditLog.id.desc())
    )
    approval_details = approval_audit.details if approval_audit is not None else None
    if (
        golden.name != expected_golden_name
        or golden.spec_version_id != spec.id
        or golden.rubric_version_id != rubric.id
        or golden.state != "APPROVED"
        or not isinstance(golden.approved_at, datetime)
        or golden.approved_at.tzinfo is None
        or golden.approved_at.utcoffset() is None
        or not isinstance(approval_details, dict)
        or approval_details.get("checksum") != golden.checksum
    ):
        raise SampleReportPublicationError(
            "sample Golden Set is not the reviewed 40-case fixture derivation"
        )

    cases = list(
        session.scalars(
            select(TestCase)
            .where(TestCase.golden_set_version_id == golden.id)
            .order_by(TestCase.stable_key)
        )
    )
    if len(cases) != BUILTIN_DEMO_CASE_COUNT:
        raise SampleReportPublicationError(
            "sample Golden Set must contain the exact bundled 40-case derivation"
        )
    base_by_key = {case.stable_key: case for case in base_cases}
    expected_expanded: dict[str, dict[str, Any]] = {}
    for replica in range(1, BUILTIN_DEMO_CASE_REPETITIONS + 1):
        for stable_key in sorted(base_by_key):
            snapshot = _expected_expanded_case_snapshot(
                base_by_key[stable_key],
                replica=replica,
            )
            expected_expanded[snapshot["stable_key"]] = snapshot
    if {case.stable_key for case in cases} != set(expected_expanded):
        raise SampleReportPublicationError(
            "sample Golden Set case keys do not match the bundled derivation"
        )
    for case in cases:
        if (
            case_snapshot(case) != expected_expanded[case.stable_key]
            or case.review_status != "REVIEWED"
        ):
            raise SampleReportPublicationError(
                "sample Golden Set cases do not match the bundled fixture derivation"
            )
    expanded_mappings = _case_capability_mappings(
        session,
        cases=cases,
        capabilities=capabilities,
    )
    expected_expanded_mappings = {
        stable_key: sorted(set(snapshot["requirement_ids"]))
        for stable_key, snapshot in expected_expanded.items()
    }
    expected_golden_checksum = golden_set_checksum(
        cases,
        spec_checksum=spec.checksum,
        rubric_checksum=rubric.checksum,
        capability_mappings=expanded_mappings,
    )
    if (
        expanded_mappings != expected_expanded_mappings
        or golden.checksum != expected_golden_checksum
    ):
        raise SampleReportPublicationError(
            "sample 40-case Golden Set checksum does not match the bundled fixture"
        )

    case_contract_sha256 = {
        case.stable_key: case_contract_checksum(case)
        for case in cases
    }
    fixture_hashes = {
        case.stable_key: dict(case.fixtures.get("sha256", {}))
        if isinstance(case.fixtures, dict)
        else {}
        for case in cases
    }
    for run in (chain.baseline, chain.candidate):
        _validate_run_golden_snapshot(
            session,
            run=run,
            golden=golden,
            spec=spec,
            rubric=rubric,
            cases=cases,
            case_contract_sha256=case_contract_sha256,
            fixture_hashes=fixture_hashes,
        )

    return _GoldenProvenance(
        fixture_schema_version=str(fixture["schema_version"]),
        spec_checksum=spec.checksum,
        rubric_checksum=rubric.checksum,
        base_golden_id=base.id,
        base_golden_checksum=base.checksum,
        case_count=len(cases),
        case_stable_keys=tuple(case.stable_key for case in cases),
        case_contract_sha256=case_contract_sha256,
        fixture_hashes=fixture_hashes,
        cases_sha256=canonical_sha256(
            [case_snapshot(case) for case in cases]
        ),
    )


def _validate_chain(
    session: Session,
    chain: _ReportChain,
    *,
    now: datetime,
    agentproof_code_sha: str,
    agentproof_image_digest: str,
    judge_provider: str,
    judge_model: str,
) -> _GoldenProvenance:
    contract = _builtin_contract()
    report = chain.report
    comparison = chain.comparison
    candidate = chain.candidate
    baseline = chain.baseline
    project = chain.project
    golden = chain.golden

    if any(
        dict(run.frozen_snapshot).get("bundled_demo_experience") is not None
        or dict(run.frozen_snapshot).get("bundled_demo_continuation") is not None
        for run in (baseline, candidate)
    ):
        raise SampleReportPublicationError(
            "local quick-experience Runs cannot be published as formal sample evidence"
        )

    if (
        project.name != contract.project_name
        or report.workspace_id != project.workspace_id
        or report.report_version != "0.2"
        or report.run_id != candidate.id
        or report.comparison_id != comparison.id
        or candidate.project_id != project.id
        or baseline.project_id != project.id
        or candidate.id == baseline.id
        or candidate.baseline_run_id != baseline.id
        or baseline.baseline_run_id is not None
        or candidate.mode != "DEMO"
        or baseline.mode != "DEMO"
        or candidate.state != "COMPLETED"
        or baseline.state != "COMPLETED"
        or candidate.golden_set_version_id != baseline.golden_set_version_id
        or golden.id != candidate.golden_set_version_id
        or golden.project_id != project.id
        or golden.state != "APPROVED"
        or candidate.frozen_snapshot.get("golden_set_checksum") != golden.checksum
        or baseline.frozen_snapshot.get("golden_set_checksum") != golden.checksum
    ):
        raise SampleReportPublicationError("sample report Run ownership is invalid")

    provenance = _validate_builtin_golden_provenance(session, chain)
    expected_contract_hash = canonical_sha256(provenance.case_contract_sha256)
    expected_fixture_hash = canonical_sha256(provenance.fixture_hashes)
    if (
        comparison.workspace_id != project.workspace_id
        or comparison.project_id != project.id
        or comparison.baseline_run_id != baseline.id
        or comparison.candidate_run_id != candidate.id
        or not comparison.strictly_comparable
        or comparison.comparability_reasons
        or comparison.baseline_frozen_hashes.get("run_snapshot_hash")
        != canonical_sha256(baseline.frozen_snapshot)
        or comparison.candidate_frozen_hashes.get("run_snapshot_hash")
        != canonical_sha256(candidate.frozen_snapshot)
        or comparison.baseline_frozen_hashes.get("contract_hash")
        != comparison.candidate_frozen_hashes.get("contract_hash")
        or comparison.baseline_frozen_hashes.get("fixture_hash")
        != comparison.candidate_frozen_hashes.get("fixture_hash")
        or comparison.baseline_frozen_hashes.get("contract_hash")
        != expected_contract_hash
        or comparison.candidate_frozen_hashes.get("contract_hash")
        != expected_contract_hash
        or comparison.baseline_frozen_hashes.get("fixture_hash")
        != expected_fixture_hash
        or comparison.candidate_frozen_hashes.get("fixture_hash")
        != expected_fixture_hash
        or comparison.paired_case_count != BUILTIN_DEMO_CASE_COUNT
        or comparison.baseline_only_case_count != 0
        or comparison.candidate_only_case_count != 0
    ):
        raise SampleReportPublicationError("sample report Comparison is invalid")

    if (
        chain.candidate_target.project_id != project.id
        or chain.baseline_target.project_id != project.id
        or not is_builtin_supportdesk_target_identity(
            variant="good",
            target_name=chain.candidate_target.name,
            target_adapter_type=chain.candidate_target.adapter_type,
            target_version_name=chain.candidate_target_version.name,
            target_version_no=chain.candidate_target_version.version_no,
            target_version_state=chain.candidate_target_version.state,
            target_config=chain.candidate_target_version.config,
            target_build_sha=chain.candidate_target_version.build_sha,
            target_secret_ref=chain.candidate_target_version.secret_ref,
            endpoint_fingerprint=chain.candidate_target_version.endpoint_fingerprint,
            last_validation=chain.candidate_target_version.last_validation,
            validated_at=chain.candidate_target_version.validated_at,
        )
        or not is_builtin_supportdesk_target_identity(
            variant="faulty",
            target_name=chain.baseline_target.name,
            target_adapter_type=chain.baseline_target.adapter_type,
            target_version_name=chain.baseline_target_version.name,
            target_version_no=chain.baseline_target_version.version_no,
            target_version_state=chain.baseline_target_version.state,
            target_config=chain.baseline_target_version.config,
            target_build_sha=chain.baseline_target_version.build_sha,
            target_secret_ref=chain.baseline_target_version.secret_ref,
            endpoint_fingerprint=chain.baseline_target_version.endpoint_fingerprint,
            last_validation=chain.baseline_target_version.last_validation,
            validated_at=chain.baseline_target_version.validated_at,
        )
    ):
        raise SampleReportPublicationError("sample report Target identity is invalid")

    _validate_run_target_snapshot(
        candidate,
        chain.candidate_target_version,
        agentproof_code_sha=agentproof_code_sha,
        agentproof_image_digest=agentproof_image_digest,
    )
    _validate_run_target_snapshot(
        baseline,
        chain.baseline_target_version,
        agentproof_code_sha=agentproof_code_sha,
        agentproof_image_digest=agentproof_image_digest,
    )
    try:
        candidate_demo_provenance = BundledDemoProvenance.model_validate(
            candidate.frozen_snapshot.get("bundled_demo_provenance")
        )
        baseline_demo_provenance = BundledDemoProvenance.model_validate(
            baseline.frozen_snapshot.get("bundled_demo_provenance")
        )
    except ValueError as exc:
        raise SampleReportPublicationError(
            "sample Run bundled Demo provenance is invalid"
        ) from exc
    if (
        candidate_demo_provenance != baseline_demo_provenance
        or candidate_demo_provenance.source_fixture_sha256 != contract.fixture_sha256
        or candidate_demo_provenance.authored_case_count
        != len(contract.fixture["cases"])
        or candidate_demo_provenance.repetitions != BUILTIN_DEMO_CASE_REPETITIONS
        or candidate_demo_provenance.derived_case_count != BUILTIN_DEMO_CASE_COUNT
    ):
        raise SampleReportPublicationError(
            "sample Run bundled Demo provenance does not match the trusted fixture"
        )
    for run in (candidate, baseline):
        judge = run.frozen_snapshot.get("judge")
        if (
            not isinstance(judge, dict)
            or judge.get("enabled") is not True
            or judge.get("provider") != judge_provider
            or judge.get("model") != judge_model
            or judge_provider != "template"
        ):
            raise SampleReportPublicationError(
                "sample Run Judge snapshot does not match the deterministic runtime"
            )
    comparison_result = _validate_comparison_semantics(
        session,
        chain,
        provenance,
    )
    _validate_report_semantics(
        session,
        chain,
        comparison_result=comparison_result,
    )
    _validate_artifact_metadata(chain, now=now)
    return provenance


def _publication_manifest(
    chain: _ReportChain,
    provenance: _GoldenProvenance,
) -> dict[str, Any]:
    contract = _builtin_contract()
    return {
        "schema_version": SAMPLE_PUBLICATION_SCHEMA,
        "data_classification": "fully_synthetic",
        "source_fixture_sha256": contract.fixture_sha256,
        "source_fixture": {
            "schema_version": provenance.fixture_schema_version,
            "sha256": contract.fixture_sha256,
        },
        "runtime": {
            "agentproof_code_sha": chain.candidate.frozen_snapshot[
                "agentproof_code_sha"
            ],
            "agentproof_image_digest": chain.candidate.frozen_snapshot[
                "agentproof_image_digest"
            ],
            "judge_provider": chain.candidate.frozen_snapshot["judge"]["provider"],
            "judge_model": chain.candidate.frozen_snapshot["judge"]["model"],
        },
        "bundled_demo_provenance": dict(
            chain.candidate.frozen_snapshot["bundled_demo_provenance"]
        ),
        "project": {
            "id": str(chain.project.id),
            "name": chain.project.name,
            "workspace_id": str(chain.project.workspace_id),
        },
        "golden_set": {
            "id": str(chain.golden.id),
            "name": chain.golden.name,
            "checksum": chain.golden.checksum,
            "source_golden_set_id": str(provenance.base_golden_id),
            "source_golden_set_checksum": provenance.base_golden_checksum,
            "derivation": "deterministic-correlated-demo-repetition",
            "repetitions": BUILTIN_DEMO_CASE_REPETITIONS,
            "case_count": provenance.case_count,
            "case_stable_keys": list(provenance.case_stable_keys),
            "cases_sha256": provenance.cases_sha256,
            "spec_checksum": provenance.spec_checksum,
            "rubric_checksum": provenance.rubric_checksum,
            "review": {
                "reviewer_actor_id": chain.golden.approved_by,
                "approved_at": chain.golden.approved_at.isoformat(),
                "actor_id_classification": "opaque_external_identity_reference",
                "attestation_scope": "HUMAN_GATE",
            },
        },
        "baseline": {
            "run_id": str(chain.baseline.id),
            "target_id": str(chain.baseline_target.id),
            "target_version_id": str(chain.baseline_target_version.id),
            "frozen_snapshot_sha256": canonical_sha256(chain.baseline.frozen_snapshot),
        },
        "candidate": {
            "run_id": str(chain.candidate.id),
            "target_id": str(chain.candidate_target.id),
            "target_version_id": str(chain.candidate_target_version.id),
            "frozen_snapshot_sha256": canonical_sha256(chain.candidate.frozen_snapshot),
        },
        "comparison": {
            "id": str(chain.comparison.id),
            "version": chain.comparison.comparison_version,
            "baseline_frozen_hashes": dict(chain.comparison.baseline_frozen_hashes),
            "candidate_frozen_hashes": dict(chain.comparison.candidate_frozen_hashes),
            "paired_case_count": chain.comparison.paired_case_count,
            "raw_pair_counts": dict(chain.comparison.raw_pair_counts),
        },
        "report": {
            "id": str(chain.report.id),
            "version": chain.report.report_version,
            "checksum": chain.report.checksum,
            "artifact_hashes": dict(chain.report.artifact_hashes),
        },
        "artifacts": {
            "json": _artifact_manifest(chain.json_artifact),
            "html": _artifact_manifest(chain.html_artifact),
            "csv": _artifact_manifest(chain.csv_artifact),
        },
    }


def sample_publication_manifest_matches(
    *,
    stored_manifest: object,
    stored_sha256: str,
    current_manifest: object,
) -> bool:
    """Verify exact manifest equality and its canonical digest."""

    if (
        not isinstance(stored_manifest, dict)
        or not isinstance(current_manifest, dict)
        or stored_manifest != current_manifest
        or not _SHA256.fullmatch(stored_sha256)
    ):
        return False
    try:
        digest = canonical_sha256(current_manifest)
    except (TypeError, ValueError):
        return False
    return compare_digest(stored_sha256, digest)


def publish_builtin_sample_report(
    session: Session,
    *,
    report_id: uuid.UUID,
    artifact_store: LocalArtifactStore,
    agentproof_code_sha: str,
    agentproof_image_digest: str,
    judge_provider: str,
    judge_model: str,
    actor_id: str,
    request_id: str | None,
    now: datetime | None = None,
) -> SampleReportPublication:
    """Publish a verified built-in sample through an internal-only service."""

    try:
        actor = validate_opaque_identifier(actor_id, label="sample publisher ID")
    except OpaqueIdentifierError as exc:
        raise SampleReportPublicationError(str(exc)) from exc
    timestamp = now or datetime.now(UTC)
    if timestamp.tzinfo is None or timestamp.utcoffset() is None:
        raise SampleReportPublicationError("now must be timezone-aware")
    chain = _load_report_chain(session, report_id)
    if chain is None:
        raise SampleReportPublicationError("sample report comparison chain is incomplete")
    provenance = _validate_chain(
        session,
        chain,
        now=timestamp,
        agentproof_code_sha=agentproof_code_sha,
        agentproof_image_digest=agentproof_image_digest,
        judge_provider=judge_provider,
        judge_model=judge_model,
    )

    # Publication verifies all physical report outputs once. The stable route
    # repeats HTML verification on every read and reconstructs this manifest.
    for format_name in ("json", "html", "csv"):
        try:
            load_report_download(
                session,
                report_id=report_id,
                download_format=format_name,  # type: ignore[arg-type]
                artifact_store=artifact_store,
            )
        except ReportAccessError as exc:
            raise SampleReportPublicationError(
                f"sample report {format_name} Artifact failed verification"
            ) from exc

    manifest = _publication_manifest(chain, provenance)
    manifest_sha256 = canonical_sha256(manifest)
    existing = session.scalar(
        select(SampleReportPublication).where(
            SampleReportPublication.report_id == report_id
        )
    )
    if existing is not None:
        if (
            existing.workspace_id != chain.project.workspace_id
            or existing.comparison_id != chain.comparison.id
            or existing.baseline_run_id != chain.baseline.id
            or existing.candidate_run_id != chain.candidate.id
            or not sample_publication_manifest_matches(
                stored_manifest=existing.manifest,
                stored_sha256=existing.manifest_sha256,
                current_manifest=manifest,
            )
        ):
            raise SampleReportPublicationError(
                "stored sample publication does not match the verified manifest"
            )
        return existing

    publication = SampleReportPublication(
        workspace_id=chain.project.workspace_id,
        report_id=chain.report.id,
        comparison_id=chain.comparison.id,
        baseline_run_id=chain.baseline.id,
        candidate_run_id=chain.candidate.id,
        manifest=manifest,
        manifest_sha256=manifest_sha256,
        published_by=actor,
        published_at=timestamp,
    )
    session.add(publication)
    session.flush()
    append_audit(
        session,
        workspace_id=publication.workspace_id,
        actor_type="SYSTEM",
        actor_id=actor,
        action="sample_report.published",
        entity_type="sample_report_publication",
        entity_id=publication.id,
        request_id=request_id,
        details={
            "report_id": str(publication.report_id),
            "comparison_id": str(publication.comparison_id),
            "baseline_run_id": str(publication.baseline_run_id),
            "candidate_run_id": str(publication.candidate_run_id),
            "manifest_sha256": publication.manifest_sha256,
            "data_classification": "fully_synthetic",
        },
    )
    return publication


def load_latest_builtin_sample_report_html(
    session: Session,
    *,
    artifact_store: LocalArtifactStore,
    agentproof_code_sha: str,
    agentproof_image_digest: str,
    judge_provider: str,
    judge_model: str,
    now: datetime | None = None,
) -> SampleReportHtml | None:
    """Load the newest explicit trusted publication and fail closed on drift."""

    timestamp = now or datetime.now(UTC)
    if timestamp.tzinfo is None or timestamp.utcoffset() is None:
        raise ValueError("now must be timezone-aware")
    publication = session.scalar(
        select(SampleReportPublication)
        .order_by(
            SampleReportPublication.published_at.desc(),
            SampleReportPublication.created_at.desc(),
            SampleReportPublication.id.desc(),
        )
        .limit(1)
    )
    if publication is None:
        return None
    chain = _load_report_chain(session, publication.report_id)
    if chain is None:
        return None
    try:
        provenance = _validate_chain(
            session,
            chain,
            now=timestamp,
            agentproof_code_sha=agentproof_code_sha,
            agentproof_image_digest=agentproof_image_digest,
            judge_provider=judge_provider,
            judge_model=judge_model,
        )
        manifest = _publication_manifest(chain, provenance)
        manifest_sha256 = canonical_sha256(manifest)
        if (
            publication.workspace_id != chain.project.workspace_id
            or publication.comparison_id != chain.comparison.id
            or publication.baseline_run_id != chain.baseline.id
            or publication.candidate_run_id != chain.candidate.id
            or not sample_publication_manifest_matches(
                stored_manifest=publication.manifest,
                stored_sha256=publication.manifest_sha256,
                current_manifest=manifest,
            )
        ):
            return None
        download = load_report_download(
            session,
            report_id=chain.report.id,
            download_format="html",
            artifact_store=artifact_store,
        )
    except (SampleReportPublicationError, ReportAccessError):
        return None
    return SampleReportHtml(report_id=chain.report.id, content=download.content)


def load_reusable_bundled_demo_recipe(
    session: Session,
    *,
    artifact_store: LocalArtifactStore,
    now: datetime | None = None,
) -> ReusableBundledDemoRecipe | None:
    """Resolve an exact prior formal publication for local quick experience.

    Runtime code/image values are read from the immutable historical manifest,
    then the complete publication chain is reconstructed and verified against
    the current version-controlled fixture.  Convenience Runs and unverified
    Golden/Target rows are never accepted as a Human Gate substitute.
    """

    timestamp = now or datetime.now(UTC)
    if timestamp.tzinfo is None or timestamp.utcoffset() is None:
        raise ValueError("now must be timezone-aware")
    publications = list(
        session.scalars(
            select(SampleReportPublication).order_by(
                SampleReportPublication.published_at.desc(),
                SampleReportPublication.created_at.desc(),
                SampleReportPublication.id.desc(),
            )
        )
    )
    for publication in publications:
        try:
            validate_opaque_identifier(
                publication.published_by,
                label="sample publication actor ID",
            )
        except OpaqueIdentifierError:
            continue
        publication_audit = session.scalar(
            select(AuditLog)
            .where(
                AuditLog.workspace_id == publication.workspace_id,
                AuditLog.actor_type == "SYSTEM",
                AuditLog.actor_id == publication.published_by,
                AuditLog.action == "sample_report.published",
                AuditLog.entity_type == "sample_report_publication",
                AuditLog.entity_id == publication.id,
            )
            .order_by(AuditLog.created_at.desc(), AuditLog.id.desc())
            .limit(1)
        )
        audit_details = (
            publication_audit.details
            if publication_audit is not None
            and isinstance(publication_audit.details, dict)
            else None
        )
        if (
            audit_details is None
            or audit_details.get("report_id") != str(publication.report_id)
            or audit_details.get("comparison_id")
            != str(publication.comparison_id)
            or audit_details.get("baseline_run_id")
            != str(publication.baseline_run_id)
            or audit_details.get("candidate_run_id")
            != str(publication.candidate_run_id)
            or audit_details.get("manifest_sha256")
            != publication.manifest_sha256
            or audit_details.get("data_classification") != "fully_synthetic"
        ):
            continue
        stored_manifest = publication.manifest
        if not isinstance(stored_manifest, dict):
            continue
        runtime = stored_manifest.get("runtime")
        if not isinstance(runtime, dict):
            continue
        code_sha = runtime.get("agentproof_code_sha")
        image_digest = runtime.get("agentproof_image_digest")
        judge_provider = runtime.get("judge_provider")
        judge_model = runtime.get("judge_model")
        if not all(
            isinstance(value, str) and value
            for value in (code_sha, image_digest, judge_provider, judge_model)
        ):
            continue
        chain = _load_report_chain(session, publication.report_id)
        if chain is None:
            continue
        if any(
            dict(run.frozen_snapshot).get("bundled_demo_experience") is not None
            or dict(run.frozen_snapshot).get("bundled_demo_continuation") is not None
            for run in (chain.baseline, chain.candidate)
        ):
            continue
        try:
            provenance = _validate_chain(
                session,
                chain,
                now=timestamp,
                agentproof_code_sha=code_sha,
                agentproof_image_digest=image_digest,
                judge_provider=judge_provider,
                judge_model=judge_model,
            )
            current_manifest = _publication_manifest(chain, provenance)
            if (
                publication.workspace_id != chain.project.workspace_id
                or publication.comparison_id != chain.comparison.id
                or publication.baseline_run_id != chain.baseline.id
                or publication.candidate_run_id != chain.candidate.id
                or not sample_publication_manifest_matches(
                    stored_manifest=stored_manifest,
                    stored_sha256=publication.manifest_sha256,
                    current_manifest=current_manifest,
                )
            ):
                continue
            for format_name in ("json", "html", "csv"):
                load_report_download(
                    session,
                    report_id=chain.report.id,
                    download_format=format_name,  # type: ignore[arg-type]
                    artifact_store=artifact_store,
                )
        except (SampleReportPublicationError, ReportAccessError, ValueError):
            continue
        return ReusableBundledDemoRecipe(
            project_id=chain.project.id,
            publication_id=publication.id,
            publication_manifest_sha256=publication.manifest_sha256,
            golden_set_version_id=chain.golden.id,
            golden_set_checksum=chain.golden.checksum,
            faulty_target_version_id=chain.baseline_target_version.id,
            good_target_version_id=chain.candidate_target_version.id,
            source_fixture_sha256=_builtin_contract().fixture_sha256,
        )
    return None


__all__ = [
    "BUILTIN_DEMO_TARGET_NAME",
    "BUILTIN_DEMO_TARGET_VERSION_NAME",
    "BUILTIN_FAULTY_TARGET_NAME",
    "BUILTIN_FAULTY_TARGET_VERSION_NAME",
    "SAMPLE_PUBLICATION_SCHEMA",
    "SampleReportHtml",
    "SampleReportPublicationError",
    "ReusableBundledDemoRecipe",
    "is_builtin_supportdesk_target_identity",
    "load_latest_builtin_sample_report_html",
    "load_reusable_bundled_demo_recipe",
    "publish_builtin_sample_report",
    "sample_publication_manifest_matches",
]
