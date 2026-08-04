import uuid

from sqlalchemy import select
from sqlalchemy.orm import Session

from agentproof.infrastructure.artifacts import StoredArtifact
from agentproof.infrastructure.audit import append_audit
from agentproof.infrastructure.db.models import Artifact


def register_artifact(
    session: Session,
    *,
    workspace_id: uuid.UUID,
    stored: StoredArtifact,
    actor_id: str,
    request_id: str | None,
    actor_type: str = "USER",
) -> Artifact:
    existing = session.scalar(
        select(Artifact).where(
            Artifact.workspace_id == workspace_id,
            Artifact.kind == stored.kind,
            Artifact.sha256 == stored.sha256,
        )
    )
    if existing is not None:
        return existing
    artifact = Artifact(
        workspace_id=workspace_id,
        kind=stored.kind,
        storage_uri=stored.storage_uri,
        sha256=stored.sha256,
        size_bytes=stored.size_bytes,
        mime_type=stored.mime_type,
    )
    session.add(artifact)
    session.flush()
    append_audit(
        session,
        workspace_id=workspace_id,
        actor_type=actor_type,
        actor_id=actor_id,
        action="artifact.created",
        entity_type="artifact",
        entity_id=artifact.id,
        request_id=request_id,
        details={"kind": artifact.kind, "sha256": artifact.sha256, "size_bytes": artifact.size_bytes},
    )
    return artifact
