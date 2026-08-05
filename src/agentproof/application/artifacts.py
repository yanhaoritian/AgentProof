import uuid
from datetime import UTC, datetime, timedelta

from sqlalchemy import select
from sqlalchemy.orm import Session

from agentproof.application.artifact_locks import acquire_artifact_content_lock
from agentproof.config import get_settings
from agentproof.infrastructure.artifacts import LocalArtifactStore, StoredArtifact
from agentproof.infrastructure.audit import append_audit
from agentproof.infrastructure.db.models import Artifact


def register_artifact(
    session: Session,
    *,
    workspace_id: uuid.UUID,
    stored: StoredArtifact,
    artifact_store: LocalArtifactStore,
    actor_id: str,
    request_id: str | None,
    actor_type: str = "USER",
    retention_days: int | None = None,
    now: datetime | None = None,
) -> Artifact:
    effective_retention_days = (
        get_settings().content_retention_days
        if retention_days is None
        else retention_days
    )
    if effective_retention_days < 1:
        raise ValueError("retention_days must be positive")
    timestamp = now or datetime.now(UTC)
    if timestamp.tzinfo is None or timestamp.utcoffset() is None:
        raise ValueError("now must be timezone-aware")
    requested_expiration = timestamp + timedelta(days=effective_retention_days)
    acquire_artifact_content_lock(
        session,
        kind=stored.kind,
        sha256=stored.sha256,
    )
    rematerialized = artifact_store.ensure_present(stored)
    existing = session.scalar(
        select(Artifact).where(
            Artifact.workspace_id == workspace_id,
            Artifact.kind == stored.kind,
            Artifact.sha256 == stored.sha256,
            Artifact.content_deleted_at.is_(None),
        ).with_for_update()
    )
    if existing is not None:
        previous_expiration = existing.content_expires_at
        if previous_expiration < requested_expiration:
            existing.content_expires_at = requested_expiration
            session.flush()
            append_audit(
                session,
                workspace_id=workspace_id,
                actor_type=actor_type,
                actor_id=actor_id,
                action="artifact.retention_extended",
                entity_type="artifact",
                entity_id=existing.id,
                request_id=request_id,
                details={
                    "kind": existing.kind,
                    "sha256": existing.sha256,
                    "previous_content_expires_at": previous_expiration.isoformat(),
                    "content_expires_at": requested_expiration.isoformat(),
                    "content_rematerialized": bool(
                        stored.materialized or rematerialized
                    ),
                },
            )
        elif stored.materialized or rematerialized:
            append_audit(
                session,
                workspace_id=workspace_id,
                actor_type=actor_type,
                actor_id=actor_id,
                action="artifact.content_materialized",
                entity_type="artifact",
                entity_id=existing.id,
                request_id=request_id,
                details={
                    "kind": existing.kind,
                    "sha256": existing.sha256,
                    "size_bytes": existing.size_bytes,
                    "content_expires_at": existing.content_expires_at.isoformat(),
                },
            )
        return existing
    artifact = Artifact(
        workspace_id=workspace_id,
        kind=stored.kind,
        storage_uri=stored.storage_uri,
        sha256=stored.sha256,
        size_bytes=stored.size_bytes,
        mime_type=stored.mime_type,
        content_expires_at=requested_expiration,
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
        details={
            "kind": artifact.kind,
            "sha256": artifact.sha256,
            "size_bytes": artifact.size_bytes,
            "content_expires_at": artifact.content_expires_at.isoformat(),
            "content_materialized": bool(stored.materialized or rematerialized),
        },
    )
    return artifact
