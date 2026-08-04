import uuid

from fastapi import APIRouter, Depends, Header, HTTPException, Response, status
from sqlalchemy.orm import Session

from agentproof.api.dependencies import get_db
from agentproof.api.schemas.evaluations import (
    CaseEvaluationResponse,
    HumanReviewCreate,
    HumanReviewResponse,
)
from agentproof.application.human_review_workflow import (
    HumanReviewWorkflowError,
    create_human_review,
    load_case_evaluation,
)
from agentproof.infrastructure.idempotency import IdempotencyConflictError


router = APIRouter(tags=["evaluations"])


@router.get(
    "/v1/case-executions/{execution_id}/evaluation",
    response_model=CaseEvaluationResponse,
)
def get_case_evaluation(
    execution_id: uuid.UUID,
    session: Session = Depends(get_db),
) -> dict[str, object]:
    try:
        return load_case_evaluation(session, execution_id)
    except HumanReviewWorkflowError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc


@router.post(
    "/v1/case-executions/{execution_id}/reviews",
    response_model=HumanReviewResponse,
    status_code=status.HTTP_201_CREATED,
)
def post_human_review(
    execution_id: uuid.UUID,
    command: HumanReviewCreate,
    response: Response,
    session: Session = Depends(get_db),
    idempotency_key: str = Header(min_length=1, max_length=200, alias="Idempotency-Key"),
    operator_id: str = Header(
        default="local-user",
        min_length=1,
        max_length=200,
        pattern=r".*\S.*",
        alias="X-Actor-Id",
    ),
    request_id: str | None = Header(
        default=None,
        max_length=200,
        alias="X-Request-Id",
    ),
) -> dict[str, object]:
    try:
        with session.begin():
            result = create_human_review(
                session,
                execution_id=execution_id,
                command=command,
                idempotency_key=idempotency_key,
                operator_id=operator_id,
                request_id=request_id,
            )
    except IdempotencyConflictError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    except HumanReviewWorkflowError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    if result.replayed:
        response.headers["Idempotency-Replayed"] = "true"
    return result.response
