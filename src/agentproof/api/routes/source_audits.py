"""Local, explicitly consented raw ZIP ingestion (no multipart disk spool)."""
from __future__ import annotations

import asyncio
import uuid
from urllib.parse import urlsplit

from fastapi import APIRouter, Depends, Header, HTTPException, Request
from fastapi.responses import JSONResponse
from sqlalchemy.orm import Session

from agentproof.api.dependencies import get_db
from agentproof.api.security import SECURE_ERROR_HEADERS
from agentproof.application.artifact_access import ArtifactContentUnavailableError
from agentproof.application.source_audits import (
    SourceAuditError, cancel_source_audit, create_source_audit, get_source_audit,
    read_source_document, source_progress,
)
from agentproof.config import get_settings
from agentproof.infrastructure.artifacts.local import ArtifactIntegrityError
from agentproof.infrastructure.idempotency import IdempotencyConflictError
from agentproof.security.identifiers import OpaqueIdentifierError, validate_opaque_identifier
from agentproof.security.source_archive import MAX_ARCHIVE_BYTES
from agentproof.infrastructure.audit import append_audit
from agentproof.application.workspaces import ensure_default_workspace


router = APIRouter(prefix="/v1/source-audits", tags=["source-audits"])
MAX_ZIP_BYTES = MAX_ARCHIVE_BYTES
_LOCAL_ORIGIN_HOSTS = frozenset({"localhost", "127.0.0.1", "::1"})


def _enabled() -> None:
    settings = get_settings()
    if not settings.source_audit_enabled or settings.app_env != "development":
        raise HTTPException(404, detail="SOURCE_AUDIT_DISABLED", headers=SECURE_ERROR_HEADERS)


def _origin_parts(value: str, *, configuration: bool = False) -> tuple[str, str, int]:
    # urlsplit strips certain leading/control characters; reject them first.
    # Browser Origin contains only scheme/authority, never credentials or a path.
    if not value or any(ord(char) <= 32 or ord(char) >= 127 for char in value):
        raise ValueError("invalid origin")
    if any(char in value for char in ("\\", "?", "#", "%")):
        raise ValueError("invalid origin")
    parsed = urlsplit(value)
    if (
        parsed.scheme not in {"http", "https"}
        or not parsed.hostname
        or parsed.username is not None
        or parsed.password is not None
        or parsed.path not in (("", "/") if configuration else ("",))
        or parsed.query
        or parsed.fragment
        or parsed.netloc.endswith(":")
    ):
        raise ValueError("invalid origin")
    port = parsed.port
    if port is None:
        port = 80 if parsed.scheme == "http" else 443
    if not 1 <= port <= 65535:
        raise ValueError("invalid origin")
    return parsed.scheme, parsed.hostname.lower(), port


def _check_write_origin(request: Request) -> None:
    # A CLI may omit Origin. An explicitly supplied malformed/empty Origin must
    # not bypass this check. Only the three fixed loopback aliases are equivalent;
    # this does not accept arbitrary names resolving to loopback or private IPs.
    origins = request.headers.getlist("origin")
    if not origins:
        return
    if len(origins) != 1:
        raise HTTPException(403, detail="SOURCE_ORIGIN_REJECTED", headers=SECURE_ERROR_HEADERS)
    origin = origins[0]
    try:
        allowed_scheme, allowed_host, allowed_port = _origin_parts(
            get_settings().public_base_url, configuration=True
        )
        scheme, host, port = _origin_parts(origin)
        same_host = host == allowed_host or (
            allowed_host in _LOCAL_ORIGIN_HOSTS and host in _LOCAL_ORIGIN_HOSTS
        )
        permitted = same_host and scheme == allowed_scheme and port == allowed_port
    except (TypeError, ValueError):
        permitted = False
    if not permitted:
        raise HTTPException(403, detail="SOURCE_ORIGIN_REJECTED", headers=SECURE_ERROR_HEADERS)


def _error(exc: Exception) -> HTTPException:
    if isinstance(exc, IdempotencyConflictError):
        return HTTPException(409, detail="SOURCE_IDEMPOTENCY_CONFLICT", headers=SECURE_ERROR_HEADERS)
    if isinstance(exc, OpaqueIdentifierError):
        return HTTPException(422, detail="SOURCE_IDENTIFIER_INVALID", headers=SECURE_ERROR_HEADERS)
    if isinstance(exc, SourceAuditError):
        code = 404 if exc.code == "SOURCE_AUDIT_NOT_FOUND" else 429 if exc.code == "SOURCE_AUDIT_BUSY" else 503 if exc.code == "SOURCE_REVIEW_CONFIGURATION" else 409
        return HTTPException(code, detail=exc.code, headers=SECURE_ERROR_HEADERS)
    return HTTPException(410, detail="SOURCE_CONTENT_UNAVAILABLE", headers=SECURE_ERROR_HEADERS)


@router.post("")
async def upload_source_audit(
    request: Request, session: Session = Depends(get_db),
    idempotency_key: str = Header(min_length=1, max_length=200, alias="Idempotency-Key"),
    consent: str | None = Header(default=None, alias="X-Source-Consent"),
    actor: str = Header(default="source-audit-ui", alias="X-Actor-Id"),
):
    _enabled()
    _check_write_origin(request)
    try:
        actor = validate_opaque_identifier(actor, label="source reviewer")
    except OpaqueIdentifierError as exc:
        raise _error(exc) from None
    def reject_upload(code: str, http_status: int):
        with session.begin():
            workspace = ensure_default_workspace(session)
            append_audit(session, workspace_id=workspace.id, actor_type="USER", actor_id=actor,
                         action="source_audit.upload_rejected", entity_type="source_upload",
                         entity_id=uuid.uuid4(), details={"reason": code})
        raise HTTPException(http_status, detail=code, headers=SECURE_ERROR_HEADERS)
    if request.headers.get("content-type", "").split(";", 1)[0].lower() != "application/zip":
        reject_upload("SOURCE_ZIP_REQUIRED", 415)
    declared_length = request.headers.get("content-length")
    if declared_length is not None:
        try:
            declared_bytes = int(declared_length)
        except ValueError:
            reject_upload("SOURCE_LENGTH_INVALID", 400)
        if declared_bytes < 0:
            reject_upload("SOURCE_LENGTH_INVALID", 400)
        if declared_bytes > MAX_ZIP_BYTES:
            reject_upload("SOURCE_ZIP_TOO_LARGE", 413)
    data = bytearray()
    async for chunk in request.stream():
        if len(data) + len(chunk) > MAX_ZIP_BYTES:
            reject_upload("SOURCE_ZIP_TOO_LARGE", 413)
        data.extend(chunk)

    def submit():
        with session.begin():
            return create_source_audit(session, data=bytes(data), consent=consent, idempotency_key=idempotency_key, actor=actor, settings=get_settings())
    try:
        result = await asyncio.to_thread(submit)
    except (SourceAuditError, IdempotencyConflictError, OpaqueIdentifierError) as exc:
        raise _error(exc) from None
    headers = dict(SECURE_ERROR_HEADERS)
    if result.replayed:
        headers["Idempotency-Replayed"] = "true"
    return JSONResponse(result.body, status_code=result.status_code, headers=headers)


@router.get("/{audit_id}")
def source_audit_progress(audit_id: uuid.UUID, session: Session = Depends(get_db)):
    _enabled()
    try:
        return JSONResponse(source_progress(get_source_audit(session, audit_id)), headers=SECURE_ERROR_HEADERS)
    except SourceAuditError as exc:
        raise _error(exc) from None


@router.get("/{audit_id}/report")
def source_audit_report(audit_id: uuid.UUID, session: Session = Depends(get_db)):
    _enabled()
    try:
        audit = get_source_audit(session, audit_id)
        if audit.report_artifact_id is None:
            raise SourceAuditError("SOURCE_REPORT_NOT_READY")
        document = read_source_document(session, audit.report_artifact_id, settings=get_settings(), kind="source_report", workspace_id=audit.workspace_id)
        if document.get("audit_id") != str(audit.id) or document.get("archive_sha256") != audit.archive_sha256:
            raise SourceAuditError("SOURCE_CONTENT_UNAVAILABLE")
        return JSONResponse(document, headers=SECURE_ERROR_HEADERS)
    except (SourceAuditError, ArtifactContentUnavailableError, ArtifactIntegrityError, FileNotFoundError, ValueError) as exc:
        raise _error(exc) from None


@router.post("/{audit_id}/cancel")
def source_audit_cancel(
    audit_id: uuid.UUID, request: Request, session: Session = Depends(get_db),
    idempotency_key: str = Header(min_length=1, max_length=200, alias="Idempotency-Key"),
    actor: str = Header(default="source-audit-ui", alias="X-Actor-Id"),
):
    _enabled()
    _check_write_origin(request)
    try:
        with session.begin():
            result = cancel_source_audit(session, audit_id=audit_id, idempotency_key=idempotency_key, settings=get_settings(), actor=actor)
        return JSONResponse(result.body, status_code=result.status_code, headers=SECURE_ERROR_HEADERS)
    except (SourceAuditError, IdempotencyConflictError, OpaqueIdentifierError, ArtifactContentUnavailableError) as exc:
        raise _error(exc) from None
