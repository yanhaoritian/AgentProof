"""Day 5 diagnosis, comparison, aggregation, and report job processors.

Every database result, explicit Run transition, audit record, Job ACK, and next
stage Job is committed together.  The only filesystem writes are immutable,
content-addressed report artifacts; an orphan after a rolled-back transaction
is harmless and can be reclaimed by retention maintenance.
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import math
import uuid
from collections import Counter
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import func, select

from agentproof.api.schemas.calibration import JudgeCalibrationSnapshot
from agentproof.api.schemas.runs import GatePolicyInput, RunCreate, RunLimits
from agentproof.application.artifacts import register_artifact
from agentproof.application.create_run import RunPreconditionError, create_run
from agentproof.application.report_access import (
    ReportAccessError,
    load_report_document_by_run,
)
from agentproof.application.judge_calibration import (
    FrozenCalibrationError,
    disabled_project_calibration_snapshot,
    legacy_unmeasured_project_calibration_snapshot,
    validate_frozen_calibration,
)
from agentproof.application.run_events import append_run_event
from agentproof.config import Settings
from agentproof.domain.checksums import canonical_sha256
from agentproof.domain.demo_provenance import (
    BundledDemoContinuation,
    BundledDemoExperience,
    BundledDemoProvenance,
)
from agentproof.domain.enums import (
    CaseOutcome,
    CheckerResultStatus,
    EvaluationRunState,
    HumanReviewDecision,
    JobState,
    JudgeVerdict,
    RunFailureKind,
)
from agentproof.domain.gate_policy import GatePolicy
from agentproof.domain.state_machines import transition_run
from agentproof.infrastructure.artifacts.local import LocalArtifactStore
from agentproof.infrastructure.audit import append_audit
from agentproof.infrastructure.db.models import (
    Capability,
    CaseExecution,
    CheckerResult,
    Comparison,
    Diagnosis,
    EvaluationRun,
    GoldenSetVersion,
    HumanReview,
    Job,
    JudgeResult,
    Project,
    Report,
    RubricVersion,
    TargetVersion,
    TestCase,
    TraceEventRecord,
)
from agentproof.infrastructure.db.session import SessionLocal
from agentproof.infrastructure.jobs.postgres_queue import (
    JobLeaseLostError,
    lease_one,
    mark_failed,
    mark_succeeded,
)
from agentproof.infrastructure.idempotency import IdempotencyConflictError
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
from agentproof.services.diagnosis import (
    DiagnosisReasonCode,
    DiagnosisReport,
    DiagnosisRequest,
    EvidenceFinding,
    EvidenceOrigin,
    diagnose_case,
)
from agentproof.services.reporting import (
    JudgeCalibration,
    ReportBreakdown,
    ReportDistribution,
    ReportDocument,
    ReportMetrics,
    ReportPair,
    ReportPairedChanges,
    ReportPopulationStatistics,
    ReportRate,
    ReportRepresentativeFailure,
    ReportResourceStatistics,
    ReportRiskSummary,
    ReportRunStatistics,
    ReportScope,
    ReportVersionSnapshot,
    report_checksum,
    report_csv_bytes,
    report_html_bytes,
    report_json_bytes,
)
from agentproof.services.metrics import wilson_95_interval


logger = logging.getLogger("agentproof.worker.day5")

DIAGNOSE_JOB_KIND = "diagnose_case"
COMPARE_JOB_KIND = "compare_versions"
AGGREGATE_JOB_KIND = "aggregate_run"
RENDER_JOB_KIND = "render_report"
DAY5_JOB_KINDS = (
    DIAGNOSE_JOB_KIND,
    COMPARE_JOB_KIND,
    AGGREGATE_JOB_KIND,
    RENDER_JOB_KIND,
)
DIAGNOSE_STAGE_VERSION = "diagnose-case-day5-v1"
COMPARE_STAGE_VERSION = "compare-versions-day5-v1"
AGGREGATE_STAGE_VERSION = "aggregate-run-day5-v1"
RENDER_STAGE_VERSION = "render-report-day5-v1"
COMPARISON_VERSION = "stable-key-v1"

_DIAGNOSIS_EVENT_NAMESPACE = uuid.UUID("7ecbd9ac-346a-455d-823b-d8d102845b10")
_DIAGNOSABLE_OUTCOMES = {
    CaseOutcome.FAIL.value,
    CaseOutcome.TARGET_ERROR.value,
    CaseOutcome.TARGET_TIMEOUT.value,
    CaseOutcome.EVALUATOR_ERROR.value,
    CaseOutcome.AMBIGUOUS_DELIVERY.value,
    CaseOutcome.INCONCLUSIVE_TRACE.value,
    CaseOutcome.INVALID_CASE.value,
}
_HUMAN_RESOLVABLE_OUTCOMES = {
    CaseOutcome.PASS.value,
    CaseOutcome.FAIL.value,
    CaseOutcome.EVALUATOR_ERROR.value,
    CaseOutcome.INCONCLUSIVE_TRACE.value,
}


class Day5ContractError(RuntimeError):
    """A frozen Day 5 resource violates its persisted workflow contract."""


def _job_dedupe_key(*, run_id: uuid.UUID, scope: str, kind: str, version: str) -> str:
    return hashlib.sha256(f"{run_id}:{scope}:{kind}:{version}".encode("utf-8")).hexdigest()


def compare_job_dedupe_key(
    *, candidate_run_id: uuid.UUID, baseline_run_id: uuid.UUID
) -> str:
    """Return the one durable compare-stage Job key for a frozen Run pair."""

    return _job_dedupe_key(
        run_id=candidate_run_id,
        scope=str(baseline_run_id),
        kind=COMPARE_JOB_KIND,
        version=COMPARE_STAGE_VERSION,
    )


def _enqueue_job(
    session: Any,
    *,
    run: EvaluationRun,
    workspace_id: uuid.UUID,
    kind: str,
    version: str,
    scope: str,
    payload: Mapping[str, Any],
    actor_id: str,
    priority: int,
) -> Job:
    dedupe_key = _job_dedupe_key(
        run_id=run.id,
        scope=scope,
        kind=kind,
        version=version,
    )
    existing = session.scalar(select(Job).where(Job.dedupe_key == dedupe_key))
    if existing is not None:
        return existing
    job = Job(
        workspace_id=workspace_id,
        run_id=run.id,
        kind=kind,
        payload_json={
            "operation": kind,
            "run_id": str(run.id),
            "stage_version": version,
            **dict(payload),
        },
        state=JobState.READY.value,
        dedupe_key=dedupe_key,
        priority=priority,
        attempt_count=0,
        max_attempts=2,
    )
    session.add(job)
    session.flush()
    append_audit(
        session,
        workspace_id=workspace_id,
        actor_type="WORKER" if not actor_id.startswith("scheduler-") else "SCHEDULER",
        actor_id=actor_id,
        action="job.created",
        entity_type="job",
        entity_id=job.id,
        after_state=job.state,
        details={"kind": kind, "run_id": str(run.id), "stage_version": version},
    )
    return job


def dispatch_diagnosis_jobs(
    session: Any,
    *,
    run: EvaluationRun,
    workspace_id: uuid.UUID,
    actor_id: str,
) -> tuple[Job, ...]:
    """Durably fan out one stage-barrier Job per terminal Case."""

    if run.state != EvaluationRunState.DIAGNOSING.value:
        raise Day5ContractError("diagnosis dispatch requires a DIAGNOSING Run")
    executions = list(
        session.scalars(
            select(CaseExecution)
            .where(CaseExecution.run_id == run.id)
            .order_by(CaseExecution.test_case_id, CaseExecution.id)
        )
    )
    if not executions or any(item.outcome is None for item in executions):
        raise Day5ContractError("diagnosis dispatch requires terminal Case outcomes")
    jobs = tuple(
        _enqueue_job(
            session,
            run=run,
            workspace_id=workspace_id,
            kind=DIAGNOSE_JOB_KIND,
            version=DIAGNOSE_STAGE_VERSION,
            scope=str(execution.test_case_id),
            payload={
                "case_execution_id": str(execution.id),
                "test_case_id": str(execution.test_case_id),
            },
            actor_id=actor_id,
            priority=120,
        )
        for execution in executions
    )
    append_run_event(
        session,
        run=run,
        event_type="run.diagnoses_dispatched",
        data={
            "state": run.state,
            "job_count": len(jobs),
            "stage_version": DIAGNOSE_STAGE_VERSION,
        },
    )
    return jobs


def _lease(owner: str) -> tuple[uuid.UUID, str] | None:
    with SessionLocal.begin() as session:
        job = lease_one(session, owner=owner, allowed_kinds=DAY5_JOB_KINDS)
        return None if job is None else (job.id, job.kind)


def _owned_job(session: Any, *, job_id: uuid.UUID, owner: str) -> Job:
    job = session.scalar(select(Job).where(Job.id == job_id).with_for_update())
    if job is None or job.state != JobState.LEASED.value or job.lease_owner != owner:
        raise JobLeaseLostError(f"worker {owner!r} no longer owns Day 5 Job {job_id}")
    return job


def _active_jobs(session: Any, *, run_id: uuid.UUID, kind: str) -> int:
    return int(
        session.scalar(
            select(func.count())
            .select_from(Job)
            .where(
                Job.run_id == run_id,
                Job.kind == kind,
                Job.state.in_(
                    [JobState.READY.value, JobState.LEASED.value, JobState.RETRY_WAIT.value]
                ),
            )
        )
        or 0
    )


def _transition_run_state(
    session: Any,
    *,
    run: EvaluationRun,
    target: EvaluationRunState,
    workspace_id: uuid.UUID,
    actor_id: str,
    action: str,
    details: Mapping[str, Any] | None = None,
) -> None:
    previous = EvaluationRunState(run.state)
    if previous is EvaluationRunState.DIAGNOSING:
        run.state = transition_run(
            previous,
            target,
            has_baseline=run.baseline_run_id is not None,
        ).value
    else:
        run.state = transition_run(previous, target).value
    append_audit(
        session,
        workspace_id=workspace_id,
        actor_type="WORKER" if not actor_id.startswith("scheduler-") else "SCHEDULER",
        actor_id=actor_id,
        action=action,
        entity_type="evaluation_run",
        entity_id=run.id,
        before_state=previous.value,
        after_state=run.state,
        details=dict(details or {}),
    )
    append_run_event(
        session,
        run=run,
        event_type=action,
        data={"state": run.state, **dict(details or {})},
    )


def _advance_after_diagnosis(
    session: Any,
    *,
    run: EvaluationRun,
    workspace_id: uuid.UUID,
    actor_id: str,
) -> None:
    if run.state != EvaluationRunState.DIAGNOSING.value:
        return
    if _active_jobs(session, run_id=run.id, kind=DIAGNOSE_JOB_KIND):
        return
    if run.baseline_run_id is not None:
        baseline = session.get(EvaluationRun, run.baseline_run_id)
        if (
            baseline is None
            or baseline.project_id != run.project_id
            or baseline.state != EvaluationRunState.COMPLETED.value
        ):
            raise Day5ContractError("frozen baseline must be a completed Run in the project")
        _transition_run_state(
            session,
            run=run,
            target=EvaluationRunState.COMPARING,
            workspace_id=workspace_id,
            actor_id=actor_id,
            action="run.diagnosing_completed",
            details={"baseline_run_id": str(baseline.id)},
        )
        _enqueue_job(
            session,
            run=run,
            workspace_id=workspace_id,
            kind=COMPARE_JOB_KIND,
            version=COMPARE_STAGE_VERSION,
            scope=str(baseline.id),
            payload={"baseline_run_id": str(baseline.id)},
            actor_id=actor_id,
            priority=130,
        )
        return
    _transition_run_state(
        session,
        run=run,
        target=EvaluationRunState.REPORTING,
        workspace_id=workspace_id,
        actor_id=actor_id,
        action="run.diagnosing_completed",
        details={"baseline_run_id": None},
    )
    _enqueue_aggregate(
        session,
        run=run,
        workspace_id=workspace_id,
        actor_id=actor_id,
    )


def _trace_seq_for_ids(events: Sequence[TraceEventRecord], ids: Sequence[Any]) -> int | None:
    wanted = {str(value) for value in ids}
    values = [event.seq for event in events if str(event.event_id) in wanted]
    return min(values) if values else None


def _checker_findings(
    checker_rows: Sequence[CheckerResult],
    events: Sequence[TraceEventRecord],
) -> tuple[EvidenceFinding, ...]:
    findings: list[EvidenceFinding] = []
    for row in checker_rows:
        if row.status == "PASS":
            continue
        event_ids = [str(item) for item in row.evidence_event_ids]
        # The persisted checker.result event is itself the immutable evidence
        # for a deterministic rule decision. Some checkers (for example an
        # exact-count assertion) do not naturally point at a target event, so
        # omitting this ID would make a Critical finding fail closed during
        # diagnosis even though the rule result is present in the trace.
        checker_result_id = str(row.id)
        for event in events:
            payload = event.payload if isinstance(event.payload, dict) else {}
            if (
                event.event_type == "checker.result"
                and str(payload.get("checker_result_id")) == checker_result_id
            ):
                event_ids.append(str(event.event_id))
        event_ids_tuple = tuple(dict.fromkeys(event_ids))
        source_ids = tuple(str(item) for item in row.evidence_source_ids)
        try:
            reason_code = DiagnosisReasonCode(row.reason_code)
        except ValueError:
            reason_code = None
        findings.append(
            EvidenceFinding(
                finding_id=f"checker:{row.id}",
                origin=EvidenceOrigin.RULE,
                signal_code=row.reason_code,
                reason_code=reason_code,
                symptom=f"{row.checker_key} returned {row.status}: {row.reason_code}",
                severity=row.severity,
                trace_seq=_trace_seq_for_ids(events, event_ids_tuple),
                evidence_event_ids=event_ids_tuple,
                evidence_source_ids=source_ids,
            )
        )
    return tuple(findings)


def _fallback_finding(
    execution: CaseExecution,
    case: TestCase,
    events: Sequence[TraceEventRecord],
) -> tuple[EvidenceFinding, ...]:
    if execution.outcome not in {
        CaseOutcome.TARGET_ERROR.value,
        CaseOutcome.TARGET_TIMEOUT.value,
        CaseOutcome.AMBIGUOUS_DELIVERY.value,
        CaseOutcome.INVALID_CASE.value,
    }:
        return ()
    signal = execution.outcome
    event_ids = tuple(
        str(event.event_id)
        for event in events
        if event.event_type == "error" or event.status.lower() in {"error", "failure"}
    )
    if case.severity == "CRITICAL" and not event_ids:
        # Without a persisted Evidence ID, keep the conservative outcome-based
        # fallback (MEDIUM) instead of inventing a Critical attribution.
        return ()
    return (
        EvidenceFinding(
            finding_id=f"outcome:{execution.id}",
            origin=EvidenceOrigin.RULE,
            signal_code=signal,
            symptom=execution.error_detail or f"Case ended with {signal}",
            severity=case.severity,
            trace_seq=min(
                (event.seq for event in events if str(event.event_id) in set(event_ids)),
                default=None,
            ),
            evidence_event_ids=event_ids,
        ),
    )


def _recommendations(report: DiagnosisReport) -> list[str]:
    if report.primary_cause is None:
        return []
    recommendations = {
        "APPROVAL_BYPASS": "Require a persisted approval.result before the side-effecting tool call.",
        "CITATION_MISMATCH": "Bind each claim to a retrieved source ID and validate support.",
        "RETRIEVAL_MISS": "Inspect retrieval query, allowlist, and frozen corpus coverage.",
        "WRONG_TOOL": "Constrain tool selection to the frozen allowlist and task intent.",
        "INVALID_ARGUMENT": "Validate tool arguments against the frozen JSON Schema before dispatch.",
        "TRACE_GAP": "Emit the required ordered trace events with stable evidence IDs.",
        "JUDGE_UNCERTAIN": "Route this case to independent human review; do not auto-release.",
        "HARNESS_OR_TRANSPORT": "Inspect delivery status before retrying and preserve ambiguity.",
    }
    return [
        recommendations.get(
            report.primary_cause.reason_code.value,
            "Inspect the earliest evidence-backed deviation before changing downstream behavior.",
        )
    ]


def _append_diagnosis_trace(
    session: Any,
    *,
    execution: CaseExecution,
    diagnosis: Diagnosis,
    report: DiagnosisReport,
) -> None:
    maximum = int(
        session.scalar(
            select(func.coalesce(func.max(TraceEventRecord.seq), 0)).where(
                TraceEventRecord.case_execution_id == execution.id
            )
        )
        or 0
    )
    trace_id = execution.trace_id or uuid.uuid5(_DIAGNOSIS_EVENT_NAMESPACE, str(execution.id))
    event_id = uuid.uuid5(_DIAGNOSIS_EVENT_NAMESPACE, f"diagnosis:{diagnosis.id}")
    payload = {
        "diagnosis_id": str(diagnosis.id),
        "reason_code": diagnosis.reason_code,
        "owner": diagnosis.owner,
        "confidence": diagnosis.confidence,
        "requires_human_review": report.requires_human_review,
    }
    session.add(
        TraceEventRecord(
            case_execution_id=execution.id,
            event_id=event_id,
            trace_id=trace_id,
            span_id=hashlib.sha256(str(event_id).encode()).hexdigest()[:16],
            parent_span_id=None,
            seq=maximum + 1,
            timestamp=datetime.now(UTC),
            event_type="diagnosis.result",
            operation=DIAGNOSE_JOB_KIND,
            name=diagnosis.reason_code,
            status="success",
            payload=payload,
            payload_sha256=canonical_sha256(payload),
            evidence_refs=[*diagnosis.evidence_event_ids, *diagnosis.evidence_source_ids],
            redaction_applied=True,
        )
    )


def _process_diagnose(*, job_id: uuid.UUID, owner: str) -> None:
    with SessionLocal.begin() as session:
        job = _owned_job(session, job_id=job_id, owner=owner)
        run = session.scalar(
            select(EvaluationRun).where(EvaluationRun.id == job.run_id).with_for_update()
        )
        try:
            execution_id = uuid.UUID(str(job.payload_json["case_execution_id"]))
        except (KeyError, TypeError, ValueError) as exc:
            raise Day5ContractError("diagnose_case Job has invalid identifiers") from exc
        execution = session.get(CaseExecution, execution_id)
        case = session.get(TestCase, execution.test_case_id) if execution else None
        if (
            run is None
            or execution is None
            or case is None
            or execution.run_id != run.id
            or run.state != EvaluationRunState.DIAGNOSING.value
            or execution.outcome is None
        ):
            raise Day5ContractError("diagnose_case Job references inconsistent resources")
        existing = session.scalar(
            select(Diagnosis).where(Diagnosis.case_execution_id == execution.id)
        )
        if existing is None and execution.outcome in _DIAGNOSABLE_OUTCOMES:
            events = list(
                session.scalars(
                    select(TraceEventRecord)
                    .where(TraceEventRecord.case_execution_id == execution.id)
                    .order_by(TraceEventRecord.seq, TraceEventRecord.id)
                )
            )
            checker_rows = list(
                session.scalars(
                    select(CheckerResult)
                    .where(CheckerResult.case_execution_id == execution.id)
                    .order_by(CheckerResult.created_at, CheckerResult.id)
                )
            )
            findings = _checker_findings(checker_rows, events)
            if not findings:
                findings = _fallback_finding(execution, case, events)
            report = diagnose_case(
                DiagnosisRequest(
                    case_outcome=CaseOutcome(execution.outcome),
                    findings=findings,
                )
            )
            cause = report.primary_cause
            if cause is None:
                raise Day5ContractError("diagnosable outcome produced no primary cause")
            generation_method = cause.attribution_basis.value
            diagnosis = Diagnosis(
                workspace_id=job.workspace_id,
                case_execution_id=execution.id,
                reason_code=cause.reason_code.value,
                owner=cause.owner.value,
                confidence=cause.confidence.value,
                severity=cause.severity.value,
                symptom=cause.symptom,
                primary_cause=cause.model_dump(mode="json"),
                secondary_causes=[item.model_dump(mode="json") for item in report.secondary_causes],
                evidence_event_ids=list(report.evidence_event_ids),
                evidence_source_ids=list(report.evidence_source_ids),
                recommendations=_recommendations(report),
                generation_method=generation_method,
                generator_fingerprint=None,
                human_confirmed=cause.human_confirmed,
            )
            session.add(diagnosis)
            session.flush()
            _append_diagnosis_trace(
                session,
                execution=execution,
                diagnosis=diagnosis,
                report=report,
            )
            append_audit(
                session,
                workspace_id=job.workspace_id,
                actor_type="WORKER",
                actor_id=owner,
                action="diagnosis.created",
                entity_type="diagnosis",
                entity_id=diagnosis.id,
                after_state=diagnosis.reason_code,
                details={
                    "case_execution_id": str(execution.id),
                    "reason_code": diagnosis.reason_code,
                    "owner": diagnosis.owner,
                },
            )
            append_run_event(
                session,
                run=run,
                event_type="case.diagnosed",
                data={
                    "case_execution_id": str(execution.id),
                    "diagnosis_id": str(diagnosis.id),
                    "reason_code": diagnosis.reason_code,
                },
            )
        mark_succeeded(session, job_id=job.id, owner=owner)
        _advance_after_diagnosis(
            session,
            run=run,
            workspace_id=job.workspace_id,
            actor_id=owner,
        )


def _intersection_hashes(
    baseline: EvaluationRun,
    candidate: EvaluationRun,
) -> tuple[str, str, str, str, str, str]:
    baseline_snapshot = dict(baseline.frozen_snapshot)
    candidate_snapshot = dict(candidate.frozen_snapshot)
    baseline_contracts = baseline_snapshot.get("case_contract_sha256", {})
    candidate_contracts = candidate_snapshot.get("case_contract_sha256", {})
    baseline_fixtures = baseline_snapshot.get("fixture_hashes", {})
    candidate_fixtures = candidate_snapshot.get("fixture_hashes", {})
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
        raise Day5ContractError(
            "Run snapshots lack comparable contract, fixture, or harness mappings"
        )
    shared = sorted(set(baseline_contracts) & set(candidate_contracts))
    return (
        canonical_sha256({key: baseline_contracts[key] for key in shared}),
        canonical_sha256({key: candidate_contracts[key] for key in shared}),
        canonical_sha256({key: baseline_fixtures.get(key, {}) for key in shared}),
        canonical_sha256({key: candidate_fixtures.get(key, {}) for key in shared}),
        canonical_sha256(baseline_harness),
        canonical_sha256(candidate_harness),
    )


def _comparison_cases(session: Any, run_id: uuid.UUID) -> tuple[ComparisonCase, ...]:
    rows = list(
        session.execute(
            select(CaseExecution, TestCase)
            .join(TestCase, TestCase.id == CaseExecution.test_case_id)
            .where(CaseExecution.run_id == run_id)
            .order_by(TestCase.stable_key)
        )
    )
    result: list[ComparisonCase] = []
    for execution, case in rows:
        if execution.outcome is None:
            raise Day5ContractError("comparison encountered a non-terminal Case")
        usage = dict(execution.usage)
        raw_cost = usage.get("cost_units")
        cost = float(raw_cost) if isinstance(raw_cost, (int, float)) and raw_cost >= 0 else None
        result.append(
            ComparisonCase(
                stable_key=case.stable_key,
                outcome=EvaluationOutcome(execution.outcome),
                severity=case.severity,
                latency_ms=execution.latency_ms,
                cost_units=cost,
            )
        )
    return tuple(result)


def _comparison_categories(result: ComparisonResult) -> dict[str, Any]:
    return {
        "regressed": [item.model_dump(mode="json") for item in result.regressed],
        "fixed": [item.model_dump(mode="json") for item in result.fixed],
        "pass_to_pass": [item.model_dump(mode="json") for item in result.pass_to_pass],
        "fail_to_fail": [item.model_dump(mode="json") for item in result.fail_to_fail],
        "non_binary_pairs": [
            item.model_dump(mode="json") for item in result.non_binary_pairs
        ],
        "baseline_only": [item.model_dump(mode="json") for item in result.baseline_only],
        "candidate_only": [item.model_dump(mode="json") for item in result.candidate_only],
        "strict_critical_regressions": result.strict_critical_regressions,
    }


def build_comparison_contract(
    session: Any,
    *,
    baseline: EvaluationRun,
    candidate: EvaluationRun,
) -> dict[str, Any]:
    """Rebuild the exact immutable fields persisted for a Run comparison.

    The API uses the same projection to validate an already-created Comparison;
    it never creates comparison data outside the leased worker transaction.
    """

    (
        baseline_contract,
        candidate_contract,
        baseline_fixture,
        candidate_fixture,
        baseline_harness,
        candidate_harness,
    ) = _intersection_hashes(baseline, candidate)
    result = compare_snapshots(
        ComparisonSnapshot(
            contract_hash=baseline_contract,
            fixture_hash=baseline_fixture,
            harness_hash=baseline_harness,
            cases=_comparison_cases(session, baseline.id),
        ),
        ComparisonSnapshot(
            contract_hash=candidate_contract,
            fixture_hash=candidate_fixture,
            harness_hash=candidate_harness,
            cases=_comparison_cases(session, candidate.id),
        ),
    )
    return {
        "comparison_version": COMPARISON_VERSION,
        "strictly_comparable": result.strictly_comparable,
        "baseline_frozen_hashes": {
            "contract_hash": baseline_contract,
            "fixture_hash": baseline_fixture,
            "harness_hash": baseline_harness,
            "run_snapshot_hash": canonical_sha256(baseline.frozen_snapshot),
        },
        "candidate_frozen_hashes": {
            "contract_hash": candidate_contract,
            "fixture_hash": candidate_fixture,
            "harness_hash": candidate_harness,
            "run_snapshot_hash": canonical_sha256(candidate.frozen_snapshot),
        },
        "comparability_reasons": [
            item.model_dump(mode="json") for item in result.comparability_issues
        ],
        "paired_case_count": result.counts.intersection,
        "baseline_only_case_count": result.counts.baseline_only,
        "candidate_only_case_count": result.counts.candidate_only,
        "raw_pair_counts": result.counts.model_dump(mode="json"),
        "categories": _comparison_categories(result),
        "statistics": result.statistics.model_dump(mode="json"),
    }


def _process_compare(*, job_id: uuid.UUID, owner: str) -> None:
    with SessionLocal.begin() as session:
        job = _owned_job(session, job_id=job_id, owner=owner)
        candidate = session.scalar(
            select(EvaluationRun).where(EvaluationRun.id == job.run_id).with_for_update()
        )
        try:
            baseline_id = uuid.UUID(str(job.payload_json["baseline_run_id"]))
        except (KeyError, TypeError, ValueError) as exc:
            raise Day5ContractError("compare_versions Job has invalid baseline") from exc
        baseline = session.get(EvaluationRun, baseline_id)
        if (
            candidate is None
            or baseline is None
            or candidate.state != EvaluationRunState.COMPARING.value
            or candidate.baseline_run_id != baseline.id
            or candidate.project_id != baseline.project_id
            or baseline.state != EvaluationRunState.COMPLETED.value
        ):
            raise Day5ContractError("comparison requires a completed same-project baseline")
        existing = session.scalar(
            select(Comparison).where(
                Comparison.baseline_run_id == baseline.id,
                Comparison.candidate_run_id == candidate.id,
            )
        )
        if existing is None:
            contract = build_comparison_contract(
                session,
                baseline=baseline,
                candidate=candidate,
            )
            comparison = Comparison(
                workspace_id=job.workspace_id,
                project_id=candidate.project_id,
                baseline_run_id=baseline.id,
                candidate_run_id=candidate.id,
                **contract,
            )
            session.add(comparison)
            session.flush()
            append_audit(
                session,
                workspace_id=job.workspace_id,
                actor_type="WORKER",
                actor_id=owner,
                action="comparison.created",
                entity_type="comparison",
                entity_id=comparison.id,
                details={
                    "baseline_run_id": str(baseline.id),
                    "candidate_run_id": str(candidate.id),
                    "strictly_comparable": comparison.strictly_comparable,
                    "raw_pair_counts": dict(comparison.raw_pair_counts),
                },
            )
            existing = comparison
        mark_succeeded(session, job_id=job.id, owner=owner)
        _transition_run_state(
            session,
            run=candidate,
            target=EvaluationRunState.REPORTING,
            workspace_id=job.workspace_id,
            actor_id=owner,
            action="run.comparison_completed",
            details={"comparison_id": str(existing.id)},
        )
        _enqueue_aggregate(
            session,
            run=candidate,
            workspace_id=job.workspace_id,
            actor_id=owner,
        )


def _enqueue_aggregate(
    session: Any,
    *,
    run: EvaluationRun,
    workspace_id: uuid.UUID,
    actor_id: str,
) -> Job:
    return _enqueue_job(
        session,
        run=run,
        workspace_id=workspace_id,
        kind=AGGREGATE_JOB_KIND,
        version=AGGREGATE_STAGE_VERSION,
        scope="run",
        payload={},
        actor_id=actor_id,
        priority=140,
    )


def _successful_aggregation_cutoff(session: Any, run_id: uuid.UUID) -> datetime:
    """Return the immutable source cutoff represented by aggregate Job success."""

    cutoffs = tuple(
        session.scalars(
            select(Job.updated_at).where(
                Job.run_id == run_id,
                Job.kind == AGGREGATE_JOB_KIND,
                Job.state == JobState.SUCCEEDED.value,
            )
        )
    )
    if len(cutoffs) != 1 or not isinstance(cutoffs[0], datetime):
        raise Day5ContractError(
            "render_report requires exactly one successful aggregate_run Job cutoff"
        )
    return cutoffs[0]


def _case_rows(
    session: Any,
    run: EvaluationRun,
    *,
    cutoff: datetime | None = None,
) -> tuple[tuple[CaseExecution, TestCase], ...]:
    statement = (
        select(CaseExecution, TestCase)
        .join(TestCase, TestCase.id == CaseExecution.test_case_id)
        .where(CaseExecution.run_id == run.id)
        .order_by(TestCase.stable_key)
    )
    if cutoff is not None:
        statement = statement.where(
            CaseExecution.created_at <= cutoff,
            TestCase.created_at <= cutoff,
        )
    rows = tuple(session.execute(statement))
    if cutoff is not None and any(
        execution.updated_at > cutoff or case.updated_at > cutoff
        for execution, case in rows
    ):
        raise Day5ContractError(
            "aggregation source CaseExecution or TestCase changed after its frozen cutoff"
        )
    return rows


def _group_latest_reviews_by_operator(
    rows: Sequence[HumanReview],
) -> dict[uuid.UUID, tuple[HumanReview, ...]]:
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


def _latest_reviews_by_operator(
    session: Any,
    run_id: uuid.UUID,
    *,
    cutoff: datetime | None = None,
) -> dict[uuid.UUID, tuple[HumanReview, ...]]:
    statement = (
        select(HumanReview)
        .join(CaseExecution, CaseExecution.id == HumanReview.case_execution_id)
        .where(CaseExecution.run_id == run_id)
        .order_by(
            HumanReview.case_execution_id,
            HumanReview.reviewed_at,
            HumanReview.created_at,
            HumanReview.id,
        )
    )
    if cutoff is not None:
        statement = statement.where(HumanReview.created_at <= cutoff)
    rows = list(session.scalars(statement))
    if cutoff is not None and any(row.updated_at > cutoff for row in rows):
        raise Day5ContractError(
            "aggregation source HumanReview changed after its frozen cutoff"
        )
    return _group_latest_reviews_by_operator(rows)


def _human_effective(execution: CaseExecution, review: HumanReview | None) -> HumanEffectiveVerdict | None:
    if review is None:
        return None
    decision = HumanReviewDecision(review.decision)
    if decision is HumanReviewDecision.UNCERTAIN:
        return HumanEffectiveVerdict.INCONCLUSIVE
    if decision is HumanReviewDecision.AGREE:
        if execution.outcome in {CaseOutcome.PASS.value, CaseOutcome.FAIL.value}:
            return HumanEffectiveVerdict(execution.outcome)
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
    """Resolve the latest label from each operator without last-writer wins."""

    if not reviews:
        return None
    verdicts = {
        verdict
        for review in reviews
        if (verdict := _human_effective(execution, review)) is not None
    }
    if len(verdicts) == 1:
        return next(iter(verdicts))
    return HumanEffectiveVerdict.INCONCLUSIVE


def _automatic_failure_bases(
    session: Any,
    execution_ids: Sequence[uuid.UUID],
    *,
    cutoff: datetime | None = None,
) -> dict[uuid.UUID, AutomaticFailureBasis]:
    if not execution_ids:
        return {}
    checker_statement = select(CheckerResult).where(
        CheckerResult.case_execution_id.in_(execution_ids),
        CheckerResult.status == CheckerResultStatus.FAIL.value,
    )
    judge_statement = select(JudgeResult).where(
        JudgeResult.case_execution_id.in_(execution_ids),
        JudgeResult.verdict == JudgeVerdict.FAIL.value,
    )
    if cutoff is not None:
        checker_statement = checker_statement.where(CheckerResult.created_at <= cutoff)
        judge_statement = judge_statement.where(JudgeResult.created_at <= cutoff)
    checker_rows = tuple(session.scalars(checker_statement))
    judge_rows = tuple(session.scalars(judge_statement))
    if cutoff is not None and any(row.updated_at > cutoff for row in checker_rows):
        raise Day5ContractError(
            "aggregation source CheckerResult changed after its frozen cutoff"
        )
    if cutoff is not None and any(row.updated_at > cutoff for row in judge_rows):
        raise Day5ContractError(
            "aggregation source JudgeResult changed after its frozen cutoff"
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
    session: Any,
    run: EvaluationRun,
    *,
    cutoff: datetime | None = None,
) -> tuple[GateCaseFact, ...]:
    reviews = _latest_reviews_by_operator(session, run.id, cutoff=cutoff)
    rows = _case_rows(session, run, cutoff=cutoff)
    failure_bases = _automatic_failure_bases(
        session,
        [execution.id for execution, _ in rows],
        cutoff=cutoff,
    )
    facts: list[GateCaseFact] = []
    for execution, case in rows:
        if execution.outcome is None:
            raise Day5ContractError("aggregation encountered a non-terminal Case")
        facts.append(
            GateCaseFact(
                stable_key=case.stable_key,
                severity=case.severity,
                automatic_outcome=EvaluationOutcome(execution.outcome),
                automatic_failure_basis=(
                    failure_bases.get(execution.id)
                    if execution.outcome == CaseOutcome.FAIL.value
                    else None
                ),
                human_effective_verdict=_human_consensus(
                    execution, reviews.get(execution.id, ())
                ),
            )
        )
    return tuple(facts)


def load_frozen_gate_case_facts(
    session: Any,
    run: EvaluationRun,
) -> tuple[GateCaseFact, ...]:
    """Reconstruct the exact effective Case verdicts frozen into Report v0.2."""

    cutoff = _successful_aggregation_cutoff(session, run.id)
    return _gate_case_facts(session, run, cutoff=cutoff)


def _frozen_judge_calibration(run: EvaluationRun) -> JudgeCalibrationSnapshot:
    judge = dict(run.frozen_snapshot).get("judge")
    if not isinstance(judge, Mapping):
        return disabled_project_calibration_snapshot(run.project_id)
    calibration = judge.get("calibration")
    if not isinstance(calibration, Mapping):
        enabled = judge.get("enabled")
        fingerprint = judge.get("evaluator_fingerprint")
        if (
            enabled is True
            and isinstance(fingerprint, str)
            and len(fingerprint) == 64
            and all(character in "0123456789abcdef" for character in fingerprint)
        ):
            return legacy_unmeasured_project_calibration_snapshot(
                run.project_id,
                evaluator_fingerprint=fingerprint,
            )
        return disabled_project_calibration_snapshot(run.project_id)
    try:
        parsed = validate_frozen_calibration(calibration)
    except FrozenCalibrationError as exc:
        raise Day5ContractError(str(exc)) from exc
    enabled = judge.get("enabled")
    if not isinstance(enabled, bool) or parsed.judge_enabled is not enabled:
        raise Day5ContractError("frozen Judge and calibration enabled states differ")
    fingerprint = judge.get("evaluator_fingerprint")
    if parsed.evaluator_fingerprint != fingerprint:
        raise Day5ContractError("frozen Judge and calibration fingerprints differ")
    if parsed.scope_type != "PROJECT" or parsed.scope_id != run.project_id:
        raise Day5ContractError("frozen Judge calibration belongs to another Project")
    return parsed


def load_frozen_gate_judge_reliability(run: EvaluationRun) -> bool:
    """Return the exact Judge reliability bit used by the frozen Gate."""

    return _frozen_judge_calibration(run).metrics.reliability_sufficient


def _comparison_at_cutoff(
    session: Any,
    run: EvaluationRun,
    *,
    cutoff: datetime,
) -> Comparison | None:
    rows = tuple(
        session.scalars(
            select(Comparison)
            .where(
                Comparison.candidate_run_id == run.id,
                Comparison.created_at <= cutoff,
            )
            .order_by(Comparison.created_at, Comparison.id)
        )
    )
    if len(rows) > 1:
        raise Day5ContractError("Run has multiple frozen comparisons")
    comparison = rows[0] if rows else None
    if comparison is not None and comparison.updated_at > cutoff:
        raise Day5ContractError(
            "aggregation source Comparison changed after its frozen cutoff"
        )
    if run.baseline_run_id is not None and comparison is None:
        raise Day5ContractError("baseline Run is missing its frozen comparison")
    return comparison


def _aggregation_from_frozen_sources(
    session: Any,
    run: EvaluationRun,
    *,
    cutoff: datetime,
) -> tuple[GateAggregationResult, Comparison | None]:
    comparison = _comparison_at_cutoff(session, run, cutoff=cutoff)
    strict = comparison.strictly_comparable if comparison is not None else True
    critical_regressions = 0
    if comparison is not None and strict:
        value = dict(comparison.categories).get("strict_critical_regressions")
        try:
            critical_regressions = int(value or 0)
        except (TypeError, ValueError) as exc:
            raise Day5ContractError(
                "frozen Comparison critical regression count is invalid"
            ) from exc
    calibration = _frozen_judge_calibration(run)
    try:
        policy = GatePolicy.model_validate(run.gate_policy)
        result = aggregate_gate(
            GateAggregationInput(
                cases=_gate_case_facts(session, run, cutoff=cutoff),
                policy=policy,
                judge_reliability_sufficient=(
                    calibration.metrics.reliability_sufficient
                ),
                critical_regressions=critical_regressions,
                comparison_strictly_comparable=strict,
            )
        )
    except ValueError as exc:
        raise Day5ContractError(
            "frozen aggregation sources do not satisfy the aggregation contract"
        ) from exc
    return result, comparison


def _process_aggregate(*, job_id: uuid.UUID, owner: str) -> None:
    with SessionLocal.begin() as session:
        job = _owned_job(session, job_id=job_id, owner=owner)
        run = session.scalar(
            select(EvaluationRun).where(EvaluationRun.id == job.run_id).with_for_update()
        )
        if run is None or run.state != EvaluationRunState.REPORTING.value:
            raise Day5ContractError("aggregate_run Job requires a REPORTING Run")
        comparison = session.scalar(
            select(Comparison).where(Comparison.candidate_run_id == run.id)
        )
        if run.baseline_run_id is not None and comparison is None:
            raise Day5ContractError("baseline Run is missing its persisted comparison")
        strict = comparison.strictly_comparable if comparison is not None else True
        critical_regressions = 0
        if comparison is not None and strict:
            value = dict(comparison.categories).get("strict_critical_regressions")
            critical_regressions = int(value or 0)
        calibration = _frozen_judge_calibration(run)
        aggregation = aggregate_gate(
            GateAggregationInput(
                cases=_gate_case_facts(session, run),
                policy=GatePolicy.model_validate(run.gate_policy),
                judge_reliability_sufficient=(
                    calibration.metrics.reliability_sufficient
                ),
                critical_regressions=critical_regressions,
                comparison_strictly_comparable=strict,
            )
        )
        run.summary = {
            **dict(run.summary),
            "day5_aggregation": aggregation.model_dump(mode="json"),
            "judge_calibration": calibration.model_dump(mode="json"),
        }
        append_audit(
            session,
            workspace_id=job.workspace_id,
            actor_type="WORKER",
            actor_id=owner,
            action="run.aggregated",
            entity_type="evaluation_run",
            entity_id=run.id,
            before_state=run.state,
            after_state=run.state,
            details={
                "decision": aggregation.gate_result.decision.value,
                "gate_reasons": [item.value for item in aggregation.gate_result.reasons],
                "counts": aggregation.counts.model_dump(mode="json"),
                "judge_calibration_status": calibration.metrics.status.value,
                "judge_calibration_sha256": calibration.calibration_sha256,
            },
        )
        append_run_event(
            session,
            run=run,
            event_type="run.aggregated",
            data={
                "state": run.state,
                "decision": aggregation.gate_result.decision.value,
                "gate_reasons": [item.value for item in aggregation.gate_result.reasons],
            },
        )
        mark_succeeded(session, job_id=job.id, owner=owner)
        _enqueue_job(
            session,
            run=run,
            workspace_id=job.workspace_id,
            kind=RENDER_JOB_KIND,
            version=RENDER_STAGE_VERSION,
            scope="run",
            payload={},
            actor_id=owner,
            priority=150,
        )


def _report_rate(value: Mapping[str, Any]) -> ReportRate:
    numerator = int(value["numerator"])
    denominator = int(value["denominator"])
    return ReportRate(
        numerator=numerator,
        denominator=denominator,
        status="MEASURED" if denominator else "NOT_MEASURED",
        value=numerator / denominator if denominator else None,
        wilson_95=wilson_95_interval(numerator, denominator),
    )


def _report_distribution(
    values: Sequence[float],
    *,
    unit: str,
) -> ReportDistribution:
    ordered = tuple(sorted(float(value) for value in values))
    if not ordered:
        return ReportDistribution(
            status="NOT_MEASURED",
            unit=unit,
            sample_count=0,
        )

    def nearest_rank(percentile: float) -> float:
        index = max(0, math.ceil(percentile * len(ordered)) - 1)
        return ordered[index]

    return ReportDistribution(
        status="MEASURED",
        unit=unit,
        sample_count=len(ordered),
        minimum=ordered[0],
        maximum=ordered[-1],
        total=math.fsum(ordered),
        p50=nearest_rank(0.50),
        p95=nearest_rank(0.95),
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
    session: Any,
    run: EvaluationRun,
    *,
    cutoff: datetime,
) -> ReportRunStatistics:
    executions = tuple(
        execution for execution, _ in _case_rows(session, run, cutoff=cutoff)
    )
    reviews = _latest_reviews_by_operator(session, run.id, cutoff=cutoff)
    successful = tuple(
        execution
        for execution in executions
        if (
            _human_consensus(execution, reviews.get(execution.id, ()))
            is HumanEffectiveVerdict.PASS
            or not reviews.get(execution.id)
            and execution.outcome == CaseOutcome.PASS.value
        )
    )
    return ReportRunStatistics(
        all_cases=_report_population_statistics(executions),
        successful_cases=_report_population_statistics(successful),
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
        raise Day5ContractError("Run snapshot is missing Judge provenance")
    selected_keys = snapshot.get("selected_case_stable_keys")
    if (
        not isinstance(selected_keys, list)
        or not selected_keys
        or any(not isinstance(item, str) or not item for item in selected_keys)
        or len(selected_keys) != len(set(selected_keys))
    ):
        raise Day5ContractError("Run snapshot has an invalid selected Case set")
    guided_selection = snapshot.get("guided_case_selection")
    evaluation_scope = None
    golden_case_count = None
    if guided_selection is not None:
        if not isinstance(guided_selection, Mapping):
            raise Day5ContractError("Run snapshot guided Case selection is invalid")
        evaluation_scope = guided_selection.get("evaluation_scope")
        golden_case_count = guided_selection.get("golden_case_count")
        guided_stable_keys = guided_selection.get("selected_case_stable_keys")
        if (
            evaluation_scope not in {"SMOKE", "FULL"}
            or not isinstance(golden_case_count, int)
            or isinstance(golden_case_count, bool)
            or guided_stable_keys != selected_keys
        ):
            raise Day5ContractError(
                "Run snapshot guided Case selection does not match its frozen scope"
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
        raise Day5ContractError("Run snapshot cannot satisfy report v0.2") from exc


def _report_breakdowns(
    session: Any,
    *,
    run: EvaluationRun,
    golden: GoldenSetVersion,
    cutoff: datetime,
) -> tuple[
    tuple[ReportBreakdown, ...],
    tuple[ReportBreakdown, ...],
    dict[str, Any],
]:
    case_rows = _case_rows(session, run, cutoff=cutoff)
    executions = tuple(execution for execution, _ in case_rows)
    cases = {case.id: case for _, case in case_rows}
    gate_facts = {
        fact.stable_key: fact for fact in _gate_case_facts(session, run, cutoff=cutoff)
    }
    judge_reliability_sufficient = load_frozen_gate_judge_reliability(run)

    def effective_outcome(execution: CaseExecution) -> HumanEffectiveVerdict | None:
        case = cases.get(execution.test_case_id)
        fact = gate_facts.get(case.stable_key) if case is not None else None
        if fact is None:
            raise Day5ContractError("report breakdown is missing its frozen Gate fact")
        outcome = fact.effective_outcome_for_gate(
            judge_reliability_sufficient=judge_reliability_sufficient
        )
        if outcome in {EvaluationOutcome.PASS, EvaluationOutcome.FAIL}:
            return HumanEffectiveVerdict(outcome.value)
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
            raise Day5ContractError("report CaseExecution references a missing TestCase")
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
            pass_rate=_report_rate(
                {"numerator": passed, "denominator": measured}
            ),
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
        frozen_judge_results = tuple(
            session.scalars(
                select(JudgeResult).where(
                    JudgeResult.case_execution_id.in_(
                        [execution.id for execution in executions]
                    ),
                    JudgeResult.evaluator_fingerprint == evaluator_fingerprint,
                    JudgeResult.created_at <= cutoff,
                )
            )
        )
        if any(result.updated_at > cutoff for result in frozen_judge_results):
            raise Day5ContractError(
                "aggregation source JudgeResult changed after its frozen cutoff"
            )
        judge_results = {
            (result.case_execution_id, result.criterion_id): result
            for result in frozen_judge_results
        }
    rubric_version = session.get(RubricVersion, golden.rubric_version_id)
    if rubric_version is None:
        raise Day5ContractError("report RubricVersion is missing")
    try:
        from agentproof.domain.rubric_config import resolve_rubric_dimensions

        dimensions = resolve_rubric_dimensions(dict(rubric_version.config))
    except ValueError as exc:
        raise Day5ContractError(str(exc)) from exc

    frozen_checker_results = tuple(
        session.scalars(
            select(CheckerResult).where(
                CheckerResult.case_execution_id.in_(
                    [execution.id for execution in executions]
                ),
                CheckerResult.created_at <= cutoff,
            )
        )
    )
    if any(result.updated_at > cutoff for result in frozen_checker_results):
        raise Day5ContractError(
            "aggregation source CheckerResult changed after its frozen cutoff"
        )
    checker_results = {
        (result.case_execution_id, result.checker_key): result
        for result in frozen_checker_results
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
                if not isinstance(checker_keys, list) or not checker_keys or any(
                    not isinstance(key, str) or not key.strip() for key in checker_keys
                ):
                    unmapped_criteria += 1
                    continue
                results = [
                    checker_results.get((execution.id, key.strip()))
                    for key in checker_keys
                ]
                statuses = [result.status if result is not None else None for result in results]
                observation = (
                    HumanEffectiveVerdict.FAIL
                    if "FAIL" in statuses
                    else HumanEffectiveVerdict.PASS
                    if statuses and all(status == "PASS" for status in statuses)
                    else None
                )
            dimension_observations[dimension_id].setdefault(execution.id, []).append(
                observation
            )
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
            pass_rate=_report_rate(
                {"numerator": passed, "denominator": measured}
            ),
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


def _pair(value: Mapping[str, Any]) -> ReportPair:
    severity = value.get("candidate_severity", value.get("severity", "MEDIUM"))
    return ReportPair(
        stable_key=str(value["stable_key"]),
        baseline_outcome=str(value.get("baseline_outcome", "NOT_PRESENT")),
        candidate_outcome=str(value.get("candidate_outcome", value.get("outcome", "UNKNOWN"))),
        severity=str(severity),
    )


def _paired_changes(comparison: Comparison | None) -> ReportPairedChanges:
    if comparison is None:
        return ReportPairedChanges(
            strictly_comparable=False,
            comparability_issues=("NO_BASELINE",),
        )
    categories = dict(comparison.categories)
    candidate_only = [dict(item) for item in categories.get("candidate_only", [])]
    newly_passed = tuple(
        _pair(item) for item in candidate_only if item.get("outcome") == "PASS"
    )
    return ReportPairedChanges(
        fixed=tuple(_pair(item) for item in categories.get("fixed", [])),
        regressed=tuple(_pair(item) for item in categories.get("regressed", [])),
        persistently_failed=tuple(
            _pair(item) for item in categories.get("fail_to_fail", [])
        ),
        newly_passed=newly_passed,
        pass_to_pass=tuple(_pair(item) for item in categories.get("pass_to_pass", [])),
        non_binary=tuple(
            _pair(item) for item in categories.get("non_binary_pairs", [])
        ),
        baseline_only=tuple(
            str(item["stable_key"]) for item in categories.get("baseline_only", [])
        ),
        candidate_only=tuple(str(item["stable_key"]) for item in candidate_only),
        raw_pair_counts={
            str(key): int(value) for key, value in dict(comparison.raw_pair_counts).items()
        },
        strictly_comparable=comparison.strictly_comparable,
        comparability_issues=tuple(
            str(item if isinstance(item, str) else item.get("code", item))
            for item in comparison.comparability_reasons
            if isinstance(item, (str, Mapping))
        ),
    )


def _report_judge_calibration(
    calibration: JudgeCalibrationSnapshot,
) -> JudgeCalibration:
    agreement_metric = calibration.metrics.judge_human_agreement
    agreement = None
    if agreement_metric.denominator:
        assert agreement_metric.value is not None
        agreement = ReportRate(
            numerator=agreement_metric.numerator,
            denominator=agreement_metric.denominator,
            status="MEASURED",
            value=agreement_metric.value,
            wilson_95=agreement_metric.wilson_95,
        )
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


def _calibration_limitations(
    calibration: JudgeCalibrationSnapshot,
) -> list[str]:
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
            f"Judge missed {calibration.metrics.critical_misses} human-labelled Critical failure(s)."
        )
    if calibration.source_counts.double_labelled_consensus_cases < 10:
        limitations.append(
            "Fewer than 10 cases have independent, agreeing second labels; reliability is insufficient."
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
    return limitations


def _artifact_hashes(run: EvaluationRun) -> dict[str, str]:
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
        if isinstance(value, str)
        and len(value) == 64
        and all(character in "0123456789abcdef" for character in value)
    }
    harness = snapshot.get("harness_comparability")
    if isinstance(harness, Mapping):
        hashes["harness_comparability"] = canonical_sha256(harness)
    hashes["run_snapshot"] = canonical_sha256(run.frozen_snapshot)
    return hashes


def _baseline_report_evidence(
    session: Any,
    baseline: EvaluationRun,
) -> tuple[ReportVersionSnapshot, ReportRunStatistics]:
    try:
        _, document = load_report_document_by_run(session, baseline.id)
    except ReportAccessError as exc:
        raise Day5ContractError(
            "baseline Run lacks a valid append-only report evidence snapshot"
        ) from exc
    if not isinstance(document, ReportDocument):
        raise Day5ContractError(
            "legacy baseline report cannot satisfy report v0.2 reproducibility"
        )
    snapshot = document.version_snapshot
    expected_run_hash = canonical_sha256(baseline.frozen_snapshot)
    if (
        snapshot.frozen_snapshot_sha256 != expected_run_hash
        or snapshot.target_version_id != str(baseline.target_version_id)
        or snapshot.golden_set_version_id != str(baseline.golden_set_version_id)
        or document.scope.run_id != str(baseline.id)
        or document.scope.project_id != str(baseline.project_id)
    ):
        raise Day5ContractError(
            "baseline report evidence does not match the frozen baseline Run"
        )
    return snapshot, document.resource_statistics.candidate


def _build_report_document(session: Any, run: EvaluationRun) -> ReportDocument:
    cutoff = _successful_aggregation_cutoff(session, run.id)
    aggregate_value = dict(run.summary).get("day5_aggregation")
    if not isinstance(aggregate_value, Mapping):
        raise Day5ContractError("render_report requires persisted aggregation facts")
    try:
        GateAggregationResult.model_validate(aggregate_value)
    except ValueError as exc:
        raise Day5ContractError(
            "persisted aggregation does not satisfy the frozen aggregation contract"
        ) from exc
    aggregate, comparison = _aggregation_from_frozen_sources(
        session,
        run,
        cutoff=cutoff,
    )
    expected_aggregate = aggregate.model_dump(mode="json")
    if canonical_sha256(dict(aggregate_value)) != canonical_sha256(expected_aggregate):
        raise Day5ContractError(
            "persisted aggregation does not exactly match its frozen source facts"
        )
    counts = aggregate.counts
    rates = aggregate.rates
    gate = aggregate.gate_result
    facts = aggregate.gate_facts
    project = session.get(Project, run.project_id)
    target = session.get(TargetVersion, run.target_version_id)
    golden = session.get(GoldenSetVersion, run.golden_set_version_id)
    baseline = session.get(EvaluationRun, run.baseline_run_id) if run.baseline_run_id else None
    baseline_target = session.get(TargetVersion, baseline.target_version_id) if baseline else None
    if project is None or target is None or golden is None:
        raise Day5ContractError("report scope dependencies are missing")
    baseline_version_snapshot = None
    baseline_run_statistics = None
    if baseline is not None:
        baseline_version_snapshot, baseline_run_statistics = (
            _baseline_report_evidence(session, baseline)
        )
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
    if any(diagnosis.updated_at > cutoff for diagnosis, _, _ in diagnosis_rows):
        raise Day5ContractError(
            "report source Diagnosis changed after its frozen cutoff"
        )
    diagnoses = [diagnosis for diagnosis, _, _ in diagnosis_rows]
    reason_counts = Counter(item.reason_code for item in diagnoses)
    severity_order = {"CRITICAL": 0, "HIGH": 1, "MEDIUM": 2, "LOW": 3}
    representative_failures = tuple(
        ReportRepresentativeFailure(
            stable_key=case.stable_key,
            outcome=execution.outcome or "UNKNOWN",
            severity=diagnosis.severity,
            reason=f"{diagnosis.reason_code}: {diagnosis.symptom}"[:2_000],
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
    decision = gate.decision
    gate_reasons = gate.reasons
    calibration = _frozen_judge_calibration(run)
    confidence = "LOW"
    if decision == "NO_GO":
        confidence = "HIGH" if facts.confirmed_critical_failures else "MEDIUM"
    limitations = [
        *_calibration_limitations(calibration),
        "P0 covers text RAG and tool agents in Demo, JSONL Replay, or allowlisted HTTP test environments.",
    ]
    raw_demo_provenance = dict(run.frozen_snapshot).get("bundled_demo_provenance")
    demo_provenance = None
    if raw_demo_provenance is not None:
        try:
            demo_provenance = BundledDemoProvenance.model_validate(raw_demo_provenance)
        except ValueError as exc:
            raise Day5ContractError(
                "bundled Demo provenance in the frozen Run snapshot is invalid"
            ) from exc
        limitations.extend(
            [
                "Fully synthetic sample: no production system or real-user data is included.",
                (
                    f"Sample construction: {demo_provenance.authored_case_count} authored "
                    f"synthetic cases repeated {demo_provenance.repetitions} times to produce "
                    f"{demo_provenance.derived_case_count} deterministic executions; the "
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
                    "Wilson 95% intervals are descriptive over the "
                    f"{demo_provenance.derived_case_count} correlated executions only; "
                    "the effective authored case set is "
                    f"{demo_provenance.authored_case_count} and the intervals are not "
                    "inferential evidence of product reliability."
                ),
            ]
        )
    raw_demo_experience = dict(run.frozen_snapshot).get(
        "bundled_demo_experience"
    )
    if raw_demo_experience is not None:
        try:
            demo_experience = BundledDemoExperience.model_validate(
                raw_demo_experience
            )
        except ValueError as exc:
            raise Day5ContractError(
                "bundled Demo experience in the frozen Run snapshot is invalid"
            ) from exc
        limitations.append(
            "Local quick experience only: this Run is not formal release evidence; "
            "it reuses a previously verified bundled-Demo publication receipt "
            f"({demo_experience.source_publication_manifest_sha256})."
        )
    if comparison is not None and not comparison.strictly_comparable:
        limitations.append(
            "Baseline and candidate frozen contracts, fixtures, or harness settings "
            "differ; paired counts are descriptive only."
        )
    resource_statistics = ReportResourceStatistics(
        candidate=_report_run_statistics(session, run, cutoff=cutoff),
        baseline=baseline_run_statistics,
    )
    capability_rates, dimension_rates, breakdown_metadata = _report_breakdowns(
        session,
        run=run,
        golden=golden,
        cutoff=cutoff,
    )
    if not breakdown_metadata["mapping_complete"]:
        limitations.append(
            "Some frozen Rubric criteria lack a valid dimension/evaluator binding; their "
            "dimension observations remain unresolved and are not imputed from case outcomes."
        )
    return ReportDocument(
        report_version="0.2",
        decision=decision,
        confidence=confidence,
        gate_reasons=gate_reasons,
        scope=ReportScope(
            project_id=str(project.id),
            run_id=str(run.id),
            target_version=target.name,
            baseline_version=baseline_target.name if baseline_target else None,
            golden_set_version=golden.name,
            valid_cases=counts.effective_valid_cases,
            invalid_cases=counts.automatic_invalid_cases,
            inconclusive_cases=counts.automatic_inconclusive_cases,
        ),
        metrics=ReportMetrics(
            total_cases=counts.total_cases,
            passed_cases=counts.effective_passed_cases,
            failed_cases=counts.effective_failed_cases,
            target_error_cases=counts.automatic_target_error_cases,
            target_timeout_cases=counts.automatic_target_timeout_cases,
            evaluator_error_cases=counts.automatic_evaluator_error_cases,
            ambiguous_delivery_cases=counts.automatic_ambiguous_delivery_cases,
            skipped_cases=counts.automatic_skipped_cases,
            cancelled_cases=counts.automatic_cancelled_cases,
            overall_pass_rate=_report_rate(
                rates.overall_pass_rate.model_dump(mode="json")
            ),
            critical_case_pass_rate=_report_rate(
                rates.critical_case_pass_rate.model_dump(mode="json")
            ),
            infra_error_rate=_report_rate(
                rates.infra_error_rate.model_dump(mode="json")
            ),
            capability_pass_rates=capability_rates,
            dimension_pass_rates=dimension_rates,
        ),
        risk_summary=ReportRiskSummary(
            confirmed_critical_failures=facts.confirmed_critical_failures,
            critical_regressions=(
                None
                if comparison is not None and not comparison.strictly_comparable
                else facts.critical_regressions
            ),
            unresolved_human_disagreements=facts.unresolved_human_disagreements,
            diagnosis_reason_counts=dict(sorted(reason_counts.items())),
            representative_failures=representative_failures,
        ),
        paired_changes=_paired_changes(comparison),
        judge_calibration=_report_judge_calibration(calibration),
        version_snapshot=_report_version_snapshot(
            run,
            target=target,
            golden=golden,
        ),
        baseline_version_snapshot=baseline_version_snapshot,
        resource_statistics=resource_statistics,
        methodology={
            "gate_engine": "deterministic-v1",
            "comparison_engine": COMPARISON_VERSION,
            "diagnosis_order": "rule-evidence-first",
            "rule_engine_version": dict(run.frozen_snapshot).get("rule_engine_version"),
            "judge": dict(run.frozen_snapshot).get("judge"),
            "judge_calibration_snapshot": calibration.model_dump(mode="json"),
            "bundled_demo_provenance": (
                demo_provenance.model_dump(mode="json")
                if demo_provenance is not None
                else None
            ),
            "breakdown_basis": {
                "capability": "effective whole-case outcome",
                "semantic_rubric": "frozen Judge criterion result grouped by dimension",
                "hard_rule_rubric": "frozen Checker results grouped by dimension",
            },
            "breakdown_mapping": breakdown_metadata,
        },
        limitations=tuple(limitations),
        artifact_hashes=_artifact_hashes(run),
    )


def _process_render(*, job_id: uuid.UUID, owner: str, settings: Settings) -> None:
    with SessionLocal.begin() as session:
        job = _owned_job(session, job_id=job_id, owner=owner)
        run = session.scalar(
            select(EvaluationRun).where(EvaluationRun.id == job.run_id).with_for_update()
        )
        if run is None or run.state != EvaluationRunState.REPORTING.value:
            raise Day5ContractError("render_report Job requires a REPORTING Run")
        existing = session.scalar(select(Report).where(Report.run_id == run.id))
        if existing is None:
            document = _build_report_document(session, run)
            store = LocalArtifactStore(settings.artifact_root)
            stored_json = store.put_bytes(
                kind="report-json",
                content=report_json_bytes(document),
                mime_type="application/json; charset=utf-8",
            )
            stored_html = store.put_bytes(
                kind="report-html",
                content=report_html_bytes(document),
                mime_type="text/html; charset=utf-8",
            )
            stored_csv = store.put_bytes(
                kind="report-csv",
                content=report_csv_bytes(document),
                mime_type="text/csv; charset=utf-8",
            )
            json_artifact = register_artifact(
                session,
                workspace_id=job.workspace_id,
                stored=stored_json,
                artifact_store=store,
                actor_id=owner,
                request_id=None,
                actor_type="WORKER",
            )
            html_artifact = register_artifact(
                session,
                workspace_id=job.workspace_id,
                stored=stored_html,
                artifact_store=store,
                actor_id=owner,
                request_id=None,
                actor_type="WORKER",
            )
            csv_artifact = register_artifact(
                session,
                workspace_id=job.workspace_id,
                stored=stored_csv,
                artifact_store=store,
                actor_id=owner,
                request_id=None,
                actor_type="WORKER",
            )
            comparison = session.scalar(
                select(Comparison).where(Comparison.candidate_run_id == run.id)
            )
            artifact_hashes = {
                **dict(document.artifact_hashes),
                "report_json": stored_json.sha256,
                "report_html": stored_html.sha256,
                "report_csv": stored_csv.sha256,
            }
            report = Report(
                workspace_id=job.workspace_id,
                run_id=run.id,
                comparison_id=comparison.id if comparison else None,
                decision=document.decision.value,
                confidence=document.confidence,
                gate_reasons=[item.value for item in document.gate_reasons],
                scope=document.scope.model_dump(mode="json"),
                metrics=document.metrics.model_dump(mode="json"),
                risk_summary=document.risk_summary.model_dump(mode="json"),
                paired_changes=document.paired_changes.model_dump(mode="json"),
                judge_calibration=document.judge_calibration.model_dump(mode="json"),
                version_snapshot=document.version_snapshot.model_dump(mode="json"),
                baseline_version_snapshot=(
                    document.baseline_version_snapshot.model_dump(mode="json")
                    if document.baseline_version_snapshot is not None
                    else None
                ),
                resource_statistics=document.resource_statistics.model_dump(mode="json"),
                methodology=document.methodology,
                limitations=list(document.limitations),
                artifact_hashes=artifact_hashes,
                json_artifact_id=json_artifact.id,
                html_artifact_id=html_artifact.id,
                csv_artifact_id=csv_artifact.id,
                checksum=report_checksum(document),
                report_version=document.report_version,
            )
            session.add(report)
            session.flush()
            append_audit(
                session,
                workspace_id=job.workspace_id,
                actor_type="WORKER",
                actor_id=owner,
                action="report.created",
                entity_type="report",
                entity_id=report.id,
                after_state=report.decision,
                details={
                    "run_id": str(run.id),
                    "decision": report.decision,
                    "checksum": report.checksum,
                    "artifact_hashes": artifact_hashes,
                },
            )
            existing = report
        mark_succeeded(session, job_id=job.id, owner=owner)
        previous = EvaluationRunState(run.state)
        run.state = transition_run(
            previous,
            EvaluationRunState.COMPLETED,
            report_artifact_persisted=True,
        ).value
        run.summary = {
            **dict(run.summary),
            "report": {
                "id": str(existing.id),
                "decision": existing.decision,
                "checksum": existing.checksum,
            },
        }
        append_audit(
            session,
            workspace_id=job.workspace_id,
            actor_type="WORKER",
            actor_id=owner,
            action="run.completed",
            entity_type="evaluation_run",
            entity_id=run.id,
            before_state=previous.value,
            after_state=run.state,
            details={"report_id": str(existing.id), "decision": existing.decision},
        )
        append_run_event(
            session,
            run=run,
            event_type="run.completed",
            data={
                "state": run.state,
                "report_id": str(existing.id),
                "decision": existing.decision,
            },
        )
        _continue_bundled_demo_after_baseline(
            session,
            baseline=run,
            settings=settings,
            worker_id=owner,
        )


def _continue_bundled_demo_after_baseline(
    session: Any,
    *,
    baseline: EvaluationRun,
    settings: Settings,
    worker_id: str,
) -> uuid.UUID | None:
    """Create the Good candidate only after the Faulty report is durable.

    The typed continuation can only be frozen by trusted bundled-Demo code.
    ``create_run`` revalidates the approved Golden Set, ready target, baseline
    Report v0.2, budgets, Gate Policy and provenance before it queues any case.
    """

    raw_continuation = dict(baseline.frozen_snapshot).get(
        "bundled_demo_continuation"
    )
    if raw_continuation is None:
        return None
    if baseline.baseline_run_id is not None:
        raise Day5ContractError(
            "bundled Demo continuation is only valid on a baseline Run"
        )
    try:
        continuation = BundledDemoContinuation.model_validate(raw_continuation)
        provenance = BundledDemoProvenance.model_validate(
            dict(baseline.frozen_snapshot).get("bundled_demo_provenance")
        )
        experience = BundledDemoExperience.model_validate(
            dict(baseline.frozen_snapshot).get("bundled_demo_experience")
        )
        limits = RunLimits.model_validate(dict(baseline.limits))
        gate_policy = GatePolicyInput.model_validate(dict(baseline.gate_policy))
    except ValueError as exc:
        raise Day5ContractError(
            "bundled Demo continuation snapshot is invalid"
        ) from exc

    command = RunCreate(
        golden_set_version_id=baseline.golden_set_version_id,
        target_version_id=continuation.candidate_target_version_id,
        baseline_run_id=baseline.id,
        mode="DEMO",
        enable_judge=bool(
            dict(dict(baseline.frozen_snapshot).get("judge") or {}).get("enabled")
        ),
        limits=limits,
        gate_policy=gate_policy,
    )
    try:
        result = create_run(
            session,
            project_id=baseline.project_id,
            command=command,
            idempotency_key=f"quick-demo-candidate-{baseline.id}",
            actor_id="quick-demo-orchestrator",
            request_id=f"quick-demo:{continuation.generation_id}",
            actor_type="SYSTEM",
            idempotency_route_key="INTERNAL quick-demo candidate Run",
            bundled_demo_provenance=provenance,
            bundled_demo_experience=experience,
            runtime_settings=settings,
        )
    except (RunPreconditionError, IdempotencyConflictError) as exc:
        raise Day5ContractError(
            "bundled Demo candidate failed strict Run preconditions"
        ) from exc
    candidate_id = uuid.UUID(str(result.response["id"]))
    candidate = session.get(EvaluationRun, candidate_id)
    if candidate is None:
        raise Day5ContractError("bundled Demo candidate Run disappeared")
    if dict(candidate.frozen_snapshot).get("harness_comparability") != dict(
        baseline.frozen_snapshot
    ).get("harness_comparability"):
        raise Day5ContractError(
            "bundled Demo candidate runtime differs from the baseline harness"
        )
    project = session.get(Project, baseline.project_id)
    if project is None:
        raise Day5ContractError("bundled Demo baseline Project disappeared")
    baseline.summary = {
        **dict(baseline.summary),
        "quick_demo": {
            "schema_version": continuation.schema_version,
            "candidate_run_id": str(candidate_id),
            "generation_id": continuation.generation_id,
        },
    }
    append_audit(
        session,
        workspace_id=project.workspace_id,
        actor_type="WORKER",
        actor_id=worker_id,
        action="quick_demo.candidate_enqueued",
        entity_type="evaluation_run",
        entity_id=baseline.id,
        before_state=baseline.state,
        after_state=baseline.state,
        request_id=f"quick-demo:{continuation.generation_id}",
        details={"candidate_run_id": str(candidate_id)},
    )
    append_run_event(
        session,
        run=baseline,
        event_type="quick_demo.candidate_enqueued",
        data={"candidate_run_id": str(candidate_id)},
    )
    return candidate_id


def mark_dead_day5_resource(session: Any, job: Job, actor_id: str) -> None:
    """Mark a Run failed after a Day 5 Job exhausts its bounded attempts."""

    if job.kind not in DAY5_JOB_KINDS or job.run_id is None:
        return
    run = session.scalar(
        select(EvaluationRun).where(EvaluationRun.id == job.run_id).with_for_update()
    )
    if run is None or run.state in {
        EvaluationRunState.COMPLETED.value,
        EvaluationRunState.CANCELLED.value,
        EvaluationRunState.FAILED.value,
    }:
        return
    previous = EvaluationRunState(run.state)
    run.state = transition_run(
        previous,
        EvaluationRunState.FAILED,
        failure_kind=RunFailureKind.DATA_CONTRACT,
    ).value
    append_audit(
        session,
        workspace_id=job.workspace_id,
        actor_type="SCHEDULER" if actor_id.startswith("scheduler-") else "WORKER",
        actor_id=actor_id,
        action="run.failed",
        entity_type="evaluation_run",
        entity_id=run.id,
        before_state=previous.value,
        after_state=run.state,
        details={"job_id": str(job.id), "job_kind": job.kind},
    )
    append_run_event(
        session,
        run=run,
        event_type="run.failed",
        data={"state": run.state, "job_kind": job.kind},
    )


def _record_failure(*, job_id: uuid.UUID, owner: str, exc: Exception) -> None:
    error_code = "DAY5_CONTRACT_ERROR" if isinstance(exc, Day5ContractError) else "DAY5_ERROR"
    error_detail = str(exc)[:1_000] if isinstance(exc, Day5ContractError) else "Day 5 processing failed"
    with SessionLocal.begin() as session:
        job = mark_failed(
            session,
            job_id=job_id,
            owner=owner,
            error_code=error_code,
            error_detail=error_detail,
        )
        if job.state == JobState.DEAD.value:
            mark_dead_day5_resource(session, job, owner)


async def process_one_day5_job(*, owner: str, settings: Settings) -> bool:
    leased = await asyncio.to_thread(_lease, owner)
    if leased is None:
        return False
    job_id, kind = leased
    try:
        if kind == DIAGNOSE_JOB_KIND:
            await asyncio.to_thread(_process_diagnose, job_id=job_id, owner=owner)
        elif kind == COMPARE_JOB_KIND:
            await asyncio.to_thread(_process_compare, job_id=job_id, owner=owner)
        elif kind == AGGREGATE_JOB_KIND:
            await asyncio.to_thread(_process_aggregate, job_id=job_id, owner=owner)
        elif kind == RENDER_JOB_KIND:
            await asyncio.to_thread(
                _process_render,
                job_id=job_id,
                owner=owner,
                settings=settings,
            )
        else:
            raise Day5ContractError("unsupported Day 5 Job kind")
    except JobLeaseLostError:
        logger.warning("Day 5 Job lease lost job_id=%s kind=%s", job_id, kind)
    except Exception as exc:
        logger.exception("Day 5 Job failed job_id=%s kind=%s", job_id, kind)
        try:
            await asyncio.to_thread(_record_failure, job_id=job_id, owner=owner, exc=exc)
        except JobLeaseLostError:
            logger.warning("Day 5 Job lease was lost before failure recording job_id=%s", job_id)
    return True


__all__ = [
    "AGGREGATE_JOB_KIND",
    "COMPARE_JOB_KIND",
    "DAY5_JOB_KINDS",
    "DIAGNOSE_JOB_KIND",
    "Day5ContractError",
    "RENDER_JOB_KIND",
    "build_comparison_contract",
    "compare_job_dedupe_key",
    "dispatch_diagnosis_jobs",
    "load_frozen_gate_case_facts",
    "load_frozen_gate_judge_reliability",
    "mark_dead_day5_resource",
    "process_one_day5_job",
]
