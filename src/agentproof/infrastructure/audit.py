import uuid
from typing import Any

from sqlalchemy.orm import Session

from agentproof.infrastructure.db.models import AuditLog
from agentproof.security.redaction import redact_text, redact_value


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
    safe_details = redact_value(details or {})
    assert isinstance(safe_details, dict)
    safe_actor_id = redact_text(str(actor_id))[:200]
    safe_request_id = redact_text(str(request_id))[:200] if request_id is not None else None
    event = AuditLog(
        workspace_id=workspace_id,
        actor_type=actor_type,
        actor_id=safe_actor_id,
        action=action,
        entity_type=entity_type,
        entity_id=entity_id,
        before_state=before_state,
        after_state=after_state,
        request_id=safe_request_id,
        details=safe_details,
    )
    session.add(event)
    return event
