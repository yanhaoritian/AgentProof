import hashlib
import json
import uuid
from dataclasses import dataclass
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from agentproof.infrastructure.db.models import ApiIdempotencyKey
from agentproof.security.identifiers import (
    OpaqueIdentifierError,
    validate_opaque_identifier,
)


class IdempotencyConflictError(ValueError):
    """The same idempotency key was reused with a different request body."""


@dataclass(frozen=True)
class StoredResponse:
    status_code: int
    body: dict[str, Any]


def canonical_request_hash(payload: dict[str, Any]) -> str:
    encoded = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def _validated_idempotency_key(value: str) -> str:
    try:
        return validate_opaque_identifier(value, label="idempotency key")
    except OpaqueIdentifierError as exc:
        # All write routes already translate this public exception into a safe
        # conflict response.  Do not include the rejected header value.
        raise IdempotencyConflictError(str(exc)) from exc


def _advisory_lock_id(
    *,
    workspace_id: uuid.UUID,
    route_key: str,
    idempotency_key: str,
) -> int:
    """Map one API idempotency scope to PostgreSQL's signed bigint lock key."""

    material = f"{workspace_id}\x1f{route_key}\x1f{idempotency_key}".encode("utf-8")
    digest = hashlib.sha256(material).digest()
    return int.from_bytes(digest[:8], byteorder="big", signed=True)


def _acquire_first_writer_lock(
    session: Session,
    *,
    workspace_id: uuid.UUID,
    route_key: str,
    idempotency_key: str,
) -> None:
    """Serialize the absent-row race until the first response is committed.

    Row locks cannot protect an idempotency record that does not exist yet.
    A transaction-scoped advisory lock makes the initial lookup and later
    ``save_response`` one serial critical section. Non-PostgreSQL unit-test
    sessions retain the unique-constraint fallback without dialect-specific SQL.
    """

    bind = session.get_bind()
    if bind.dialect.name != "postgresql":
        return
    lock_id = _advisory_lock_id(
        workspace_id=workspace_id,
        route_key=route_key,
        idempotency_key=idempotency_key,
    )
    session.execute(select(func.pg_advisory_xact_lock(lock_id)))


def find_stored_response(
    session: Session,
    *,
    workspace_id: uuid.UUID,
    route_key: str,
    idempotency_key: str,
    request_hash: str,
) -> StoredResponse | None:
    idempotency_key = _validated_idempotency_key(idempotency_key)
    _acquire_first_writer_lock(
        session,
        workspace_id=workspace_id,
        route_key=route_key,
        idempotency_key=idempotency_key,
    )
    record = session.scalar(
        select(ApiIdempotencyKey).where(
            ApiIdempotencyKey.workspace_id == workspace_id,
            ApiIdempotencyKey.route_key == route_key,
            ApiIdempotencyKey.idempotency_key == idempotency_key,
        )
    )
    if record is None:
        return None
    if record.request_hash != request_hash:
        raise IdempotencyConflictError("idempotency key already used with a different body")
    return StoredResponse(status_code=record.response_status, body=record.response_json)


def save_response(
    session: Session,
    *,
    workspace_id: uuid.UUID,
    route_key: str,
    idempotency_key: str,
    request_hash: str,
    status_code: int,
    body: dict[str, Any],
) -> ApiIdempotencyKey:
    idempotency_key = _validated_idempotency_key(idempotency_key)
    record = ApiIdempotencyKey(
        workspace_id=workspace_id,
        route_key=route_key,
        idempotency_key=idempotency_key,
        request_hash=request_hash,
        response_status=status_code,
        response_json=body,
    )
    session.add(record)
    return record
