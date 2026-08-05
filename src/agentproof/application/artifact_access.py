"""Fail-closed access checks for immutable Artifact content."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime

from sqlalchemy import select
from sqlalchemy.orm import Session

from agentproof.infrastructure.db.models import Artifact


class ArtifactContentUnavailableError(RuntimeError):
    """The requested Artifact row cannot authorize a content read."""


def require_live_artifact(
    artifact: Artifact | None,
    *,
    now: datetime | None = None,
) -> Artifact:
    """Return an Artifact only while its own row is live and unexpired.

    Content-addressed bytes can be shared by more than one Artifact row.  A
    different live row for the same digest therefore must never revive access
    through a tombstoned or expired reference.
    """

    timestamp = now or datetime.now(UTC)
    if timestamp.tzinfo is None or timestamp.utcoffset() is None:
        raise ValueError("now must be timezone-aware")
    if artifact is None:
        raise ArtifactContentUnavailableError("artifact content is unavailable")
    expires_at = artifact.content_expires_at
    if (
        not isinstance(expires_at, datetime)
        or expires_at.tzinfo is None
        or expires_at.utcoffset() is None
    ):
        raise ArtifactContentUnavailableError("artifact content is unavailable")
    if artifact.content_deleted_at is not None or expires_at <= timestamp:
        raise ArtifactContentUnavailableError("artifact content is unavailable")
    return artifact


def load_live_artifact(
    session: Session,
    artifact_id: uuid.UUID,
    *,
    now: datetime | None = None,
) -> Artifact:
    """Load an Artifact row and apply the common content-read gate."""

    artifact = session.scalar(
        select(Artifact)
        .where(Artifact.id == artifact_id)
        .with_for_update(read=True)
        .execution_options(populate_existing=True)
    )
    return require_live_artifact(artifact, now=now)


__all__ = [
    "ArtifactContentUnavailableError",
    "load_live_artifact",
    "require_live_artifact",
]
