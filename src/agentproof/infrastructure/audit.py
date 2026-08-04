import uuid
from typing import Any

from sqlalchemy.orm import Session

from agentproof.infrastructure.db.models import AuditLog


def append_audit(
    session: Session,
    *,
    workspace_id: uuid.UUID,
    actor_type: str,
    actor_id: str,
    action: str,
    entity_type: str,
    entity_id: uuid.UUID,
    before_state: str | None = None,
    after_state: str | None = None,
    request_id: str | None = None,
    details: dict[str, Any] | None = None,
) -> AuditLog:
    event = AuditLog(
        workspace_id=workspace_id,
        actor_type=actor_type,
        actor_id=actor_id,
        action=action,
        entity_type=entity_type,
        entity_id=entity_id,
        before_state=before_state,
        after_state=after_state,
        request_id=request_id,
        details=details or {},
    )
    session.add(event)
    return event

