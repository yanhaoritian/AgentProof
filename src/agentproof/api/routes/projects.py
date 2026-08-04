from fastapi import APIRouter, Depends, Header, HTTPException, Response, status
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from agentproof.api.dependencies import get_db
from agentproof.api.schemas.projects import ProjectCreate, ProjectResponse
from agentproof.application.create_project import create_project
from agentproof.infrastructure.idempotency import IdempotencyConflictError


router = APIRouter(prefix="/v1/projects", tags=["projects"])


@router.post("", response_model=ProjectResponse, status_code=status.HTTP_201_CREATED)
def post_project(
    command: ProjectCreate,
    response: Response,
    session: Session = Depends(get_db),
    idempotency_key: str = Header(min_length=1, max_length=200, alias="Idempotency-Key"),
    actor_id: str = Header(default="local-user", alias="X-Actor-Id"),
    request_id: str | None = Header(default=None, alias="X-Request-Id"),
) -> dict[str, object]:
    try:
        with session.begin():
            result = create_project(
                session,
                command=command,
                idempotency_key=idempotency_key,
                actor_id=actor_id,
                request_id=request_id,
            )
    except IdempotencyConflictError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    except IntegrityError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="project already exists") from exc

    if result.replayed:
        response.headers["Idempotency-Replayed"] = "true"
    return result.response

