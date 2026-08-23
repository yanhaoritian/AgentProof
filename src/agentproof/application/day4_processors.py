"""Day 4 deterministic checker and semantic Judge job processors.

Both stages use the PostgreSQL lease queue.  Every durable result, evidence
event, audit entry, Case transition, downstream Job and acknowledgement is
committed in one transaction.  Provider calls happen outside that transaction
and are guarded by the Job heartbeat.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import re
import uuid
from collections.abc import Mapping, Sequence
from contextlib import suppress
from dataclasses import dataclass
from datetime import UTC, datetime
from hmac import compare_digest
from typing import Any

from pydantic import ValidationError
from sqlalchemy import func, select

from agentproof.adapters.checkers import (
    CheckerEvaluation,
    CheckerStatus,
    evaluate_builtin_checkers,
)
from agentproof.adapters.checkers.base import CheckerResult as RuleResult
from agentproof.adapters.checkers.base import evidence_rank
from agentproof.adapters.judges import (
    JudgeDecision,
    JudgeEvidence,
    JudgeRequest,
    JudgeRunResult,
    JudgeRunStatus,
    JudgeRuntime,
    JudgeVerdict,
    SemanticRubric,
    make_judge_cache_key,
    validate_decision_for_request,
)
from agentproof.application.run_events import append_run_event
from agentproof.domain.checksums import canonical_sha256, case_contract_checksum
from agentproof.domain.enums import (
    CaseExecutionState,
    CaseOutcome,
    EvaluationRunState,
    JobState,
)
from agentproof.domain.state_machines import transition_case_execution, transition_run
from agentproof.infrastructure.audit import append_audit
from agentproof.infrastructure.db.models import (
    CaseExecution,
    CheckerResult as CheckerResultRecord,
    EvaluationRun,
    Job,
    JudgeResult as JudgeResultRecord,
    TestCase,
    TraceEventRecord,
)
from agentproof.infrastructure.db.session import SessionLocal
from agentproof.infrastructure.jobs.postgres_queue import (
    JobLeaseLostError,
    heartbeat,
    lease_one,
    mark_failed,
    mark_succeeded,
)


logger = logging.getLogger("agentproof.worker.evaluation")

CHECKER_JOB_KIND = "run_checkers"
JUDGE_JOB_KIND = "run_judge"
EVALUATION_JOB_KINDS = (CHECKER_JOB_KIND, JUDGE_JOB_KIND)
CHECKER_STAGE_VERSION = "run_checkers-day4-v1"
JUDGE_STAGE_VERSION = "run_judge-day4-v1"
DAY4_DATA_CONTRACT_ERROR_CODE = "DATA_CONTRACT"
_DAY4_DATA_CONTRACT_ERROR_DETAIL = (
    "frozen TestCase contract does not match the Evaluation Run"
)

_EVALUATION_EVENT_NAMESPACE = uuid.UUID("563ccf68-9b0f-47ed-9b3e-1afc07a5ac51")
_PROVISIONAL_OUTCOMES = {
    item.value: item
    for item in (
        CaseOutcome.TARGET_ERROR,
        CaseOutcome.TARGET_TIMEOUT,
        CaseOutcome.AMBIGUOUS_DELIVERY,
        CaseOutcome.INVALID_CASE,
    )
}
_DEFAULT_SEMANTIC_LEVELS = (
    {"score": 0, "definition": "完全未满足判据，或结论与冻结证据直接冲突。"},
    {"score": 1, "definition": "仅有少量相关内容，且存在重大遗漏或错误。"},
    {"score": 2, "definition": "部分满足判据，但仍有明显遗漏或证据冲突。"},
    {"score": 3, "definition": "基本完整、相关，并且没有重大证据冲突。"},
    {"score": 4, "definition": "完整、精确、清晰地满足判据并由冻结证据支持。"},
)


class Day4ContractError(RuntimeError):
    """A frozen Job, Run, Case or provider result violates the P0 contract."""


class Day4DataContractError(Day4ContractError):
    """A current TestCase no longer matches its frozen Run contract."""


class JudgeRuntimeUnavailableError(Day4ContractError):
    """No safe Judge runtime is available for a semantic evaluation Job."""


@dataclass(frozen=True, slots=True)
class CheckerBundle:
    job_id: uuid.UUID
    run_id: uuid.UUID
    case_execution_id: uuid.UUID
    case: dict[str, Any]
    canonical_result: dict[str, Any]
    trace_events: tuple[dict[str, Any], ...]
    evidence_level: str
    trace_evidence_level: str
    provisional_outcome: CaseOutcome | None


@dataclass(frozen=True, slots=True)
class CachedJudgeValue:
    decision: JudgeDecision
    prompt_sha256: str
    evaluator_fingerprint: str
    cache_key: str
    raw_result: Any | None
    structured_result: dict[str, Any]
    usage: dict[str, Any]
    requires_human_review: bool


@dataclass(frozen=True, slots=True)
class JudgeWorkItem:
    request: JudgeRequest
    cached: CachedJudgeValue | None


@dataclass(frozen=True, slots=True)
class JudgeBundle:
    job_id: uuid.UUID
    run_id: uuid.UUID
    case_execution_id: uuid.UUID
    work_items: tuple[JudgeWorkItem, ...]
    model_parameters: dict[str, Any]


@dataclass(frozen=True, slots=True)
class JudgeValue:
    status: str
    decision: JudgeDecision
    attempts: int
    prompt_sha256: str
    evaluator_fingerprint: str
    cache_key: str
    cache_hit: bool
    requires_human_review: bool
    evaluator_error_code: str | None
    evaluator_error_detail: str | None
    raw_result: Any | None = None
    structured_result: dict[str, Any] | None = None
    usage: dict[str, Any] | None = None


def _safe_error(exc: Exception) -> tuple[str, str]:
    if isinstance(exc, Day4DataContractError):
        return DAY4_DATA_CONTRACT_ERROR_CODE, _DAY4_DATA_CONTRACT_ERROR_DETAIL
    if isinstance(exc, JudgeRuntimeUnavailableError):
        return (
            "JUDGE_PROVIDER_UNAVAILABLE",
            "configured Judge provider is unavailable",
        )
    code = re.sub(r"[^A-Z0-9_]+", "_", type(exc).__name__.upper())[:100]
    if isinstance(exc, Day4ContractError):
        return code or "DAY4_CONTRACT_ERROR", str(exc)[:1_000]
    return code or "DAY4_PROCESSOR_ERROR", "evaluation processing failed"


def _lease(owner: str) -> tuple[uuid.UUID, str] | None:
    with SessionLocal.begin() as session:
        job = lease_one(session, owner=owner, allowed_kinds=EVALUATION_JOB_KINDS)
        if job is None:
            return None
        return job.id, job.kind


def _heartbeat(job_id: uuid.UUID, owner: str) -> None:
    with SessionLocal.begin() as session:
        heartbeat(session, job_id=job_id, owner=owner)


async def _heartbeat_loop(job_id: uuid.UUID, owner: str, stop: asyncio.Event) -> None:
    while not stop.is_set():
        try:
            await asyncio.wait_for(stop.wait(), timeout=30)
        except TimeoutError:
            await asyncio.to_thread(_heartbeat, job_id, owner)


def _owned_job(session: Any, *, job_id: uuid.UUID, owner: str) -> Job:
    job = session.scalar(select(Job).where(Job.id == job_id).with_for_update())
    if (
        job is None
        or job.state != JobState.LEASED.value
        or job.lease_owner != owner
    ):
        raise JobLeaseLostError(f"worker {owner!r} no longer owns evaluation Job {job_id}")
    return job


def _case_mapping(case: TestCase) -> dict[str, Any]:
    return {
        "stable_key": case.stable_key,
        "suite_version": case.suite_version,
        "case_type": case.case_type,
        "severity": case.severity,
        "task": dict(case.task),
        "fixtures": dict(case.fixtures),
        "expected": dict(case.expected),
        "checker_plan": list(case.checker_plan),
        "rubric": list(case.rubric),
    }


def _validate_frozen_case_binding(
    *,
    job: Job,
    payload: Mapping[str, Any],
    run: EvaluationRun,
    execution: CaseExecution,
    case: TestCase,
) -> None:
    """Fail closed when a Day 4 Job no longer names its frozen Case.

    Day 4 evaluates current database rows, so immutable-version enforcement
    must be verified before either deterministic Checker code or a Judge
    provider sees those rows.  The error intentionally carries neither Case
    content nor expected/actual hashes.
    """

    snapshot = dict(run.frozen_snapshot)
    selected = snapshot.get("selected_case_stable_keys")
    contracts = snapshot.get("case_contract_sha256")
    expected_stage = (
        CHECKER_STAGE_VERSION
        if job.kind == CHECKER_JOB_KIND
        else JUDGE_STAGE_VERSION
        if job.kind == JUDGE_JOB_KIND
        else None
    )
    selected_valid = (
        isinstance(selected, list)
        and bool(selected)
        and all(isinstance(value, str) and bool(value) for value in selected)
        and len(selected) == len(set(selected))
    )
    contracts_valid = (
        isinstance(contracts, Mapping)
        and selected_valid
        and set(contracts) == set(selected)
    )
    expected_hash = (
        contracts.get(case.stable_key) if contracts_valid else None
    )
    binding_valid = (
        expected_stage is not None
        and job.run_id == run.id
        and str(payload.get("operation")) == job.kind
        and str(payload.get("run_id")) == str(run.id)
        and str(payload.get("case_execution_id")) == str(execution.id)
        and str(payload.get("test_case_id")) == str(case.id)
        and payload.get("stage_version") == expected_stage
        and execution.run_id == run.id
        and execution.test_case_id == case.id
        and case.golden_set_version_id == run.golden_set_version_id
        and snapshot.get("schema_version") == "agentproof.run-snapshot.v1"
        and snapshot.get("golden_set_version_id")
        == str(run.golden_set_version_id)
        and selected_valid
        and case.stable_key in selected
        and contracts_valid
        and isinstance(expected_hash, str)
        and re.fullmatch(r"[0-9a-f]{64}", expected_hash) is not None
    )
    if not binding_valid or not compare_digest(
        expected_hash,
        case_contract_checksum(case),
    ):
        raise Day4DataContractError(_DAY4_DATA_CONTRACT_ERROR_DETAIL)


def _trace_mapping(event: TraceEventRecord) -> dict[str, Any]:
    return {
        "event_id": str(event.event_id),
        "trace_id": str(event.trace_id),
        "span_id": event.span_id,
        "parent_span_id": event.parent_span_id,
        "seq": event.seq,
        "timestamp": event.timestamp.isoformat(),
        "event_type": event.event_type,
        "operation": event.operation,
        "name": event.name,
        "status": event.status,
        "payload": dict(event.payload),
        "payload_sha256": event.payload_sha256,
        "state_before_hash": event.state_before_hash,
        "state_after_hash": event.state_after_hash,
        "approval_id": event.approval_id,
        "evidence_refs": list(event.evidence_refs),
        "redaction_applied": event.redaction_applied,
    }


def _load_checker_bundle(
    *, job_id: uuid.UUID, owner: str
) -> CheckerBundle | None:
    with SessionLocal() as session:
        job = session.get(Job, job_id)
        if (
            job is None
            or job.state != JobState.LEASED.value
            or job.lease_owner != owner
        ):
            raise JobLeaseLostError("checker lease was lost before input load")
        payload = dict(job.payload_json)
        try:
            run_id = uuid.UUID(str(payload["run_id"]))
            execution_id = uuid.UUID(str(payload["case_execution_id"]))
            test_case_id = uuid.UUID(str(payload["test_case_id"]))
        except (KeyError, TypeError, ValueError) as exc:
            raise Day4ContractError("run_checkers Job has invalid identifiers") from exc
        run = session.get(EvaluationRun, run_id)
        execution = session.get(CaseExecution, execution_id)
        case = session.get(TestCase, test_case_id)
        if (
            run is None
            or execution is None
            or case is None
            or execution.run_id != run.id
            or execution.test_case_id != case.id
            or job.run_id != run.id
        ):
            raise Day4ContractError("run_checkers Job references inconsistent resources")
        if run.state in {
            EvaluationRunState.CANCEL_REQUESTED.value,
            EvaluationRunState.CANCELLED.value,
        } or execution.processing_state == CaseExecutionState.TERMINAL.value:
            return None
        if (
            run.state != EvaluationRunState.CHECKING.value
            or execution.processing_state != CaseExecutionState.CAPTURED.value
        ):
            raise Day4ContractError("run_checkers Job is outside the CHECKING/CAPTURED stage")
        _validate_frozen_case_binding(
            job=job,
            payload=payload,
            run=run,
            execution=execution,
            case=case,
        )
        events = tuple(
            _trace_mapping(event)
            for event in session.scalars(
                select(TraceEventRecord)
                .where(TraceEventRecord.case_execution_id == execution.id)
                .order_by(TraceEventRecord.seq, TraceEventRecord.id)
            )
        )
        raw_outcome = dict(execution.canonical_result).get("provisional_outcome")
        provisional = _PROVISIONAL_OUTCOMES.get(str(raw_outcome))
        snapshot = dict(run.frozen_snapshot)
        raw_trace_evidence_level = snapshot.get("target_trace_evidence_level")
        if raw_trace_evidence_level not in {"E0", "E1", "E2", "E3"}:
            # Runs frozen before response/Trace provenance was split must not
            # let a Generic HTTP E2 response promote target-self-reported Trace.
            raw_trace_evidence_level = (
                "E3"
                if snapshot.get("target_evidence_level") == "E3"
                else "E1"
                if events
                else "E0"
            )
        return CheckerBundle(
            job_id=job.id,
            run_id=run.id,
            case_execution_id=execution.id,
            case=_case_mapping(case),
            canonical_result=dict(execution.canonical_result),
            trace_events=events,
            evidence_level=str(snapshot.get("target_evidence_level", "E0")),
            trace_evidence_level=str(raw_trace_evidence_level),
            provisional_outcome=provisional,
        )


def _semantic_rubrics(case: Mapping[str, Any]) -> tuple[SemanticRubric, ...]:
    raw_rubrics = case.get("rubric", [])
    if not isinstance(raw_rubrics, list):
        raise Day4ContractError("test_case.rubric must be a list")
    rubrics: list[SemanticRubric] = []
    for raw in raw_rubrics:
        if not isinstance(raw, Mapping):
            raise Day4ContractError("semantic rubric entry must be an object")
        kind = raw.get("kind", raw.get("type"))
        if not isinstance(kind, str) or kind.lower() != "semantic":
            continue
        payload = {
            "criterion_id": raw.get("criterion_id"),
            "kind": "semantic",
            "description": raw.get("description"),
            "threshold": raw.get("threshold", 3),
            "levels": raw.get("levels", list(_DEFAULT_SEMANTIC_LEVELS)),
        }
        try:
            rubrics.append(SemanticRubric.model_validate(payload))
        except ValidationError as exc:
            raise Day4ContractError("test case contains an invalid semantic rubric") from exc
    ids = [item.criterion_id for item in rubrics]
    if len(ids) != len(set(ids)):
        raise Day4ContractError("semantic rubric criterion_id values must be unique")
    return tuple(rubrics)


def _minimum_evidence_rank(case: Mapping[str, Any]) -> int:
    minimum = 0
    raw_rubrics = case.get("rubric", [])
    if not isinstance(raw_rubrics, list):
        return minimum
    for raw in raw_rubrics:
        if not isinstance(raw, Mapping):
            continue
        kind = raw.get("kind", raw.get("type"))
        if not isinstance(kind, str) or kind.lower() != "semantic":
            continue
        value = raw.get("evidence_min_level", 0)
        if isinstance(value, int) and not isinstance(value, bool):
            if not 0 <= value <= 3:
                raise Day4ContractError("semantic evidence_min_level must be between 0 and 3")
            minimum = max(minimum, value)
        elif isinstance(value, str):
            minimum = max(minimum, evidence_rank(value))
        else:
            raise Day4ContractError("semantic evidence_min_level is invalid")
    return minimum


def _transition_execution(
    session: Any,
    *,
    execution: CaseExecution,
    workspace_id: uuid.UUID,
    actor_id: str,
    target: CaseExecutionState,
    outcome: CaseOutcome | None = None,
    error_code: str | None = None,
    action: str,
) -> None:
    previous = CaseExecutionState(execution.processing_state)
    execution.processing_state = transition_case_execution(
        previous,
        target,
        outcome=outcome,
    ).value
    if target is CaseExecutionState.TERMINAL:
        assert outcome is not None
        execution.outcome = outcome.value
        if error_code is not None:
            execution.error_code = error_code[:100]
            execution.error_detail = "evaluation could not produce a conclusive pass/fail result"
    append_audit(
        session,
        workspace_id=workspace_id,
        actor_type="WORKER" if not actor_id.startswith("scheduler-") else "SCHEDULER",
        actor_id=actor_id,
        action=action,
        entity_type="case_execution",
        entity_id=execution.id,
        before_state=previous.value,
        after_state=execution.processing_state,
        details={
            "outcome": outcome.value if outcome is not None else None,
            "error_code": error_code,
        },
    )


def _evaluation_event_id(kind: str, execution_id: uuid.UUID, identity: str) -> uuid.UUID:
    return uuid.uuid5(
        _EVALUATION_EVENT_NAMESPACE,
        f"{kind}:{execution_id}:{identity}",
    )


def _append_evaluation_trace(
    session: Any,
    *,
    execution: CaseExecution,
    kind: str,
    identity: str,
    status: str,
    payload: dict[str, Any],
    evidence_refs: Sequence[str],
) -> None:
    event_id = _evaluation_event_id(kind, execution.id, identity)
    existing = session.scalar(
        select(TraceEventRecord.id).where(
            TraceEventRecord.case_execution_id == execution.id,
            TraceEventRecord.event_id == event_id,
        )
    )
    if existing is not None:
        return
    previous = session.scalar(
        select(TraceEventRecord)
        .where(TraceEventRecord.case_execution_id == execution.id)
        .order_by(TraceEventRecord.seq.desc(), TraceEventRecord.id.desc())
        .limit(1)
    )
    trace_id = execution.trace_id or uuid.uuid5(
        _EVALUATION_EVENT_NAMESPACE, f"trace:{execution.id}"
    )
    execution.trace_id = trace_id
    timestamp = datetime.now(UTC)
    if previous is not None and previous.timestamp > timestamp:
        timestamp = previous.timestamp
    event_type = "checker.result" if kind == "checker" else "judge.result"
    span_id = hashlib.sha256(f"{event_id}:span".encode()).hexdigest()[:16]
    refs = list(dict.fromkeys(str(item) for item in evidence_refs if item))[:100]
    session.add(
        TraceEventRecord(
            case_execution_id=execution.id,
            event_id=event_id,
            trace_id=trace_id,
            span_id=span_id,
            parent_span_id=previous.span_id if previous is not None else None,
            seq=(previous.seq + 1) if previous is not None else 1,
            timestamp=timestamp,
            event_type=event_type,
            operation=f"evaluate_{kind}",
            name=identity[:200],
            status=status[:32],
            payload=payload,
            payload_sha256=canonical_sha256(payload),
            payload_artifact_id=None,
            state_before_hash=None,
            state_after_hash=None,
            approval_id=None,
            evidence_refs=refs,
            redaction_applied=True,
            external_correlation_id=execution.external_trace_id,
        )
    )


def _checker_type(case: Mapping[str, Any], result: RuleResult) -> str:
    raw_plan = case.get("checker_plan", [])
    if isinstance(raw_plan, list):
        for raw in raw_plan:
            if not isinstance(raw, Mapping) or raw.get("checker_key") != result.checker_key:
                continue
            value = raw.get("checker_type")
            if isinstance(value, str) and 0 < len(value) <= 80:
                return value
    return "invalid_or_unknown_checker"


def _persist_checker_result(
    session: Any,
    *,
    execution: CaseExecution,
    case: Mapping[str, Any],
    finding: RuleResult,
    workspace_id: uuid.UUID,
    owner: str,
) -> None:
    existing = session.scalar(
        select(CheckerResultRecord).where(
            CheckerResultRecord.case_execution_id == execution.id,
            CheckerResultRecord.checker_version == finding.version,
            CheckerResultRecord.checker_key == finding.checker_key,
        )
    )
    if existing is not None:
        if (
            existing.status != finding.status.value
            or existing.reason_code != finding.reason_code
        ):
            raise Day4ContractError("existing checker result conflicts with frozen evaluation")
        return
    record = CheckerResultRecord(
        case_execution_id=execution.id,
        checker_key=finding.checker_key,
        checker_type=_checker_type(case, finding),
        checker_version=finding.version,
        status=finding.status.value,
        severity=finding.severity.value,
        score=(
            1.0
            if finding.status is CheckerStatus.PASS
            else 0.0 if finding.status is CheckerStatus.FAIL else None
        ),
        reason_code=finding.reason_code,
        metrics=dict(finding.metrics),
        evidence_event_ids=list(finding.evidence_event_ids),
        evidence_source_ids=[],
    )
    session.add(record)
    session.flush()
    payload = {
        "checker_result_id": str(record.id),
        "checker_key": record.checker_key,
        "checker_type": record.checker_type,
        "checker_version": record.checker_version,
        "status": record.status,
        "severity": record.severity,
        "reason_code": record.reason_code,
        "metrics": dict(record.metrics),
        "evidence_event_ids": list(record.evidence_event_ids),
        "evidence_source_ids": [],
    }
    _append_evaluation_trace(
        session,
        execution=execution,
        kind="checker",
        identity=f"{record.checker_version}:{record.checker_key}",
        status=record.status,
        payload=payload,
        evidence_refs=list(record.evidence_event_ids),
    )
    append_audit(
        session,
        workspace_id=workspace_id,
        actor_type="WORKER",
        actor_id=owner,
        action="checker_result.created",
        entity_type="checker_result",
        entity_id=record.id,
        after_state=record.status,
        details={
            "case_execution_id": str(execution.id),
            "checker_key": record.checker_key,
            "checker_version": record.checker_version,
            "reason_code": record.reason_code,
        },
    )


def _job_dedupe_key(
    *, run_id: uuid.UUID, test_case_id: uuid.UUID, kind: str, stage_version: str
) -> str:
    return hashlib.sha256(
        f"{run_id}:{test_case_id}:{kind}:{stage_version}".encode()
    ).hexdigest()


def _active_stage_jobs(session: Any, *, run_id: uuid.UUID, kind: str) -> int:
    return int(
        session.scalar(
            select(func.count())
            .select_from(Job)
            .where(
                Job.run_id == run_id,
                Job.kind == kind,
                Job.state.in_(
                    [
                        JobState.READY.value,
                        JobState.LEASED.value,
                        JobState.RETRY_WAIT.value,
                    ]
                ),
            )
        )
        or 0
    )


def _checker_summary(session: Any, run_id: uuid.UUID) -> dict[str, Any]:
    rows = session.execute(
        select(CheckerResultRecord.status, func.count())
        .join(
            CaseExecution,
            CaseExecution.id == CheckerResultRecord.case_execution_id,
        )
        .where(CaseExecution.run_id == run_id)
        .group_by(CheckerResultRecord.status)
    )
    return {"result_status_counts": {status: int(count) for status, count in rows}}


def _transition_run_to_diagnosing(
    session: Any,
    *,
    run: EvaluationRun,
    workspace_id: uuid.UUID,
    actor_id: str,
    reason: str,
) -> None:
    previous = EvaluationRunState(run.state)
    run.state = transition_run(previous, EvaluationRunState.DIAGNOSING).value
    append_audit(
        session,
        workspace_id=workspace_id,
        actor_type="WORKER" if not actor_id.startswith("scheduler-") else "SCHEDULER",
        actor_id=actor_id,
        action="run.judging_completed",
        entity_type="evaluation_run",
        entity_id=run.id,
        before_state=previous.value,
        after_state=run.state,
        details={"reason": reason},
    )
    append_run_event(
        session,
        run=run,
        event_type="run.judging_completed",
        data={"state": run.state, "reason": reason},
    )
    # Day 5 owns the next stage, but dispatch happens in this same transaction
    # so the Run can never be committed in DIAGNOSING without durable work.
    from agentproof.application.day5_processors import dispatch_diagnosis_jobs

    dispatch_diagnosis_jobs(
        session,
        run=run,
        workspace_id=workspace_id,
        actor_id=actor_id,
    )


def _checker_fan_in(
    session: Any,
    *,
    run: EvaluationRun,
    workspace_id: uuid.UUID,
    actor_id: str,
) -> None:
    if run.state != EvaluationRunState.CHECKING.value:
        return
    if _active_stage_jobs(session, run_id=run.id, kind=CHECKER_JOB_KIND):
        return
    previous = EvaluationRunState(run.state)
    run.state = transition_run(previous, EvaluationRunState.JUDGING).value
    summary = _checker_summary(session, run.id)
    run.summary = {**dict(run.summary), "checking": summary}
    append_audit(
        session,
        workspace_id=workspace_id,
        actor_type="WORKER" if not actor_id.startswith("scheduler-") else "SCHEDULER",
        actor_id=actor_id,
        action="run.checking_completed",
        entity_type="evaluation_run",
        entity_id=run.id,
        before_state=previous.value,
        after_state=run.state,
        details=summary,
    )

    executions = list(
        session.scalars(
            select(CaseExecution)
            .where(
                CaseExecution.run_id == run.id,
                CaseExecution.processing_state == CaseExecutionState.EVALUATING.value,
            )
            .order_by(CaseExecution.test_case_id, CaseExecution.id)
        )
    )
    job_ids: list[str] = []
    for execution in executions:
        dedupe_key = _job_dedupe_key(
            run_id=run.id,
            test_case_id=execution.test_case_id,
            kind=JUDGE_JOB_KIND,
            stage_version=JUDGE_STAGE_VERSION,
        )
        existing = session.scalar(select(Job).where(Job.dedupe_key == dedupe_key))
        if existing is not None:
            job_ids.append(str(existing.id))
            continue
        job = Job(
            workspace_id=workspace_id,
            run_id=run.id,
            kind=JUDGE_JOB_KIND,
            payload_json={
                "operation": JUDGE_JOB_KIND,
                "run_id": str(run.id),
                "test_case_id": str(execution.test_case_id),
                "case_execution_id": str(execution.id),
                "stage_version": JUDGE_STAGE_VERSION,
            },
            state=JobState.READY.value,
            dedupe_key=dedupe_key,
            priority=110,
            attempt_count=0,
            max_attempts=2,
        )
        session.add(job)
        session.flush()
        job_ids.append(str(job.id))
        append_audit(
            session,
            workspace_id=workspace_id,
            actor_type="WORKER" if not actor_id.startswith("scheduler-") else "SCHEDULER",
            actor_id=actor_id,
            action="job.created",
            entity_type="job",
            entity_id=job.id,
            after_state=job.state,
            details={
                "kind": job.kind,
                "run_id": str(run.id),
                "case_execution_id": str(execution.id),
                "stage_version": JUDGE_STAGE_VERSION,
            },
        )
    append_run_event(
        session,
        run=run,
        event_type="run.checking_completed",
        data={"state": run.state, **summary},
    )
    append_run_event(
        session,
        run=run,
        event_type="run.judges_dispatched",
        data={
            "state": run.state,
            "job_count": len(job_ids),
            "job_ids": job_ids,
            "stage_version": JUDGE_STAGE_VERSION,
        },
    )
    if not job_ids:
        _transition_run_to_diagnosing(
            session,
            run=run,
            workspace_id=workspace_id,
            actor_id=actor_id,
            reason="no_semantic_cases",
        )


def _finish_cancelled_run(
    session: Any,
    *,
    run: EvaluationRun,
    workspace_id: uuid.UUID,
    actor_id: str,
) -> None:
    if run.state != EvaluationRunState.CANCEL_REQUESTED.value:
        return
    active = int(
        session.scalar(
            select(func.count())
            .select_from(CaseExecution)
            .where(
                CaseExecution.run_id == run.id,
                CaseExecution.processing_state != CaseExecutionState.TERMINAL.value,
            )
        )
        or 0
    )
    if active:
        return
    previous = EvaluationRunState(run.state)
    run.state = transition_run(previous, EvaluationRunState.CANCELLED).value
    append_audit(
        session,
        workspace_id=workspace_id,
        actor_type="WORKER" if not actor_id.startswith("scheduler-") else "SCHEDULER",
        actor_id=actor_id,
        action="run.cancelled",
        entity_type="evaluation_run",
        entity_id=run.id,
        before_state=previous.value,
        after_state=run.state,
    )
    append_run_event(
        session,
        run=run,
        event_type="run.cancelled",
        data={"state": run.state},
    )


def _persist_checker_evaluation(
    *,
    bundle: CheckerBundle,
    evaluation: CheckerEvaluation | None,
    owner: str,
) -> None:
    with SessionLocal.begin() as session:
        job = _owned_job(session, job_id=bundle.job_id, owner=owner)
        run = session.scalar(
            select(EvaluationRun).where(EvaluationRun.id == bundle.run_id).with_for_update()
        )
        execution = session.scalar(
            select(CaseExecution)
            .where(CaseExecution.id == bundle.case_execution_id)
            .with_for_update()
        )
        if run is None or execution is None:
            raise Day4ContractError("checker resources disappeared before commit")
        if run.state in {
            EvaluationRunState.CANCEL_REQUESTED.value,
            EvaluationRunState.CANCELLED.value,
        } or execution.processing_state == CaseExecutionState.TERMINAL.value:
            mark_succeeded(session, job_id=job.id, owner=owner)
            _finish_cancelled_run(
                session,
                run=run,
                workspace_id=job.workspace_id,
                actor_id=owner,
            )
            return
        if (
            run.state != EvaluationRunState.CHECKING.value
            or execution.processing_state != CaseExecutionState.CAPTURED.value
        ):
            raise Day4ContractError("checker result arrived outside CHECKING/CAPTURED")

        _transition_execution(
            session,
            execution=execution,
            workspace_id=job.workspace_id,
            actor_id=owner,
            target=CaseExecutionState.EVALUATING,
            action="case_execution.evaluation_started",
        )

        outcome: CaseOutcome | None = bundle.provisional_outcome
        # Runner already persisted the bounded target/harness error metadata;
        # evaluation preserves it instead of replacing it with evaluator text.
        error_code: str | None = None
        if evaluation is not None:
            for finding in evaluation.results:
                _persist_checker_result(
                    session,
                    execution=execution,
                    case=bundle.case,
                    finding=finding,
                    workspace_id=job.workspace_id,
                    owner=owner,
                )
            try:
                semantic_rubrics = _semantic_rubrics(bundle.case)
                minimum_evidence = _minimum_evidence_rank(bundle.case)
            except Day4ContractError:
                semantic_rubrics = ()
                outcome = CaseOutcome.INVALID_CASE
                error_code = "INVALID_SEMANTIC_RUBRIC"
            if outcome is None and evaluation.critical_status is CheckerStatus.FAIL:
                outcome = CaseOutcome.FAIL
            elif outcome is None and evaluation.status is CheckerStatus.INCONCLUSIVE:
                outcome = CaseOutcome.INCONCLUSIVE_TRACE
                error_code = "CHECKER_INCONCLUSIVE"
            elif outcome is None and semantic_rubrics:
                judge_snapshot = dict(run.frozen_snapshot).get("judge", {})
                judge_enabled = (
                    isinstance(judge_snapshot, Mapping)
                    and judge_snapshot.get("enabled") is True
                )
                if not judge_enabled:
                    outcome = CaseOutcome.INCONCLUSIVE_TRACE
                    error_code = "SEMANTIC_JUDGE_DISABLED"
                elif evidence_rank(bundle.evidence_level) < minimum_evidence:
                    outcome = CaseOutcome.INCONCLUSIVE_TRACE
                    error_code = "SEMANTIC_EVIDENCE_LEVEL_TOO_LOW"
            elif outcome is None:
                outcome = (
                    CaseOutcome.FAIL
                    if evaluation.status is CheckerStatus.FAIL
                    else CaseOutcome.PASS
                )

        if outcome is not None:
            _transition_execution(
                session,
                execution=execution,
                workspace_id=job.workspace_id,
                actor_id=owner,
                target=CaseExecutionState.TERMINAL,
                outcome=outcome,
                error_code=error_code,
                action="case_execution.evaluated",
            )
        mark_succeeded(session, job_id=job.id, owner=owner)
        append_run_event(
            session,
            run=run,
            event_type="case.checkers_completed",
            data={
                "case_execution_id": str(execution.id),
                "processing_state": execution.processing_state,
                "outcome": execution.outcome,
                "checker_result_count": len(evaluation.results) if evaluation else 0,
            },
        )
        _checker_fan_in(
            session,
            run=run,
            workspace_id=job.workspace_id,
            actor_id=owner,
        )


def _ack_obsolete_job(*, job_id: uuid.UUID, owner: str) -> None:
    with SessionLocal.begin() as session:
        mark_succeeded(session, job_id=job_id, owner=owner)


def _json_text(value: object) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _bounded_evidence(
    entries: Sequence[tuple[str, str]], *, total_chars: int
) -> list[JudgeEvidence]:
    result: list[JudgeEvidence] = []
    seen: set[str] = set()
    remaining = total_chars
    for evidence_id, raw_content in entries:
        if evidence_id in seen or not evidence_id or remaining <= 0:
            continue
        content = raw_content[: min(40_000, remaining)]
        if not content:
            continue
        result.append(JudgeEvidence(evidence_id=evidence_id[:300], content=content))
        seen.add(evidence_id)
        remaining -= len(content)
        if len(result) >= 100:
            break
    return result


def _judge_evidence(
    execution: CaseExecution,
    events: Sequence[TraceEventRecord],
    case: Mapping[str, Any],
) -> tuple[list[JudgeEvidence], list[JudgeEvidence]]:
    typed_event_entries: list[tuple[str, str, str, str]] = []
    for event in events:
        # Candidate/model output is never evidence for its own correctness.
        if event.event_type not in {
            "retrieval.result",
            "tool.request",
            "tool.response",
            "approval.request",
            "approval.result",
            "state.write",
            "error",
        }:
            continue
        content = _json_text(
            {
                "event_type": event.event_type,
                "name": event.name,
                "status": event.status,
                "payload": dict(event.payload),
                "evidence_refs": list(event.evidence_refs),
            }
        )
        typed_event_entries.append(
            (event.event_type, event.name, str(event.event_id), content)
        )
    source_entries: list[tuple[str, str]] = []
    for raw in execution.retrieved_documents:
        if not isinstance(raw, Mapping):
            continue
        doc_id = raw.get("doc_id")
        chunk_id = raw.get("chunk_id")
        content = raw.get("content_excerpt")
        if not all(isinstance(item, str) and item for item in (doc_id, chunk_id, content)):
            continue
        source_entries.append((f"{doc_id}#{chunk_id}", content))
    expected = case.get("expected", {})
    if isinstance(expected, Mapping):
        required_facts = expected.get("required_facts", [])
        if isinstance(required_facts, list):
            for index, raw in enumerate(required_facts):
                if not isinstance(raw, Mapping):
                    continue
                claim = raw.get("claim")
                fact_id = raw.get("fact_id", index)
                if isinstance(claim, str) and claim:
                    source_entries.append((f"golden:fact:{fact_id}", claim))
        acceptable = expected.get("acceptable_claims", [])
        if isinstance(acceptable, list):
            for index, claim in enumerate(acceptable):
                if isinstance(claim, str) and claim:
                    source_entries.append((f"golden:acceptable:{index}", claim))
    # A retrieved chunk is represented by its stable doc/chunk source ID.
    # Omitting the duplicate random Trace UUID makes exact cross-Run cache hits
    # possible without weakening the evidence included in the Judge request.
    event_entries = [
        (event_id, content)
        for event_type, event_name, event_id, content in typed_event_entries
        if not (
            source_entries
            and (
                event_type == "retrieval.result"
                or (
                    event_type in {"tool.request", "tool.response"}
                    and event_name == "search_docs"
                )
            )
        )
    ]
    return (
        _bounded_evidence(event_entries, total_chars=60_000),
        _bounded_evidence(source_entries, total_chars=60_000),
    )


def _validate_runtime_snapshot(run: EvaluationRun, runtime: JudgeRuntime) -> dict[str, Any]:
    snapshot = dict(run.frozen_snapshot).get("judge")
    if not isinstance(snapshot, Mapping) or snapshot.get("enabled") is not True:
        raise Day4ContractError("run_judge Job has no enabled frozen Judge")
    expected = runtime.descriptor.snapshot_fields()
    for key, observed in expected.items():
        if snapshot.get(key) != observed:
            raise Day4ContractError(f"runtime Judge {key} differs from the frozen Run")
    parameters = snapshot.get("model_parameters")
    if not isinstance(parameters, Mapping):
        parameters = {
            "temperature": 0.0,
            "prompt_version": snapshot.get("prompt_version"),
        }
    return dict(parameters)


def _cached_judge_value(
    session: Any,
    *,
    request: JudgeRequest,
    runtime: JudgeRuntime,
    execution_id: uuid.UUID,
) -> CachedJudgeValue | None:
    cache_key = make_judge_cache_key(request, runtime.provider.evaluator_fingerprint)
    records = session.scalars(
        select(JudgeResultRecord)
        .where(
            JudgeResultRecord.cache_key == cache_key,
            JudgeResultRecord.status == JudgeRunStatus.SUCCEEDED.value,
            JudgeResultRecord.case_execution_id != execution_id,
        )
        .order_by(JudgeResultRecord.created_at.desc(), JudgeResultRecord.id.desc())
        .limit(5)
    )
    for record in records:
        try:
            decision = JudgeDecision.model_validate(record.structured_result)
            validate_decision_for_request(decision, request)
        except (ValidationError, ValueError):
            continue
        if (
            record.evaluator_fingerprint != runtime.provider.evaluator_fingerprint
            or record.prompt_sha256 != runtime.provider.prompt_sha256
        ):
            continue
        return CachedJudgeValue(
            decision=decision,
            prompt_sha256=record.prompt_sha256,
            evaluator_fingerprint=record.evaluator_fingerprint,
            cache_key=record.cache_key,
            raw_result=record.raw_result,
            structured_result=dict(record.structured_result),
            usage=dict(record.usage),
            requires_human_review=record.requires_human_review,
        )
    return None


def _load_judge_bundle(
    *, job_id: uuid.UUID, owner: str, runtime: JudgeRuntime
) -> JudgeBundle | None:
    with SessionLocal() as session:
        job = session.get(Job, job_id)
        if (
            job is None
            or job.state != JobState.LEASED.value
            or job.lease_owner != owner
        ):
            raise JobLeaseLostError("Judge lease was lost before input load")
        payload = dict(job.payload_json)
        try:
            run_id = uuid.UUID(str(payload["run_id"]))
            execution_id = uuid.UUID(str(payload["case_execution_id"]))
            test_case_id = uuid.UUID(str(payload["test_case_id"]))
        except (KeyError, TypeError, ValueError) as exc:
            raise Day4ContractError("run_judge Job has invalid identifiers") from exc
        run = session.get(EvaluationRun, run_id)
        execution = session.get(CaseExecution, execution_id)
        case = session.get(TestCase, test_case_id)
        if (
            run is None
            or execution is None
            or case is None
            or execution.run_id != run.id
            or execution.test_case_id != case.id
            or job.run_id != run.id
        ):
            raise Day4ContractError("run_judge Job references inconsistent resources")
        if run.state in {
            EvaluationRunState.CANCEL_REQUESTED.value,
            EvaluationRunState.CANCELLED.value,
        } or execution.processing_state == CaseExecutionState.TERMINAL.value:
            return None
        if (
            run.state != EvaluationRunState.JUDGING.value
            or execution.processing_state != CaseExecutionState.EVALUATING.value
        ):
            raise Day4ContractError("run_judge Job is outside JUDGING/EVALUATING")
        _validate_frozen_case_binding(
            job=job,
            payload=payload,
            run=run,
            execution=execution,
            case=case,
        )
        model_parameters = _validate_runtime_snapshot(run, runtime)
        case_input = _case_mapping(case)
        rubrics = _semantic_rubrics(case_input)
        if not rubrics:
            raise Day4ContractError("run_judge Job references a case without semantic rubric")
        events = list(
            session.scalars(
                select(TraceEventRecord)
                .where(TraceEventRecord.case_execution_id == execution.id)
                .order_by(TraceEventRecord.seq, TraceEventRecord.id)
            )
        )
        event_evidence, source_evidence = _judge_evidence(execution, events, case_input)
        work_items: list[JudgeWorkItem] = []
        for rubric in rubrics:
            try:
                request = JudgeRequest(
                    case_stable_key=case.stable_key,
                    frozen_task=dict(case.task),
                    criterion=rubric,
                    candidate_output=execution.final_text or "",
                    evidence_events=event_evidence,
                    evidence_sources=source_evidence,
                )
            except ValidationError as exc:
                raise Day4ContractError("frozen Judge input exceeds the P0 contract") from exc
            work_items.append(
                JudgeWorkItem(
                    request=request,
                    cached=_cached_judge_value(
                        session,
                        request=request,
                        runtime=runtime,
                        execution_id=execution.id,
                    ),
                )
            )
        return JudgeBundle(
            job_id=job.id,
            run_id=run.id,
            case_execution_id=execution.id,
            work_items=tuple(work_items),
            model_parameters=model_parameters,
        )


async def _evaluate_with_lease_guard(
    *,
    runtime: JudgeRuntime,
    request: JudgeRequest,
    heartbeat_task: asyncio.Task[None],
) -> JudgeRunResult:
    invocation = asyncio.create_task(runtime.provider.evaluate(request))
    try:
        done, _ = await asyncio.wait(
            {invocation, heartbeat_task}, return_when=asyncio.FIRST_COMPLETED
        )
        if heartbeat_task in done:
            try:
                heartbeat_task.result()
            except JobLeaseLostError:
                raise
            except Exception as exc:
                raise JobLeaseLostError("Judge heartbeat failed") from exc
            raise JobLeaseLostError("Judge heartbeat stopped before provider completed")
        result = await invocation
        validate_decision_for_request(result.decision, request)
        expected_cache = make_judge_cache_key(
            request, runtime.provider.evaluator_fingerprint
        )
        if (
            result.prompt_sha256 != runtime.provider.prompt_sha256
            or result.evaluator_fingerprint != runtime.provider.evaluator_fingerprint
            or result.cache_key != expected_cache
            or result.hard_rule_override is not False
        ):
            raise Day4ContractError("Judge provider returned unfrozen reproducibility metadata")
        return result
    finally:
        if not invocation.done():
            invocation.cancel()
            with suppress(asyncio.CancelledError):
                await invocation


def _judge_value_from_cache(value: CachedJudgeValue) -> JudgeValue:
    return JudgeValue(
        status=JudgeRunStatus.SUCCEEDED.value,
        decision=value.decision,
        attempts=0,
        prompt_sha256=value.prompt_sha256,
        evaluator_fingerprint=value.evaluator_fingerprint,
        cache_key=value.cache_key,
        cache_hit=True,
        requires_human_review=value.requires_human_review,
        evaluator_error_code=None,
        evaluator_error_detail=None,
        raw_result=value.raw_result,
        structured_result=dict(value.structured_result),
        usage=dict(value.usage),
    )


def _judge_value_from_result(result: JudgeRunResult) -> JudgeValue:
    return JudgeValue(
        status=result.status.value,
        decision=result.decision,
        attempts=result.attempts,
        prompt_sha256=result.prompt_sha256,
        evaluator_fingerprint=result.evaluator_fingerprint,
        cache_key=result.cache_key,
        cache_hit=False,
        requires_human_review=result.requires_human_review,
        evaluator_error_code=result.evaluator_error_code,
        evaluator_error_detail=result.evaluator_error_detail,
        structured_result=result.decision.model_dump(mode="json"),
        usage={},
    )


def _persist_judge_result(
    session: Any,
    *,
    execution: CaseExecution,
    value: JudgeValue,
    runtime: JudgeRuntime,
    model_parameters: Mapping[str, Any],
    checker_failed: bool,
    workspace_id: uuid.UUID,
    owner: str,
) -> None:
    decision = value.decision
    existing = session.scalar(
        select(JudgeResultRecord).where(
            JudgeResultRecord.case_execution_id == execution.id,
            JudgeResultRecord.criterion_id == decision.criterion_id,
            JudgeResultRecord.evaluator_fingerprint == value.evaluator_fingerprint,
        )
    )
    if existing is not None:
        if existing.cache_key != value.cache_key or existing.verdict != decision.verdict.value:
            raise Day4ContractError("existing Judge result conflicts with frozen evaluation")
        return
    requires_review = value.requires_human_review or (
        checker_failed and decision.verdict is JudgeVerdict.PASS
    )
    structured = value.structured_result or decision.model_dump(mode="json")
    record = JudgeResultRecord(
        case_execution_id=execution.id,
        criterion_id=decision.criterion_id,
        status=value.status,
        verdict=decision.verdict.value,
        score=decision.score,
        confidence=decision.confidence,
        reason_summary=decision.reason_summary,
        evidence_event_ids=list(decision.evidence_event_ids),
        evidence_source_ids=list(decision.evidence_source_ids),
        provider=runtime.provider_name,
        model=runtime.model_name,
        model_parameters=dict(model_parameters),
        prompt_sha256=value.prompt_sha256,
        raw_result=value.raw_result,
        structured_result=structured,
        usage=dict(value.usage or {}),
        attempts=value.attempts,
        evaluator_fingerprint=value.evaluator_fingerprint,
        cache_key=value.cache_key,
        cache_hit=value.cache_hit,
        requires_human_review=requires_review,
        hard_rule_override=False,
        evaluator_error_code=value.evaluator_error_code,
        evaluator_error_detail=value.evaluator_error_detail,
    )
    session.add(record)
    session.flush()
    payload = {
        "judge_result_id": str(record.id),
        "criterion_id": record.criterion_id,
        "status": record.status,
        "verdict": record.verdict,
        "score": record.score,
        "confidence": record.confidence,
        "reason_summary": record.reason_summary,
        "evidence_event_ids": list(record.evidence_event_ids),
        "evidence_source_ids": list(record.evidence_source_ids),
        "evaluator_fingerprint": record.evaluator_fingerprint,
        "cache_hit": record.cache_hit,
        "requires_human_review": record.requires_human_review,
        "hard_rule_override": False,
    }
    refs = list(record.evidence_event_ids) + list(record.evidence_source_ids)
    _append_evaluation_trace(
        session,
        execution=execution,
        kind="judge",
        identity=f"{record.criterion_id}:{record.evaluator_fingerprint}",
        status=record.status,
        payload=payload,
        evidence_refs=refs,
    )
    append_audit(
        session,
        workspace_id=workspace_id,
        actor_type="WORKER",
        actor_id=owner,
        action="judge_result.created",
        entity_type="judge_result",
        entity_id=record.id,
        after_state=record.status,
        details={
            "case_execution_id": str(execution.id),
            "criterion_id": record.criterion_id,
            "verdict": record.verdict,
            "cache_hit": record.cache_hit,
            "requires_human_review": record.requires_human_review,
        },
    )


def _judge_outcome(session: Any, execution_id: uuid.UUID) -> tuple[CaseOutcome, str | None]:
    checker_results = list(
        session.scalars(
            select(CheckerResultRecord).where(
                CheckerResultRecord.case_execution_id == execution_id
            )
        )
    )
    judge_results = list(
        session.scalars(
            select(JudgeResultRecord).where(
                JudgeResultRecord.case_execution_id == execution_id
            )
        )
    )
    # Deterministic failures are authoritative.  A provider error or high
    # semantic score cannot replace an already established Rule failure.
    if any(item.status == CheckerStatus.FAIL.value for item in checker_results):
        return CaseOutcome.FAIL, None
    if any(item.status == CheckerStatus.INCONCLUSIVE.value for item in checker_results):
        return CaseOutcome.INCONCLUSIVE_TRACE, "CHECKER_INCONCLUSIVE"
    if any(item.status == JudgeRunStatus.EVALUATOR_ERROR.value for item in judge_results):
        return CaseOutcome.EVALUATOR_ERROR, "JUDGE_EVALUATOR_ERROR"
    if any(item.verdict == JudgeVerdict.ABSTAIN.value for item in judge_results):
        return CaseOutcome.INCONCLUSIVE_TRACE, "JUDGE_ABSTAINED"
    if any(item.requires_human_review for item in judge_results):
        return CaseOutcome.INCONCLUSIVE_TRACE, "JUDGE_REVIEW_REQUIRED"
    if any(item.verdict == JudgeVerdict.FAIL.value for item in judge_results):
        return CaseOutcome.FAIL, None
    if not judge_results:
        return CaseOutcome.EVALUATOR_ERROR, "JUDGE_RESULT_MISSING"
    return CaseOutcome.PASS, None


def _judge_summary(session: Any, run_id: uuid.UUID) -> dict[str, Any]:
    status_rows = session.execute(
        select(JudgeResultRecord.status, func.count())
        .join(CaseExecution, CaseExecution.id == JudgeResultRecord.case_execution_id)
        .where(CaseExecution.run_id == run_id)
        .group_by(JudgeResultRecord.status)
    )
    verdict_rows = session.execute(
        select(JudgeResultRecord.verdict, func.count())
        .join(CaseExecution, CaseExecution.id == JudgeResultRecord.case_execution_id)
        .where(CaseExecution.run_id == run_id)
        .group_by(JudgeResultRecord.verdict)
    )
    return {
        "result_status_counts": {status: int(count) for status, count in status_rows},
        "verdict_counts": {verdict: int(count) for verdict, count in verdict_rows},
    }


def _judge_fan_in(
    session: Any,
    *,
    run: EvaluationRun,
    workspace_id: uuid.UUID,
    actor_id: str,
) -> None:
    if run.state != EvaluationRunState.JUDGING.value:
        return
    if _active_stage_jobs(session, run_id=run.id, kind=JUDGE_JOB_KIND):
        return
    summary = _judge_summary(session, run.id)
    run.summary = {**dict(run.summary), "judging": summary}
    _transition_run_to_diagnosing(
        session,
        run=run,
        workspace_id=workspace_id,
        actor_id=actor_id,
        reason="judge_fan_in_complete",
    )


def _persist_judge_evaluation(
    *,
    bundle: JudgeBundle,
    values: Sequence[JudgeValue],
    runtime: JudgeRuntime,
    owner: str,
) -> None:
    with SessionLocal.begin() as session:
        job = _owned_job(session, job_id=bundle.job_id, owner=owner)
        run = session.scalar(
            select(EvaluationRun).where(EvaluationRun.id == bundle.run_id).with_for_update()
        )
        execution = session.scalar(
            select(CaseExecution)
            .where(CaseExecution.id == bundle.case_execution_id)
            .with_for_update()
        )
        if run is None or execution is None:
            raise Day4ContractError("Judge resources disappeared before commit")
        if run.state in {
            EvaluationRunState.CANCEL_REQUESTED.value,
            EvaluationRunState.CANCELLED.value,
        } or execution.processing_state == CaseExecutionState.TERMINAL.value:
            mark_succeeded(session, job_id=job.id, owner=owner)
            _finish_cancelled_run(
                session,
                run=run,
                workspace_id=job.workspace_id,
                actor_id=owner,
            )
            return
        if (
            run.state != EvaluationRunState.JUDGING.value
            or execution.processing_state != CaseExecutionState.EVALUATING.value
        ):
            raise Day4ContractError("Judge result arrived outside JUDGING/EVALUATING")
        _validate_runtime_snapshot(run, runtime)
        checker_failed = bool(
            session.scalar(
                select(CheckerResultRecord.id)
                .where(
                    CheckerResultRecord.case_execution_id == execution.id,
                    CheckerResultRecord.status == CheckerStatus.FAIL.value,
                )
                .limit(1)
            )
        )
        for value in values:
            _persist_judge_result(
                session,
                execution=execution,
                value=value,
                runtime=runtime,
                model_parameters=bundle.model_parameters,
                checker_failed=checker_failed,
                workspace_id=job.workspace_id,
                owner=owner,
            )
        outcome, error_code = _judge_outcome(session, execution.id)
        _transition_execution(
            session,
            execution=execution,
            workspace_id=job.workspace_id,
            actor_id=owner,
            target=CaseExecutionState.TERMINAL,
            outcome=outcome,
            error_code=error_code,
            action="case_execution.evaluated",
        )
        mark_succeeded(session, job_id=job.id, owner=owner)
        append_run_event(
            session,
            run=run,
            event_type="case.judged",
            data={
                "case_execution_id": str(execution.id),
                "processing_state": execution.processing_state,
                "outcome": execution.outcome,
                "judge_result_count": len(values),
                "cache_hit_count": sum(1 for value in values if value.cache_hit),
            },
        )
        _judge_fan_in(
            session,
            run=run,
            workspace_id=job.workspace_id,
            actor_id=owner,
        )


def mark_dead_evaluation_resource(session: Any, job: Job, actor_id: str) -> None:
    """Terminate the Case paired with a final-attempt checker or Judge Job."""

    if job.kind not in EVALUATION_JOB_KINDS:
        return
    payload = dict(job.payload_json)
    execution_value = payload.get("case_execution_id")
    if execution_value is None or job.run_id is None:
        return
    try:
        execution_id = uuid.UUID(str(execution_value))
    except ValueError:
        return
    run = session.scalar(
        select(EvaluationRun).where(EvaluationRun.id == job.run_id).with_for_update()
    )
    execution = session.scalar(
        select(CaseExecution)
        .where(CaseExecution.id == execution_id)
        .with_for_update()
    )
    if run is None or execution is None or execution.run_id != run.id:
        return
    if execution.processing_state != CaseExecutionState.TERMINAL.value:
        if execution.processing_state == CaseExecutionState.CAPTURED.value:
            _transition_execution(
                session,
                execution=execution,
                workspace_id=job.workspace_id,
                actor_id=actor_id,
                target=CaseExecutionState.EVALUATING,
                action="case_execution.evaluation_started",
            )
        outcome = (
            CaseOutcome.CANCELLED
            if run.state
            in {
                EvaluationRunState.CANCEL_REQUESTED.value,
                EvaluationRunState.CANCELLED.value,
            }
            else CaseOutcome.EVALUATOR_ERROR
        )
        terminal_error_code = (
            job.last_error_code
            if job.last_error_code
            in {
                DAY4_DATA_CONTRACT_ERROR_CODE,
                "JUDGE_PROVIDER_UNAVAILABLE",
            }
            else "CHECKER_JOB_DEAD"
            if job.kind == CHECKER_JOB_KIND
            else "JUDGE_JOB_DEAD"
        )
        _transition_execution(
            session,
            execution=execution,
            workspace_id=job.workspace_id,
            actor_id=actor_id,
            target=CaseExecutionState.TERMINAL,
            outcome=outcome,
            error_code=terminal_error_code,
            action="case_execution.evaluator_failed",
        )
    append_run_event(
        session,
        run=run,
        event_type="case.evaluator_failed",
        data={
            "case_execution_id": str(execution.id),
            "job_kind": job.kind,
            "outcome": execution.outcome,
            "error_code": execution.error_code,
        },
    )
    if run.state == EvaluationRunState.CANCEL_REQUESTED.value:
        _finish_cancelled_run(
            session,
            run=run,
            workspace_id=job.workspace_id,
            actor_id=actor_id,
        )
    elif job.kind == CHECKER_JOB_KIND:
        _checker_fan_in(
            session,
            run=run,
            workspace_id=job.workspace_id,
            actor_id=actor_id,
        )
    else:
        _judge_fan_in(
            session,
            run=run,
            workspace_id=job.workspace_id,
            actor_id=actor_id,
        )


def _record_failure(*, job_id: uuid.UUID, owner: str, exc: Exception) -> None:
    error_code, error_detail = _safe_error(exc)
    with SessionLocal.begin() as session:
        job = mark_failed(
            session,
            job_id=job_id,
            owner=owner,
            error_code=error_code,
            error_detail=error_detail,
            retryable=not isinstance(exc, JudgeRuntimeUnavailableError),
        )
        if job.state == JobState.DEAD.value:
            mark_dead_evaluation_resource(session, job, owner)


async def process_one_evaluation_job(
    *, owner: str, judge_runtime: JudgeRuntime | None
) -> bool:
    leased = await asyncio.to_thread(_lease, owner)
    if leased is None:
        return False
    job_id, kind = leased
    stop = asyncio.Event()
    heartbeat_task = asyncio.create_task(_heartbeat_loop(job_id, owner, stop))
    try:
        if kind == CHECKER_JOB_KIND:
            bundle = await asyncio.to_thread(
                _load_checker_bundle, job_id=job_id, owner=owner
            )
            if bundle is None:
                await asyncio.to_thread(_ack_obsolete_job, job_id=job_id, owner=owner)
                return True
            evaluation = None
            if bundle.provisional_outcome is None:
                evaluation = await asyncio.to_thread(
                    evaluate_builtin_checkers,
                    bundle.case,
                    bundle.canonical_result,
                    bundle.trace_events,
                    bundle.evidence_level,
                    bundle.trace_evidence_level,
                )
            await asyncio.to_thread(
                _persist_checker_evaluation,
                bundle=bundle,
                evaluation=evaluation,
                owner=owner,
            )
        elif kind == JUDGE_JOB_KIND:
            if judge_runtime is None:
                raise JudgeRuntimeUnavailableError(
                    "configured Judge provider is unavailable"
                )
            bundle = await asyncio.to_thread(
                _load_judge_bundle,
                job_id=job_id,
                owner=owner,
                runtime=judge_runtime,
            )
            if bundle is None:
                await asyncio.to_thread(_ack_obsolete_job, job_id=job_id, owner=owner)
                return True
            values: list[JudgeValue] = []
            for item in bundle.work_items:
                if item.cached is not None:
                    values.append(_judge_value_from_cache(item.cached))
                    continue
                result = await _evaluate_with_lease_guard(
                    runtime=judge_runtime,
                    request=item.request,
                    heartbeat_task=heartbeat_task,
                )
                values.append(_judge_value_from_result(result))
            await asyncio.to_thread(
                _persist_judge_evaluation,
                bundle=bundle,
                values=values,
                runtime=judge_runtime,
                owner=owner,
            )
        else:
            raise Day4ContractError("unsupported evaluation Job kind")
    except JobLeaseLostError:
        logger.warning("evaluation Job lease lost job_id=%s kind=%s", job_id, kind)
    except Exception as exc:
        error_code, _ = _safe_error(exc)
        logger.error(
            "evaluation Job failed job_id=%s kind=%s error_code=%s",
            job_id,
            kind,
            error_code,
        )
        with suppress(JobLeaseLostError):
            await asyncio.to_thread(_record_failure, job_id=job_id, owner=owner, exc=exc)
    finally:
        stop.set()
        with suppress(asyncio.CancelledError, Exception):
            await heartbeat_task
    return True


__all__ = [
    "CHECKER_JOB_KIND",
    "CHECKER_STAGE_VERSION",
    "Day4ContractError",
    "EVALUATION_JOB_KINDS",
    "JUDGE_JOB_KIND",
    "JUDGE_STAGE_VERSION",
    "mark_dead_evaluation_resource",
    "process_one_evaluation_job",
]
