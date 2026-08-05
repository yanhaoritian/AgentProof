from __future__ import annotations

import uuid
from typing import Any

from fastapi import APIRouter, Depends, Header, HTTPException, Response, status
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from agentproof.api.dependencies import get_db
from agentproof.api.schemas.targets import (
    DryRunRequest,
    GenericHTTPTargetConfig,
    TargetCapabilitiesResponse,
    TargetCreate,
    TargetResponse,
    TargetValidationAccepted,
    TargetVersionCreate,
    TargetVersionResponse,
)
from agentproof.application.target_workflow import (
    TargetWorkflowError,
    create_target,
    create_target_version,
    enqueue_target_validation,
    load_target_capabilities,
    load_target_version,
)
from agentproof.config import get_settings
from agentproof.domain.errors import InvalidStateTransition
from agentproof.infrastructure.artifacts import LocalArtifactStore
from agentproof.infrastructure.db.models import Project, Target
from agentproof.infrastructure.idempotency import (
    IdempotencyConflictError,
    canonical_request_hash,
    find_stored_response,
)
from agentproof.security.ssrf import (
    HeaderValidationError,
    SSRFValidationError,
    TargetUrlPolicy,
    validate_request_headers,
    validate_target_url,
)


router = APIRouter(tags=["targets"])


def _raise_write_error(exc: Exception) -> None:
    if isinstance(exc, (IdempotencyConflictError, TargetWorkflowError, InvalidStateTransition)):
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    if isinstance(exc, (SSRFValidationError, HeaderValidationError)):
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail={"code": exc.code, "message": str(exc)},
        ) from exc
    if isinstance(exc, IntegrityError):
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="write conflicts with current data") from exc
    raise exc


@router.post(
    "/v1/projects/{project_id}/targets",
    response_model=TargetResponse,
    status_code=status.HTTP_201_CREATED,
)
def post_target(
    project_id: uuid.UUID,
    command: TargetCreate,
    response: Response,
    session: Session = Depends(get_db),
    idempotency_key: str = Header(min_length=1, max_length=200, alias="Idempotency-Key"),
    actor_id: str = Header(default="local-user", alias="X-Actor-Id"),
    request_id: str | None = Header(default=None, alias="X-Request-Id"),
) -> dict[str, Any]:
    try:
        with session.begin():
            result = create_target(
                session,
                project_id=project_id,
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


@router.post(
    "/v1/targets/{target_id}/versions",
    response_model=TargetVersionResponse,
    status_code=status.HTTP_201_CREATED,
)
async def post_target_version(
    target_id: uuid.UUID,
    command: TargetVersionCreate,
    response: Response,
    session: Session = Depends(get_db),
    idempotency_key: str = Header(min_length=1, max_length=200, alias="Idempotency-Key"),
    actor_id: str = Header(default="local-user", alias="X-Actor-Id"),
    request_id: str | None = Header(default=None, alias="X-Request-Id"),
) -> dict[str, Any]:
    validated_http: dict[str, Any] | None = None
    try:
        # Idempotent replay must not depend on current DNS. Resolve only when
        # no response was already committed for this request.
        with session.begin():
            target = session.get(Target, target_id)
            project = session.get(Project, target.project_id) if target else None
            if target is None or project is None:
                raise TargetWorkflowError("target not found")
            if command.config.adapter_type != target.adapter_type:
                raise TargetWorkflowError(
                    "version config adapter_type does not match target"
                )
            stored = find_stored_response(
                session,
                workspace_id=project.workspace_id,
                route_key=f"POST /v1/targets/{target.id}/versions",
                idempotency_key=idempotency_key,
                request_hash=canonical_request_hash(command.model_dump(mode="json")),
            )
            if stored is not None:
                response.headers["Idempotency-Replayed"] = "true"
                return stored.body

        if isinstance(command.config, GenericHTTPTargetConfig):
            validate_request_headers(command.config.headers)
            settings = get_settings()
            policy = TargetUrlPolicy(
                allowed_hosts=settings.allowed_target_host_set,
                allowed_ports=settings.allowed_target_port_set,
                allow_http=settings.allow_http_targets,
                allowed_http_hosts=settings.allowed_http_target_host_set,
                allowed_private_hosts=settings.allowed_private_target_host_set,
            )
            checked = await validate_target_url(command.config.url, policy)
            validated_http = {
                "normalized_url": checked.normalized_url,
                "host": checked.host,
                "port": checked.port,
                "resolved_addresses": list(checked.resolved_addresses),
            }

        with session.begin():
            result = create_target_version(
                session,
                target_id=target_id,
                command=command,
                artifact_store=LocalArtifactStore(get_settings().artifact_root),
                validated_http=validated_http,
                idempotency_key=idempotency_key,
                actor_id=actor_id,
                request_id=request_id,
            )
    except Exception as exc:
        _raise_write_error(exc)
    if result.replayed:
        response.headers["Idempotency-Replayed"] = "true"
    return result.response


@router.get(
    "/v1/target-versions/{target_version_id}",
    response_model=TargetVersionResponse,
)
def get_target_version(
    target_version_id: uuid.UUID,
    session: Session = Depends(get_db),
) -> dict[str, Any]:
    try:
        return load_target_version(session, target_version_id)
    except TargetWorkflowError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc


@router.post(
    "/v1/target-versions/{target_version_id}/validate",
    response_model=TargetValidationAccepted,
    status_code=status.HTTP_202_ACCEPTED,
)
def post_target_validation(
    target_version_id: uuid.UUID,
    command: DryRunRequest,
    response: Response,
    session: Session = Depends(get_db),
    idempotency_key: str = Header(min_length=1, max_length=200, alias="Idempotency-Key"),
    actor_id: str = Header(default="local-user", alias="X-Actor-Id"),
    request_id: str | None = Header(default=None, alias="X-Request-Id"),
) -> dict[str, Any]:
    try:
        with session.begin():
            result = enqueue_target_validation(
                session,
                target_version_id=target_version_id,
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


@router.get(
    "/v1/target-versions/{target_version_id}/capabilities",
    response_model=TargetCapabilitiesResponse,
)
def get_target_capabilities(
    target_version_id: uuid.UUID,
    session: Session = Depends(get_db),
) -> dict[str, Any]:
    try:
        return load_target_capabilities(session, target_version_id)
    except TargetWorkflowError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
