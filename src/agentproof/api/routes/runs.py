import asyncio
import json
import uuid

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Response, status
from fastapi.responses import StreamingResponse
from sqlalchemy import select
from sqlalchemy.orm import Session

from agentproof.api.dependencies import get_db
from agentproof.api.schemas.runs import (
    CaseExecutionResponse,
    CaseTraceResponse,
    RunActionResponse,
    RunCasesResponse,
    RunCreate,
    RunCreateResponse,
    RunResponse,
)
from agentproof.application.create_run import (
    RunNotFoundError,
    RunPreconditionError,
    create_run,
    retry_failed_run,
)
from agentproof.application.run_workflow import (
    RunWorkflowError,
    cancel_run,
    load_case_execution,
    load_case_trace,
    load_run_cases,
)
from agentproof.infrastructure.db.models import EvaluationRun, RunEvent
from agentproof.infrastructure.db.session import SessionLocal
from agentproof.infrastructure.idempotency import IdempotencyConflictError


router = APIRouter(tags=["runs"])


@router.post(
    "/v1/projects/{project_id}/runs",
    response_model=RunCreateResponse,
    status_code=status.HTTP_202_ACCEPTED,
)
def post_run(
    project_id: uuid.UUID,
    command: RunCreate,
    response: Response,
    session: Session = Depends(get_db),
    idempotency_key: str = Header(min_length=1, max_length=200, alias="Idempotency-Key"),
    actor_id: str = Header(default="local-user", alias="X-Actor-Id"),
    request_id: str | None = Header(default=None, alias="X-Request-Id"),
) -> dict[str, object]:
    try:
        with session.begin():
            result = create_run(
                session,
                project_id=project_id,
                command=command,
                idempotency_key=idempotency_key,
                actor_id=actor_id,
                request_id=request_id,
            )
    except IdempotencyConflictError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    except RunPreconditionError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    if result.replayed:
        response.headers["Idempotency-Replayed"] = "true"
    return result.response


@router.get("/v1/runs/{run_id}", response_model=RunResponse)
def get_run(run_id: uuid.UUID, session: Session = Depends(get_db)) -> EvaluationRun:
    run = session.get(EvaluationRun, run_id)
    if run is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="run not found")
    return run


@router.get("/v1/runs/{run_id}/cases", response_model=RunCasesResponse)
def get_run_cases(run_id: uuid.UUID, session: Session = Depends(get_db)) -> dict[str, object]:
    try:
        return load_run_cases(session, run_id)
    except RunWorkflowError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc


@router.get("/v1/case-executions/{execution_id}", response_model=CaseExecutionResponse)
def get_case_execution(
    execution_id: uuid.UUID, session: Session = Depends(get_db)
) -> dict[str, object]:
    try:
        return load_case_execution(session, execution_id)
    except RunWorkflowError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc


@router.get("/v1/case-executions/{execution_id}/trace", response_model=CaseTraceResponse)
def get_case_trace(
    execution_id: uuid.UUID, session: Session = Depends(get_db)
) -> dict[str, object]:
    try:
        return load_case_trace(session, execution_id)
    except RunWorkflowError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc


@router.post("/v1/runs/{run_id}/cancel", response_model=RunActionResponse)
def post_cancel_run(
    run_id: uuid.UUID,
    response: Response,
    session: Session = Depends(get_db),
    idempotency_key: str = Header(min_length=1, max_length=200, alias="Idempotency-Key"),
    actor_id: str = Header(default="local-user", alias="X-Actor-Id"),
    request_id: str | None = Header(default=None, alias="X-Request-Id"),
) -> dict[str, object]:
    try:
        with session.begin():
            result = cancel_run(
                session,
                run_id=run_id,
                idempotency_key=idempotency_key,
                actor_id=actor_id,
                request_id=request_id,
            )
    except (RunWorkflowError, IdempotencyConflictError) as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    if result.replayed:
        response.headers["Idempotency-Replayed"] = "true"
    return result.response


@router.post(
    "/v1/runs/{run_id}/retry",
    response_model=RunCreateResponse,
    status_code=status.HTTP_202_ACCEPTED,
)
def post_retry_run(
    run_id: uuid.UUID,
    response: Response,
    session: Session = Depends(get_db),
    idempotency_key: str = Header(min_length=1, max_length=200, alias="Idempotency-Key"),
    actor_id: str = Header(default="local-user", alias="X-Actor-Id"),
    request_id: str | None = Header(default=None, alias="X-Request-Id"),
) -> dict[str, object]:
    try:
        with session.begin():
            result = retry_failed_run(
                session,
                run_id=run_id,
                idempotency_key=idempotency_key,
                actor_id=actor_id,
                request_id=request_id,
            )
    except RunNotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except (RunPreconditionError, IdempotencyConflictError) as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    if result.replayed:
        response.headers["Idempotency-Replayed"] = "true"
    return result.response


def _read_run_events(run_id: uuid.UUID, after: int) -> tuple[list[RunEvent], str | None]:
    with SessionLocal() as session:
        run = session.get(EvaluationRun, run_id)
        if run is None:
            return [], None
        events = list(
            session.scalars(
                select(RunEvent)
                .where(RunEvent.run_id == run_id, RunEvent.event_no > after)
                .order_by(RunEvent.event_no)
                .limit(100)
            )
        )
        return events, run.state


@router.get("/v1/runs/{run_id}/events")
async def stream_run_events(
    run_id: uuid.UUID,
    after: int = Query(default=0, ge=0),
    last_event_id: str | None = Header(default=None, alias="Last-Event-ID"),
) -> StreamingResponse:
    if last_event_id is not None:
        try:
            after = max(after, int(last_event_id))
        except ValueError as exc:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail="Last-Event-ID must be an integer cursor",
            ) from exc
    initial_events, initial_state = await asyncio.to_thread(_read_run_events, run_id, after)
    if initial_state is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="run not found")

    async def generate():
        cursor = after
        buffered = initial_events
        state = initial_state
        while True:
            events = buffered
            buffered = []
            if not events:
                events, state = await asyncio.to_thread(_read_run_events, run_id, cursor)
            for event in events:
                cursor = event.event_no
                body = json.dumps(event.data, ensure_ascii=False, separators=(",", ":"))
                yield f"id: {event.event_no}\nevent: {event.event_type}\ndata: {body}\n\n"
            if state in {"COMPLETED", "CANCELLED", "FAILED"}:
                remaining, state = await asyncio.to_thread(_read_run_events, run_id, cursor)
                if not remaining:
                    break
                buffered = remaining
                continue
            if not events:
                yield ": heartbeat\n\n"
            await asyncio.sleep(0.5)

    return StreamingResponse(
        generate(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )
