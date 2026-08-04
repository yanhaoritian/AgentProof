import hashlib
import json
import uuid
from dataclasses import dataclass
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from agentproof.infrastructure.db.models import ApiIdempotencyKey


class IdempotencyConflictError(ValueError):
    """The same idempotency key was reused with a different request body."""


@dataclass(frozen=True)
class StoredResponse:
    status_code: int
    body: dict[str, Any]


def canonical_request_hash(payload: dict[str, Any]) -> str:
    encoded = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def find_stored_response(
    session: Session,
    *,
    workspace_id: uuid.UUID,
    route_key: str,
    idempotency_key: str,
    request_hash: str,
) -> StoredResponse | None:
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

