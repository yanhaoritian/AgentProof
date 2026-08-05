"""Deterministic retention maintenance for immutable Artifact content."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime

from sqlalchemy import select
from sqlalchemy.orm import Session

from agentproof.application.artifact_locks import acquire_artifact_content_lock
from agentproof.domain.enums import ArtifactContentState
from agentproof.domain.state_machines import transition_artifact_content
from agentproof.infrastructure.artifacts import ArtifactIntegrityError, LocalArtifactStore
from agentproof.infrastructure.audit import append_audit
from agentproof.infrastructure.db.models import Artifact
from agentproof.security.identifiers import (
    OpaqueIdentifierError,
    validate_opaque_identifier,
)


RETENTION_DELETION_REASON = "RETENTION_EXPIRED"


class ArtifactRetentionError(ValueError):
    """The maintenance command itself violates the retention contract."""


@dataclass(frozen=True, slots=True)
class ArtifactRetentionResult:
    eligible_count: int
    tombstoned_count: int
    physical_deleted_count: int
    already_missing_count: int
    failed_count: int


def purge_expired_artifacts(
    session: Session,
    *,
    artifact_store: LocalArtifactStore,
    actor_id: str,
    now: datetime | None = None,
    limit: int = 100,
) -> ArtifactRetentionResult:
    """Delete due Artifact bytes and retain one audited database tombstone.

    A digest-scoped PostgreSQL advisory transaction lock serializes retention
    with registration and materialization.  Each candidate is then re-read
    under a row lock and its due state is checked again. Missing bytes are
    treated as a recoverable prior delete, making a crash between unlink and
    commit idempotent.
    """

    try:
        actor = validate_opaque_identifier(actor_id, label="maintenance actor ID")
    except OpaqueIdentifierError as exc:
        raise ArtifactRetentionError(str(exc)) from exc
    if not 1 <= limit <= 1_000:
        raise ArtifactRetentionError("limit must be between 1 and 1000")
    timestamp = now or datetime.now(UTC)
    if timestamp.tzinfo is None or timestamp.utcoffset() is None:
        raise ArtifactRetentionError("now must be timezone-aware")

    candidate_rows = list(
        session.execute(
            select(
                Artifact.kind,
                Artifact.sha256,
            )
            .where(
                Artifact.content_deleted_at.is_(None),
                Artifact.content_expires_at <= timestamp,
            )
            .order_by(Artifact.content_expires_at, Artifact.created_at, Artifact.id)
            .limit(limit)
        )
    )
    candidates = list(
        dict.fromkeys((row.kind, row.sha256) for row in candidate_rows)
    )
    eligible = 0
    tombstoned = 0
    physical_deleted = 0
    already_missing = 0
    failed = 0
    for kind, sha256 in candidates:
        acquire_artifact_content_lock(
            session,
            kind=kind,
            sha256=sha256,
        )
        live_artifacts = list(
            session.scalars(
                select(Artifact)
                .where(
                    Artifact.kind == kind,
                    Artifact.sha256 == sha256,
                    Artifact.content_deleted_at.is_(None),
                )
                .order_by(Artifact.id)
                .with_for_update()
                .execution_options(populate_existing=True)
            )
        )
        due_artifacts = [
            artifact
            for artifact in live_artifacts
            if artifact.content_expires_at <= timestamp
        ]
        retained_artifacts = [
            artifact
            for artifact in live_artifacts
            if artifact.content_expires_at > timestamp
        ]
        if not due_artifacts:
            continue
        eligible += len(due_artifacts)

        canonical = live_artifacts[0]
        if any(
            artifact.storage_uri != canonical.storage_uri
            or artifact.size_bytes != canonical.size_bytes
            for artifact in live_artifacts[1:]
        ):
            failed += len(due_artifacts)
            continue

        removed = False
        missing = False
        if not retained_artifacts:
            try:
                removed = artifact_store.delete_content(
                    canonical.storage_uri,
                    expected_sha256=canonical.sha256,
                )
                missing = not removed
            except (ArtifactIntegrityError, OSError):
                # Keep the complete content group live if its shared physical
                # bytes fail validation; a later tick can retry atomically.
                failed += len(due_artifacts)
                continue

        physical_delete_audit_id = (
            due_artifacts[0].id if removed or missing else None
        )
        for artifact in due_artifacts:
            current_content_state = (
                ArtifactContentState.DELETED
                if artifact.content_deleted_at is not None
                else ArtifactContentState.LIVE
            )
            transition_artifact_content(
                current_content_state,
                ArtifactContentState.DELETED,
            )
            artifact.content_deleted_at = timestamp
            artifact.content_deleted_by = actor
            artifact.content_deletion_reason = RETENTION_DELETION_REASON
            append_audit(
                session,
                workspace_id=artifact.workspace_id,
                actor_type="SCHEDULER",
                actor_id=actor,
                action="artifact.content_deleted",
                entity_type="artifact",
                entity_id=artifact.id,
                details={
                    "kind": artifact.kind,
                    "sha256": artifact.sha256,
                    "size_bytes": artifact.size_bytes,
                    "content_expires_at": artifact.content_expires_at.isoformat(),
                    "content_deleted_at": timestamp.isoformat(),
                    "physical_deleted": (
                        removed and artifact.id == physical_delete_audit_id
                    ),
                    "physical_already_missing": (
                        missing and artifact.id == physical_delete_audit_id
                    ),
                    "shared_content_retained": bool(retained_artifacts),
                    "live_reference_count_after": len(retained_artifacts),
                    "tombstoned_content_group_size": len(due_artifacts),
                    "reason": RETENTION_DELETION_REASON,
                },
            )
        tombstoned += len(due_artifacts)
        physical_deleted += int(removed)
        already_missing += int(missing)

    session.flush()
    return ArtifactRetentionResult(
        eligible_count=eligible,
        tombstoned_count=tombstoned,
        physical_deleted_count=physical_deleted,
        already_missing_count=already_missing,
        failed_count=failed,
    )


__all__ = [
    "ArtifactRetentionError",
    "ArtifactRetentionResult",
    "RETENTION_DELETION_REASON",
    "purge_expired_artifacts",
]
