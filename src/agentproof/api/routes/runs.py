import uuid

from fastapi import APIRouter, Depends, Header, HTTPException, Response, status
from sqlalchemy.orm import Session

from agentproof.api.dependencies import get_db
from agentproof.api.schemas.runs import RunCreate, RunCreateResponse, RunResponse
from agentproof.application.create_run import RunPreconditionError, create_run
from agentproof.infrastructure.db.models import EvaluationRun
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

