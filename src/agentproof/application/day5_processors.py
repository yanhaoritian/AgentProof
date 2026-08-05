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
import uuid
from collections import Counter
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import func, select

from agentproof.api.schemas.calibration import JudgeCalibrationSnapshot
from agentproof.application.artifacts import register_artifact
from agentproof.application.judge_calibration import (
    FrozenCalibrationError,
    disabled_project_calibration_snapshot,
    legacy_unmeasured_project_calibration_snapshot,
    validate_frozen_calibration,
)
from agentproof.application.run_events import append_run_event
from agentproof.config import Settings
from agentproof.domain.checksums import canonical_sha256
from agentproof.domain.enums import (
    CaseOutcome,
    EvaluationRunState,
    HumanReviewDecision,
    JobState,
    RunFailureKind,
)
from agentproof.domain.gate_policy import GatePolicy
from agentproof.domain.state_machines import transition_run
from agentproof.infrastructure.artifacts.local import LocalArtifactStore
from agentproof.infrastructure.audit import append_audit
from agentproof.infrastructure.db.models import (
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
from agentproof.services.aggregation import (
    GateAggregationInput,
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
) -> tuple[str, str, str, str]:
    baseline_snapshot = dict(baseline.frozen_snapshot)
    candidate_snapshot = dict(candidate.frozen_snapshot)
    baseline_contracts = baseline_snapshot.get("case_contract_sha256", {})
    candidate_contracts = candidate_snapshot.get("case_contract_sha256", {})
    baseline_fixtures = baseline_snapshot.get("fixture_hashes", {})
    candidate_fixtures = candidate_snapshot.get("fixture_hashes", {})
    if not all(
        isinstance(value, Mapping)
        for value in (baseline_contracts, candidate_contracts, baseline_fixtures, candidate_fixtures)
    ):
        raise Day5ContractError("Run snapshots lack comparable contract/fixture mappings")
    shared = sorted(set(baseline_contracts) & set(candidate_contracts))
    return (
        canonical_sha256({key: baseline_contracts[key] for key in shared}),
        canonical_sha256({key: candidate_contracts[key] for key in shared}),
        canonical_sha256({key: baseline_fixtures.get(key, {}) for key in shared}),
        canonical_sha256({key: candidate_fixtures.get(key, {}) for key in shared}),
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
            baseline_contract, candidate_contract, baseline_fixture, candidate_fixture = (
                _intersection_hashes(baseline, candidate)
            )
            result = compare_snapshots(
                ComparisonSnapshot(
                    contract_hash=baseline_contract,
                    fixture_hash=baseline_fixture,
                    cases=_comparison_cases(session, baseline.id),
                ),
                ComparisonSnapshot(
                    contract_hash=candidate_contract,
                    fixture_hash=candidate_fixture,
                    cases=_comparison_cases(session, candidate.id),
                ),
            )
            comparison = Comparison(
                workspace_id=job.workspace_id,
                project_id=candidate.project_id,
                baseline_run_id=baseline.id,
                candidate_run_id=candidate.id,
                comparison_version=COMPARISON_VERSION,
                strictly_comparable=result.strictly_comparable,
                baseline_frozen_hashes={
                    "contract_hash": baseline_contract,
                    "fixture_hash": baseline_fixture,
                    "run_snapshot_hash": canonical_sha256(baseline.frozen_snapshot),
                },
                candidate_frozen_hashes={
                    "contract_hash": candidate_contract,
                    "fixture_hash": candidate_fixture,
                    "run_snapshot_hash": canonical_sha256(candidate.frozen_snapshot),
                },
                comparability_reasons=[
                    item.model_dump(mode="json") for item in result.comparability_issues
                ],
                paired_case_count=result.counts.intersection,
                baseline_only_case_count=result.counts.baseline_only,
                candidate_only_case_count=result.counts.candidate_only,
                raw_pair_counts=result.counts.model_dump(mode="json"),
                categories=_comparison_categories(result),
                statistics=result.statistics.model_dump(mode="json"),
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


def _latest_reviews(session: Any, run_id: uuid.UUID) -> dict[uuid.UUID, HumanReview]:
    rows = list(
        session.scalars(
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
    )
    return {row.case_execution_id: row for row in rows}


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


def _gate_case_facts(session: Any, run: EvaluationRun) -> tuple[GateCaseFact, ...]:
    reviews = _latest_reviews(session, run.id)
    rows = list(
        session.execute(
            select(CaseExecution, TestCase)
            .join(TestCase, TestCase.id == CaseExecution.test_case_id)
            .where(CaseExecution.run_id == run.id)
            .order_by(TestCase.stable_key)
        )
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
                human_effective_verdict=_human_effective(
                    execution, reviews.get(execution.id)
                ),
            )
        )
    return tuple(facts)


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
    return ReportRate.model_validate(dict(value))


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
            value=agreement_metric.value,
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
    hashes["run_snapshot"] = canonical_sha256(run.frozen_snapshot)
    return hashes


def _build_report_document(session: Any, run: EvaluationRun) -> ReportDocument:
    aggregate_value = dict(run.summary).get("day5_aggregation")
    if not isinstance(aggregate_value, Mapping):
        raise Day5ContractError("render_report requires persisted aggregation facts")
    aggregate = dict(aggregate_value)
    counts = dict(aggregate.get("counts", {}))
    rates = dict(aggregate.get("rates", {}))
    gate = dict(aggregate.get("gate_result", {}))
    facts = dict(aggregate.get("gate_facts", {}))
    project = session.get(Project, run.project_id)
    target = session.get(TargetVersion, run.target_version_id)
    golden = session.get(GoldenSetVersion, run.golden_set_version_id)
    baseline = session.get(EvaluationRun, run.baseline_run_id) if run.baseline_run_id else None
    baseline_target = session.get(TargetVersion, baseline.target_version_id) if baseline else None
    comparison = session.scalar(
        select(Comparison).where(Comparison.candidate_run_id == run.id)
    )
    if project is None or target is None or golden is None:
        raise Day5ContractError("report scope dependencies are missing")
    diagnoses = list(
        session.scalars(
            select(Diagnosis)
            .join(CaseExecution, CaseExecution.id == Diagnosis.case_execution_id)
            .where(CaseExecution.run_id == run.id)
        )
    )
    reason_counts = Counter(item.reason_code for item in diagnoses)
    decision = str(gate.get("decision"))
    gate_reasons = tuple(str(value) for value in gate.get("reasons", []))
    calibration = _frozen_judge_calibration(run)
    confidence = "LOW"
    if decision == "NO_GO":
        confidence = "HIGH" if int(facts.get("confirmed_critical_failures", 0)) else "MEDIUM"
    limitations = [
        *_calibration_limitations(calibration),
        "P0 covers text RAG and tool agents in Demo, JSONL Replay, or allowlisted HTTP test environments.",
    ]
    if comparison is not None and not comparison.strictly_comparable:
        limitations.append(
            "Baseline and candidate frozen contracts or fixtures differ; paired counts are descriptive only."
        )
    return ReportDocument(
        decision=decision,
        confidence=confidence,
        gate_reasons=gate_reasons,
        scope=ReportScope(
            project_id=str(project.id),
            run_id=str(run.id),
            target_version=target.name,
            baseline_version=baseline_target.name if baseline_target else None,
            golden_set_version=golden.name,
            valid_cases=int(counts.get("effective_valid_cases", 0)),
            invalid_cases=int(counts.get("automatic_invalid_cases", 0)),
            inconclusive_cases=int(counts.get("automatic_inconclusive_cases", 0)),
        ),
        metrics=ReportMetrics(
            total_cases=int(counts.get("total_cases", 0)),
            passed_cases=int(counts.get("effective_passed_cases", 0)),
            failed_cases=int(counts.get("effective_failed_cases", 0)),
            target_error_cases=int(counts.get("automatic_target_error_cases", 0)),
            target_timeout_cases=int(counts.get("automatic_target_timeout_cases", 0)),
            evaluator_error_cases=int(counts.get("automatic_evaluator_error_cases", 0)),
            ambiguous_delivery_cases=int(
                counts.get("automatic_ambiguous_delivery_cases", 0)
            ),
            skipped_cases=int(counts.get("automatic_skipped_cases", 0)),
            cancelled_cases=int(counts.get("automatic_cancelled_cases", 0)),
            overall_pass_rate=_report_rate(dict(rates["overall_pass_rate"])),
            critical_case_pass_rate=_report_rate(dict(rates["critical_case_pass_rate"])),
            infra_error_rate=_report_rate(dict(rates["infra_error_rate"])),
        ),
        risk_summary=ReportRiskSummary(
            confirmed_critical_failures=int(facts.get("confirmed_critical_failures", 0)),
            critical_regressions=(
                None
                if comparison is not None and not comparison.strictly_comparable
                else int(facts.get("critical_regressions", 0))
            ),
            unresolved_human_disagreements=int(
                facts.get("unresolved_human_disagreements", 0)
            ),
            diagnosis_reason_counts=dict(sorted(reason_counts.items())),
        ),
        paired_changes=_paired_changes(comparison),
        judge_calibration=_report_judge_calibration(calibration),
        methodology={
            "gate_engine": "deterministic-v1",
            "comparison_engine": COMPARISON_VERSION,
            "diagnosis_order": "rule-evidence-first",
            "rule_engine_version": dict(run.frozen_snapshot).get("rule_engine_version"),
            "judge": dict(run.frozen_snapshot).get("judge"),
            "judge_calibration_snapshot": calibration.model_dump(mode="json"),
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
                actor_id=owner,
                request_id=None,
                actor_type="WORKER",
            )
            html_artifact = register_artifact(
                session,
                workspace_id=job.workspace_id,
                stored=stored_html,
                actor_id=owner,
                request_id=None,
                actor_type="WORKER",
            )
            csv_artifact = register_artifact(
                session,
                workspace_id=job.workspace_id,
                stored=stored_csv,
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
    "dispatch_diagnosis_jobs",
    "mark_dead_day5_resource",
    "process_one_day5_job",
]
