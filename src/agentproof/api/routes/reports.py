from __future__ import annotations

import uuid
from typing import Annotated

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Response, status
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from agentproof.api.dependencies import get_db
from agentproof.api.schemas.reports import (
    ComparisonEnsure,
    ComparisonOperationResponse,
    ComparisonResponse,
    ReportDownloadFormat,
    ReportResponse,
    ReportShareCreate,
    ReportShareCreateResponse,
    ReportShareRevoke,
    ReportShareRevokeResponse,
)
from agentproof.application.comparison_workflow import (
    ComparisonInputError,
    ComparisonNotFoundError,
    ComparisonWorkflowError,
    ensure_comparison_operation,
)
from agentproof.application.report_access import (
    ReportContractError,
    ReportInputError,
    ReportNotFoundError,
    create_report_share,
    load_comparison_payload,
    load_report_download,
    load_report_payload,
    load_shared_report_html,
    revoke_report_share,
)
from agentproof.config import get_settings
from agentproof.infrastructure.artifacts import LocalArtifactStore
from agentproof.infrastructure.idempotency import IdempotencyConflictError


router = APIRouter(tags=["reports"])

_NO_STORE_HEADERS = {
    "Cache-Control": "no-store",
    "Pragma": "no-cache",
    "Referrer-Policy": "no-referrer",
    "X-Content-Type-Options": "nosniff",
}
_HTML_SECURITY_HEADERS = {
    **_NO_STORE_HEADERS,
    "Content-Security-Policy": (
        "default-src 'none'; style-src 'unsafe-inline'; img-src data:; "
        "base-uri 'none'; form-action 'none'; frame-ancestors 'none'"
    ),
}

IdempotencyHeader = Annotated[str, Header(alias="Idempotency-Key")]
ActorHeader = Annotated[str, Header(alias="X-Actor-Id")]
RequestHeader = Annotated[str | None, Header(alias="X-Request-Id")]


def _set_no_store(response: Response) -> None:
    response.headers.update(_NO_STORE_HEADERS)


def _raise_read_error(exc: Exception) -> None:
    if isinstance(exc, ReportNotFoundError):
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=str(exc),
            headers=_NO_STORE_HEADERS,
        ) from exc
    if isinstance(exc, ReportContractError):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="stored report data failed contract validation",
            headers=_NO_STORE_HEADERS,
        ) from exc
    raise exc


def _raise_write_error(exc: Exception) -> None:
    if isinstance(exc, ComparisonNotFoundError):
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=str(exc),
            headers=_NO_STORE_HEADERS,
        ) from exc
    if isinstance(exc, ComparisonInputError):
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=str(exc),
            headers=_NO_STORE_HEADERS,
        ) from exc
    if isinstance(exc, ReportNotFoundError):
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=str(exc),
            headers=_NO_STORE_HEADERS,
        ) from exc
    if isinstance(exc, ReportInputError):
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=str(exc),
            headers=_NO_STORE_HEADERS,
        ) from exc
    if isinstance(exc, IdempotencyConflictError):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=str(exc),
            headers=_NO_STORE_HEADERS,
        ) from exc
    if isinstance(exc, ComparisonWorkflowError):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=str(exc),
            headers=_NO_STORE_HEADERS,
        ) from exc
    if isinstance(exc, (ReportContractError, IntegrityError)):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="report share write conflicts with current data",
            headers=_NO_STORE_HEADERS,
        ) from exc
    raise exc


def _raise_comparison_write_error(exc: Exception) -> None:
    if isinstance(exc, IntegrityError):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="comparison operation conflicts with current data",
            headers=_NO_STORE_HEADERS,
        ) from exc
    _raise_write_error(exc)


@router.post(
    "/v1/comparisons",
    response_model=ComparisonOperationResponse,
    status_code=status.HTTP_202_ACCEPTED,
)
def post_comparison(
    command: ComparisonEnsure,
    response: Response,
    idempotency_key: IdempotencyHeader,
    session: Session = Depends(get_db),
    actor_id: ActorHeader = "local-user",
    request_id: RequestHeader = None,
) -> dict[str, object]:
    _set_no_store(response)
    try:
        with session.begin():
            result = ensure_comparison_operation(
                session,
                command=command,
                idempotency_key=idempotency_key,
                actor_id=actor_id,
                request_id=request_id,
            )
    except Exception as exc:
        _raise_comparison_write_error(exc)
        raise AssertionError("unreachable")
    if result.replayed:
        response.headers["Idempotency-Replayed"] = "true"
    return result.response


@router.get(
    "/v1/comparisons/{comparison_id}",
    response_model=ComparisonResponse,
)
def get_comparison(
    comparison_id: uuid.UUID,
    response: Response,
    session: Session = Depends(get_db),
) -> dict[str, object]:
    _set_no_store(response)
    try:
        return load_comparison_payload(session, comparison_id)
    except Exception as exc:
        _raise_read_error(exc)
        raise AssertionError("unreachable")


@router.get("/v1/reports/{report_id}", response_model=ReportResponse)
def get_report(
    report_id: uuid.UUID,
    response: Response,
    session: Session = Depends(get_db),
) -> dict[str, object]:
    _set_no_store(response)
    try:
        return load_report_payload(session, report_id)
    except Exception as exc:
        _raise_read_error(exc)
        raise AssertionError("unreachable")


@router.get("/v1/reports/{report_id}/download")
def get_report_download(
    report_id: uuid.UUID,
    download_format: Annotated[ReportDownloadFormat, Query(alias="format")],
    session: Session = Depends(get_db),
) -> Response:
    settings = get_settings()
    try:
        download = load_report_download(
            session,
            report_id=report_id,
            download_format=download_format,
            artifact_store=LocalArtifactStore(settings.artifact_root),
        )
    except Exception as exc:
        _raise_read_error(exc)
        raise AssertionError("unreachable")
    headers = dict(_NO_STORE_HEADERS)
    headers["Content-Disposition"] = f'attachment; filename="{download.filename}"'
    if download_format == "html":
        headers.update(_HTML_SECURITY_HEADERS)
    return Response(
        content=download.content,
        media_type=download.media_type,
        headers=headers,
    )


@router.post(
    "/v1/reports/{report_id}/shares",
    response_model=ReportShareCreateResponse,
    status_code=status.HTTP_201_CREATED,
)
def post_report_share(
    report_id: uuid.UUID,
    command: ReportShareCreate,
    response: Response,
    idempotency_key: IdempotencyHeader,
    session: Session = Depends(get_db),
    actor_id: ActorHeader = "local-user",
    request_id: RequestHeader = None,
) -> dict[str, object]:
    _set_no_store(response)
    try:
        with session.begin():
            result = create_report_share(
                session,
                report_id=report_id,
                command=command,
                settings=get_settings(),
                idempotency_key=idempotency_key,
                actor_id=actor_id,
                request_id=request_id,
            )
    except Exception as exc:
        _raise_write_error(exc)
        raise AssertionError("unreachable")
    if result.replayed:
        response.headers["Idempotency-Replayed"] = "true"
    return result.response


@router.post(
    "/v1/report-shares/{report_share_id}/revoke",
    response_model=ReportShareRevokeResponse,
)
def post_report_share_revoke(
    report_share_id: uuid.UUID,
    command: ReportShareRevoke,
    response: Response,
    idempotency_key: IdempotencyHeader,
    session: Session = Depends(get_db),
    actor_id: ActorHeader = "local-user",
    request_id: RequestHeader = None,
) -> dict[str, object]:
    _set_no_store(response)
    try:
        with session.begin():
            result = revoke_report_share(
                session,
                report_share_id=report_share_id,
                command=command,
                idempotency_key=idempotency_key,
                actor_id=actor_id,
                request_id=request_id,
            )
    except Exception as exc:
        _raise_write_error(exc)
        raise AssertionError("unreachable")
    if result.replayed:
        response.headers["Idempotency-Replayed"] = "true"
    return result.response


@router.get("/share/reports/{share_token}", response_class=Response)
def get_shared_report(
    share_token: str,
    session: Session = Depends(get_db),
) -> Response:
    settings = get_settings()
    try:
        content, report_id = load_shared_report_html(
            session,
            share_token=share_token,
            artifact_store=LocalArtifactStore(settings.artifact_root),
            settings=settings,
        )
    except Exception as exc:
        # Public capability failures deliberately collapse to one response so
        # callers cannot distinguish unknown, expired, revoked, or corrupt data.
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="shared report unavailable",
            headers=_HTML_SECURITY_HEADERS,
        ) from exc
    headers = dict(_HTML_SECURITY_HEADERS)
    headers["Content-Disposition"] = (
        f'inline; filename="agentproof-report-{report_id}.html"'
    )
    return Response(content=content, media_type="text/html", headers=headers)


__all__ = ["router"]
