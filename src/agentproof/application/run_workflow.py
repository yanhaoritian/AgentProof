from __future__ import annotations

import uuid
from dataclasses import dataclass
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from agentproof.application.run_events import append_run_event
from agentproof.domain.enums import CaseExecutionState, CaseOutcome, EvaluationRunState
from agentproof.domain.state_machines import transition_case_execution, transition_run
from agentproof.infrastructure.audit import append_audit
from agentproof.infrastructure.db.models import (
    CaseExecution,
    EvaluationRun,
    Project,
    TestCase,
    TraceEventRecord,
)
from agentproof.infrastructure.idempotency import (
    canonical_request_hash,
    find_stored_response,
    save_response,
)


class RunWorkflowError(ValueError):
    pass


@dataclass(frozen=True)
class RunWriteResult:
    response: dict[str, Any]
    status_code: int
    replayed: bool


def _execution_payload(execution: CaseExecution, stable_key: str) -> dict[str, Any]:
    return {
        "id": str(execution.id),
        "run_id": str(execution.run_id),
        "test_case_id": str(execution.test_case_id),
        "stable_key": stable_key,
        "processing_state": execution.processing_state,
        "outcome": execution.outcome,
        "canonical_result": dict(execution.canonical_result),
        "final_text": execution.final_text,
        "structured_output": execution.structured_output,
        "tool_calls": list(execution.tool_calls),
        "retrieved_documents": list(execution.retrieved_documents),
        "raw_response_artifact_id": (
            str(execution.raw_response_artifact_id)
            if execution.raw_response_artifact_id
            else None
        ),
        "trace_id": str(execution.trace_id) if execution.trace_id else None,
        "external_trace_id": execution.external_trace_id,
        "latency_ms": execution.latency_ms,
        "usage": dict(execution.usage),
        "http_status": execution.http_status,
        "delivery_status": execution.delivery_status,
        "error_code": execution.error_code,
        "error_detail": execution.error_detail,
        "created_at": execution.created_at.isoformat(),
        "updated_at": execution.updated_at.isoformat(),
    }


def load_run_cases(session: Session, run_id: uuid.UUID) -> dict[str, Any]:
    if session.get(EvaluationRun, run_id) is None:
        raise RunWorkflowError("run not found")
    rows = session.execute(
        select(CaseExecution, TestCase.stable_key)
        .join(TestCase, TestCase.id == CaseExecution.test_case_id)
        .where(CaseExecution.run_id == run_id)
        .order_by(TestCase.stable_key)
    )
    return {
        "run_id": str(run_id),
        "cases": [_execution_payload(execution, stable_key) for execution, stable_key in rows],
    }


def load_case_execution(session: Session, execution_id: uuid.UUID) -> dict[str, Any]:
    row = session.execute(
        select(CaseExecution, TestCase.stable_key)
        .join(TestCase, TestCase.id == CaseExecution.test_case_id)
        .where(CaseExecution.id == execution_id)
    ).one_or_none()
    if row is None:
        raise RunWorkflowError("case execution not found")
    return _execution_payload(row[0], row[1])


def load_case_trace(session: Session, execution_id: uuid.UUID) -> dict[str, Any]:
    execution = session.get(CaseExecution, execution_id)
    if execution is None:
        raise RunWorkflowError("case execution not found")
    events = list(
        session.scalars(
            select(TraceEventRecord)
            .where(TraceEventRecord.case_execution_id == execution.id)
            .order_by(TraceEventRecord.seq, TraceEventRecord.created_at)
        )
    )
    return {
        "case_execution_id": str(execution.id),
        "trace_id": str(execution.trace_id) if execution.trace_id else None,
        "events": [
            {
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
                "payload_artifact_id": (
                    str(event.payload_artifact_id) if event.payload_artifact_id else None
                ),
                "state_before_hash": event.state_before_hash,
                "state_after_hash": event.state_after_hash,
                "approval_id": event.approval_id,
                "evidence_refs": list(event.evidence_refs),
                "redaction_applied": event.redaction_applied,
                "external_correlation_id": event.external_correlation_id,
            }
            for event in events
        ],
    }


def cancel_run(
    session: Session,
    *,
    run_id: uuid.UUID,
    idempotency_key: str,
    actor_id: str,
    request_id: str | None,
) -> RunWriteResult:
    run = session.scalar(
        select(EvaluationRun).where(EvaluationRun.id == run_id).with_for_update()
    )
    if run is None:
        raise RunWorkflowError("run not found")
    project = session.get(Project, run.project_id)
    if project is None:
        raise RunWorkflowError("run project not found")
    payload: dict[str, Any] = {}
    request_hash = canonical_request_hash(payload)
    route_key = f"POST /v1/runs/{run.id}/cancel"
    stored = find_stored_response(
        session,
        workspace_id=project.workspace_id,
        route_key=route_key,
        idempotency_key=idempotency_key,
        request_hash=request_hash,
    )
    if stored is not None:
        return RunWriteResult(stored.body, stored.status_code, True)
    previous = EvaluationRunState(run.state)
    if previous is EvaluationRunState.CREATED:
        run.state = transition_run(previous, EvaluationRunState.CANCELLED).value
    elif previous in {
        EvaluationRunState.QUEUED,
        EvaluationRunState.PREPARING,
        EvaluationRunState.RUNNING,
        EvaluationRunState.CHECKING,
        EvaluationRunState.JUDGING,
    }:
        run.state = transition_run(previous, EvaluationRunState.CANCEL_REQUESTED).value
    else:
        raise RunWorkflowError("run cannot be cancelled from its current state")
    append_audit(
        session,
        workspace_id=project.workspace_id,
        actor_type="USER",
        actor_id=actor_id,
        action="run.cancel_requested" if run.state == "CANCEL_REQUESTED" else "run.cancelled",
        entity_type="evaluation_run",
        entity_id=run.id,
        before_state=previous.value,
        after_state=run.state,
        request_id=request_id,
    )

    executions = list(
        session.scalars(
            select(CaseExecution)
            .where(CaseExecution.run_id == run.id)
            .with_for_update()
        )
    )
    for execution in executions:
        state = CaseExecutionState(execution.processing_state)
        if state not in {
            CaseExecutionState.PENDING,
            CaseExecutionState.CAPTURED,
            CaseExecutionState.EVALUATING,
        }:
            continue
        execution.processing_state = transition_case_execution(
            state,
            CaseExecutionState.TERMINAL,
            outcome=CaseOutcome.CANCELLED,
        ).value
        execution.outcome = CaseOutcome.CANCELLED.value
        append_audit(
            session,
            workspace_id=project.workspace_id,
            actor_type="USER",
            actor_id=actor_id,
            action="case_execution.cancelled",
            entity_type="case_execution",
            entity_id=execution.id,
            before_state=state.value,
            after_state=execution.processing_state,
            request_id=request_id,
        )
    if run.state == EvaluationRunState.CANCEL_REQUESTED.value and all(
        item.processing_state == CaseExecutionState.TERMINAL.value for item in executions
    ):
        requested = EvaluationRunState(run.state)
        run.state = transition_run(requested, EvaluationRunState.CANCELLED).value
        append_audit(
            session,
            workspace_id=project.workspace_id,
            actor_type="USER",
            actor_id=actor_id,
            action="run.cancelled",
            entity_type="evaluation_run",
            entity_id=run.id,
            before_state=requested.value,
            after_state=run.state,
            request_id=request_id,
        )
    append_run_event(
        session,
        run=run,
        event_type="run.cancelled" if run.state == "CANCELLED" else "run.cancel_requested",
        data={"state": run.state},
    )
    response = {"id": str(run.id), "state": run.state}
    save_response(
        session,
        workspace_id=project.workspace_id,
        route_key=route_key,
        idempotency_key=idempotency_key,
        request_hash=request_hash,
        status_code=200,
        body=response,
    )
    return RunWriteResult(response, 200, False)
