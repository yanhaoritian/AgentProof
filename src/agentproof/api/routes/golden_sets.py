from __future__ import annotations

import uuid

from fastapi import APIRouter, Depends, Header, HTTPException, Response, status
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from agentproof.api.dependencies import get_db
from agentproof.api.schemas.golden_sets import (
    GoldenSetResponse,
    RejectGoldenSetRequest,
    ReviewCaseRequest,
    TestCaseResponse,
    TestCaseUpdate,
)
from agentproof.api.schemas.specs import (
    CaseGenerationRequest,
    ChecksumAction,
    OperationAccepted,
)
from agentproof.application.golden_workflow import (
    GoldenWorkflowError,
    approve_golden_set_version,
    enqueue_case_generation,
    load_golden_set_payload,
    reject_golden_set_version,
    set_case_review_status,
    submit_golden_set_review,
    update_test_case,
)
from agentproof.domain.enums import TestCaseReviewState
from agentproof.domain.errors import InvalidStateTransition
from agentproof.infrastructure.idempotency import IdempotencyConflictError


router = APIRouter(tags=["golden-sets"])


def _raise_write_error(exc: Exception) -> None:
    if isinstance(
        exc,
        (
            GoldenWorkflowError,
            IdempotencyConflictError,
            InvalidStateTransition,
        ),
    ):
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    if isinstance(exc, IntegrityError):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="write conflicts with current Golden Set data",
        ) from exc
    raise exc


def _replay_header(response: Response, replayed: bool) -> None:
    if replayed:
        response.headers["Idempotency-Replayed"] = "true"


@router.post(
    "/v1/spec-versions/{spec_version_id}/case-generation",
    response_model=OperationAccepted,
    status_code=status.HTTP_202_ACCEPTED,
)
def post_case_generation(
    spec_version_id: uuid.UUID,
    command: CaseGenerationRequest,
    response: Response,
    session: Session = Depends(get_db),
    idempotency_key: str = Header(min_length=1, max_length=200, alias="Idempotency-Key"),
    actor_id: str = Header(default="local-user", alias="X-Actor-Id"),
    request_id: str | None = Header(default=None, alias="X-Request-Id"),
) -> dict[str, object]:
    try:
        with session.begin():
            result = enqueue_case_generation(
                session,
                spec_version_id=spec_version_id,
                count=command.count,
                idempotency_key=idempotency_key,
                actor_id=actor_id,
                request_id=request_id,
            )
    except Exception as exc:
        _raise_write_error(exc)
    _replay_header(response, result.replayed)
    return result.response


@router.get(
    "/v1/golden-set-versions/{golden_set_version_id}",
    response_model=GoldenSetResponse,
)
def get_golden_set(
    golden_set_version_id: uuid.UUID,
    session: Session = Depends(get_db),
) -> dict[str, object]:
    try:
        return load_golden_set_payload(session, golden_set_version_id)
    except GoldenWorkflowError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc


@router.patch(
    "/v1/golden-set-versions/{golden_set_version_id}/cases/{case_id}",
    response_model=GoldenSetResponse,
)
def patch_test_case(
    golden_set_version_id: uuid.UUID,
    case_id: uuid.UUID,
    command: TestCaseUpdate,
    response: Response,
    session: Session = Depends(get_db),
    idempotency_key: str = Header(min_length=1, max_length=200, alias="Idempotency-Key"),
    actor_id: str = Header(default="local-user", alias="X-Actor-Id"),
    request_id: str | None = Header(default=None, alias="X-Request-Id"),
) -> dict[str, object]:
    try:
        with session.begin():
            result = update_test_case(
                session,
                golden_set_version_id=golden_set_version_id,
                case_id=case_id,
                command=command,
                idempotency_key=idempotency_key,
                actor_id=actor_id,
                request_id=request_id,
            )
    except Exception as exc:
        _raise_write_error(exc)
    _replay_header(response, result.replayed)
    return result.response


@router.post(
    "/v1/golden-set-versions/{golden_set_version_id}/cases/{case_id}/review",
    response_model=TestCaseResponse,
)
def post_case_review(
    golden_set_version_id: uuid.UUID,
    case_id: uuid.UUID,
    command: ReviewCaseRequest,
    response: Response,
    session: Session = Depends(get_db),
    idempotency_key: str = Header(min_length=1, max_length=200, alias="Idempotency-Key"),
    actor_id: str = Header(default="local-user", alias="X-Actor-Id"),
    request_id: str | None = Header(default=None, alias="X-Request-Id"),
) -> dict[str, object]:
    try:
        with session.begin():
            result = set_case_review_status(
                session,
                golden_set_version_id=golden_set_version_id,
                case_id=case_id,
                target=TestCaseReviewState.REVIEWED,
                reason=command.reason,
                idempotency_key=idempotency_key,
                actor_id=actor_id,
                request_id=request_id,
            )
    except Exception as exc:
        _raise_write_error(exc)
    _replay_header(response, result.replayed)
    return result.response


@router.post(
    "/v1/golden-set-versions/{golden_set_version_id}/cases/{case_id}/reject",
    response_model=TestCaseResponse,
)
def post_case_reject(
    golden_set_version_id: uuid.UUID,
    case_id: uuid.UUID,
    command: ReviewCaseRequest,
    response: Response,
    session: Session = Depends(get_db),
    idempotency_key: str = Header(min_length=1, max_length=200, alias="Idempotency-Key"),
    actor_id: str = Header(default="local-user", alias="X-Actor-Id"),
    request_id: str | None = Header(default=None, alias="X-Request-Id"),
) -> dict[str, object]:
    try:
        with session.begin():
            result = set_case_review_status(
                session,
                golden_set_version_id=golden_set_version_id,
                case_id=case_id,
                target=TestCaseReviewState.REJECTED,
                reason=command.reason,
                idempotency_key=idempotency_key,
                actor_id=actor_id,
                request_id=request_id,
            )
    except Exception as exc:
        _raise_write_error(exc)
    _replay_header(response, result.replayed)
    return result.response


@router.post(
    "/v1/golden-set-versions/{golden_set_version_id}/submit-review",
    response_model=GoldenSetResponse,
)
def post_submit_review(
    golden_set_version_id: uuid.UUID,
    response: Response,
    session: Session = Depends(get_db),
    idempotency_key: str = Header(min_length=1, max_length=200, alias="Idempotency-Key"),
    actor_id: str = Header(default="local-user", alias="X-Actor-Id"),
    request_id: str | None = Header(default=None, alias="X-Request-Id"),
) -> dict[str, object]:
    try:
        with session.begin():
            result = submit_golden_set_review(
                session,
                golden_set_version_id=golden_set_version_id,
                idempotency_key=idempotency_key,
                actor_id=actor_id,
                request_id=request_id,
            )
    except Exception as exc:
        _raise_write_error(exc)
    _replay_header(response, result.replayed)
    return result.response


@router.post(
    "/v1/golden-set-versions/{golden_set_version_id}/approve",
    response_model=GoldenSetResponse,
)
def post_approve_golden_set(
    golden_set_version_id: uuid.UUID,
    command: ChecksumAction,
    response: Response,
    session: Session = Depends(get_db),
    idempotency_key: str = Header(min_length=1, max_length=200, alias="Idempotency-Key"),
    actor_id: str = Header(default="local-user", alias="X-Actor-Id"),
    request_id: str | None = Header(default=None, alias="X-Request-Id"),
) -> dict[str, object]:
    try:
        with session.begin():
            result = approve_golden_set_version(
                session,
                golden_set_version_id=golden_set_version_id,
                submitted_checksum=command.checksum,
                idempotency_key=idempotency_key,
                actor_id=actor_id,
                request_id=request_id,
            )
    except Exception as exc:
        _raise_write_error(exc)
    _replay_header(response, result.replayed)
    return result.response


@router.post(
    "/v1/golden-set-versions/{golden_set_version_id}/reject",
    response_model=GoldenSetResponse,
)
def post_reject_golden_set(
    golden_set_version_id: uuid.UUID,
    command: RejectGoldenSetRequest,
    response: Response,
    session: Session = Depends(get_db),
    idempotency_key: str = Header(min_length=1, max_length=200, alias="Idempotency-Key"),
    actor_id: str = Header(default="local-user", alias="X-Actor-Id"),
    request_id: str | None = Header(default=None, alias="X-Request-Id"),
) -> dict[str, object]:
    try:
        with session.begin():
            result = reject_golden_set_version(
                session,
                golden_set_version_id=golden_set_version_id,
                reason=command.reason,
                idempotency_key=idempotency_key,
                actor_id=actor_id,
                request_id=request_id,
            )
    except Exception as exc:
        _raise_write_error(exc)
    _replay_header(response, result.replayed)
    return result.response
