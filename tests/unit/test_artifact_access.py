from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta

import pytest

from agentproof.application.artifact_access import (
    ArtifactContentUnavailableError,
    require_live_artifact,
)
from agentproof.infrastructure.db.models import Artifact


NOW = datetime(2026, 8, 5, 12, 0, tzinfo=UTC)


def _artifact(
    *,
    expires_at: datetime,
    deleted_at: datetime | None = None,
) -> Artifact:
    return Artifact(
        workspace_id=uuid.uuid4(),
        kind="report-html",
        storage_uri="artifact://report-html/" + "a" * 64,
        sha256="a" * 64,
        size_bytes=7,
        mime_type="text/html",
        content_expires_at=expires_at,
        content_deleted_at=deleted_at,
        content_deleted_by="retention-worker" if deleted_at else None,
        content_deletion_reason="RETENTION_EXPIRED" if deleted_at else None,
    )


def test_require_live_artifact_accepts_only_a_future_live_row() -> None:
    artifact = _artifact(expires_at=NOW + timedelta(seconds=1))

    assert require_live_artifact(artifact, now=NOW) is artifact


@pytest.mark.parametrize(
    "artifact",
    [
        None,
        _artifact(expires_at=NOW),
        _artifact(expires_at=NOW - timedelta(microseconds=1)),
        _artifact(
            expires_at=NOW + timedelta(days=1),
            deleted_at=NOW - timedelta(days=1),
        ),
        _artifact(expires_at=datetime(2026, 8, 6, 12, 0)),
    ],
    ids=("missing", "expiry-boundary", "expired", "tombstoned", "naive-expiry"),
)
def test_require_live_artifact_rejects_unavailable_rows(
    artifact: Artifact | None,
) -> None:
    with pytest.raises(
        ArtifactContentUnavailableError,
        match="artifact content is unavailable",
    ):
        require_live_artifact(artifact, now=NOW)


def test_require_live_artifact_rejects_a_naive_access_time() -> None:
    artifact = _artifact(expires_at=NOW + timedelta(days=1))

    with pytest.raises(ValueError, match="now must be timezone-aware"):
        require_live_artifact(artifact, now=datetime(2026, 8, 5, 12, 0))
