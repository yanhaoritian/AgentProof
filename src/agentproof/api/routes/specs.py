from __future__ import annotations

import uuid

from fastapi import APIRouter, Depends, Header, HTTPException, Response, status
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from agentproof.api.dependencies import get_db
from agentproof.api.schemas.specs import (
    CapabilityCreate,
    CapabilityUpdate,
    ChecksumAction,
    OperationAccepted,
    SpecVersionCreate,
    SpecVersionResponse,
)
from agentproof.application.spec_workflow import (
    SpecWorkflowError,
    confirm_spec_version,
    create_capability,
    create_spec_version,
    delete_capability,
    enqueue_normalization,
    load_spec_payload,
    update_capability,
)
from agentproof.config import get_settings
from agentproof.domain.errors import InvalidStateTransition
from agentproof.infrastructure.artifacts import LocalArtifactStore
from agentproof.infrastructure.idempotency import IdempotencyConflictError


router = APIRouter(tags=["specs"])


def _raise_write_error(exc: Exception) -> None:
    if isinstance(exc, IdempotencyConflictError):
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    if isinstance(exc, (SpecWorkflowError, InvalidStateTransition)):
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    if isinstance(exc, IntegrityError):
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="write conflicts with current data") from exc
    raise exc


@router.post(
    "/v1/projects/{project_id}/spec-versions",
    response_model=SpecVersionResponse,
    status_code=status.HTTP_201_CREATED,
)
def post_spec_version(
    project_id: uuid.UUID,
    command: SpecVersionCreate,
    response: Response,
    session: Session = Depends(get_db),
    idempotency_key: str = Header(min_length=1, max_length=200, alias="Idempotency-Key"),
    actor_id: str = Header(default="local-user", alias="X-Actor-Id"),
    request_id: str | None = Header(default=None, alias="X-Request-Id"),
) -> dict[str, object]:
    try:
        with session.begin():
            result = create_spec_version(
                session,
                project_id=project_id,
                command=command,
                artifact_store=LocalArtifactStore(get_settings().artifact_root),
                idempotency_key=idempotency_key,
                actor_id=actor_id,
                request_id=request_id,
            )
    except Exception as exc:
        _raise_write_error(exc)
    if result.replayed:
        response.headers["Idempotency-Replayed"] = "true"
    return result.response


@router.get("/v1/spec-versions/{spec_version_id}", response_model=SpecVersionResponse)
def get_spec_version(
    spec_version_id: uuid.UUID, session: Session = Depends(get_db)
) -> dict[str, object]:
    try:
        return load_spec_payload(session, spec_version_id)
    except SpecWorkflowError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc


@router.post(
    "/v1/spec-versions/{spec_version_id}/normalize",
    response_model=OperationAccepted,
    status_code=status.HTTP_202_ACCEPTED,
)
def post_normalize_spec(
    spec_version_id: uuid.UUID,
    response: Response,
    session: Session = Depends(get_db),
    idempotency_key: str = Header(min_length=1, max_length=200, alias="Idempotency-Key"),
    actor_id: str = Header(default="local-user", alias="X-Actor-Id"),
    request_id: str | None = Header(default=None, alias="X-Request-Id"),
) -> dict[str, object]:
    try:
        with session.begin():
            result = enqueue_normalization(
                session,
                spec_version_id=spec_version_id,
                idempotency_key=idempotency_key,
                actor_id=actor_id,
                request_id=request_id,
            )
    except Exception as exc:
        _raise_write_error(exc)
    if result.replayed:
        response.headers["Idempotency-Replayed"] = "true"
    return result.response


@router.post(
    "/v1/spec-versions/{spec_version_id}/confirm",
    response_model=SpecVersionResponse,
)
def post_confirm_spec(
    spec_version_id: uuid.UUID,
    command: ChecksumAction,
    response: Response,
    session: Session = Depends(get_db),
    idempotency_key: str = Header(min_length=1, max_length=200, alias="Idempotency-Key"),
    actor_id: str = Header(default="local-user", alias="X-Actor-Id"),
    request_id: str | None = Header(default=None, alias="X-Request-Id"),
) -> dict[str, object]:
    try:
        with session.begin():
            result = confirm_spec_version(
                session,
                spec_version_id=spec_version_id,
                submitted_checksum=command.checksum,
                idempotency_key=idempotency_key,
                actor_id=actor_id,
                request_id=request_id,
            )
    except Exception as exc:
        _raise_write_error(exc)
    if result.replayed:
        response.headers["Idempotency-Replayed"] = "true"
    return result.response


@router.post(
    "/v1/spec-versions/{spec_version_id}/capabilities",
    response_model=SpecVersionResponse,
    status_code=status.HTTP_201_CREATED,
)
def post_capability(
    spec_version_id: uuid.UUID,
    command: CapabilityCreate,
    response: Response,
    session: Session = Depends(get_db),
    idempotency_key: str = Header(min_length=1, max_length=200, alias="Idempotency-Key"),
    actor_id: str = Header(default="local-user", alias="X-Actor-Id"),
    request_id: str | None = Header(default=None, alias="X-Request-Id"),
) -> dict[str, object]:
    try:
        with session.begin():
            result = create_capability(
                session,
                spec_version_id=spec_version_id,
                command=command,
                idempotency_key=idempotency_key,
                actor_id=actor_id,
                request_id=request_id,
            )
    except Exception as exc:
        _raise_write_error(exc)
    if result.replayed:
        response.headers["Idempotency-Replayed"] = "true"
    return result.response


@router.patch(
    "/v1/spec-versions/{spec_version_id}/capabilities/{capability_id}",
    response_model=SpecVersionResponse,
)
def patch_capability(
    spec_version_id: uuid.UUID,
    capability_id: uuid.UUID,
    command: CapabilityUpdate,
    response: Response,
    session: Session = Depends(get_db),
    idempotency_key: str = Header(min_length=1, max_length=200, alias="Idempotency-Key"),
    actor_id: str = Header(default="local-user", alias="X-Actor-Id"),
    request_id: str | None = Header(default=None, alias="X-Request-Id"),
) -> dict[str, object]:
    try:
        with session.begin():
            result = update_capability(
                session,
                spec_version_id=spec_version_id,
                capability_id=capability_id,
                command=command,
                idempotency_key=idempotency_key,
                actor_id=actor_id,
                request_id=request_id,
            )
    except Exception as exc:
        _raise_write_error(exc)
    if result.replayed:
        response.headers["Idempotency-Replayed"] = "true"
    return result.response


@router.delete("/v1/spec-versions/{spec_version_id}/capabilities/{capability_id}")
def remove_capability(
    spec_version_id: uuid.UUID,
    capability_id: uuid.UUID,
    response: Response,
    session: Session = Depends(get_db),
    idempotency_key: str = Header(min_length=1, max_length=200, alias="Idempotency-Key"),
    actor_id: str = Header(default="local-user", alias="X-Actor-Id"),
    request_id: str | None = Header(default=None, alias="X-Request-Id"),
) -> dict[str, object]:
    try:
        with session.begin():
            result = delete_capability(
                session,
                spec_version_id=spec_version_id,
                capability_id=capability_id,
                idempotency_key=idempotency_key,
                actor_id=actor_id,
                request_id=request_id,
            )
    except Exception as exc:
        _raise_write_error(exc)
    if result.replayed:
        response.headers["Idempotency-Replayed"] = "true"
    return result.response

