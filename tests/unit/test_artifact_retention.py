from __future__ import annotations

from datetime import datetime
from unittest.mock import Mock

import pytest

from agentproof.application.artifact_retention import (
    ArtifactRetentionError,
    purge_expired_artifacts,
)
from agentproof.application.artifact_locks import artifact_content_lock_key
from agentproof.infrastructure.artifacts import LocalArtifactStore


def test_artifact_advisory_lock_key_is_global_for_physical_content_path() -> None:
    first = artifact_content_lock_key(
        kind="report-json",
        sha256="a" * 64,
    )

    assert first == artifact_content_lock_key(
        kind="report-json",
        sha256="a" * 64,
    )
    assert -(2**63) <= first < 2**63
    assert first != artifact_content_lock_key(
        kind="report-html",
        sha256="a" * 64,
    )
    assert first != artifact_content_lock_key(
        kind="report-json",
        sha256="b" * 64,
    )


def test_retention_rejects_sensitive_maintenance_actor_before_database_access(
    tmp_path,
) -> None:
    session = Mock()

    with pytest.raises(ArtifactRetentionError, match="maintenance actor ID"):
        purge_expired_artifacts(
            session,
            artifact_store=LocalArtifactStore(tmp_path),
            actor_id="scheduler.owner@example.test",
        )

    session.scalars.assert_not_called()


@pytest.mark.parametrize("limit", [0, 1_001])
def test_retention_rejects_unbounded_batch_limit(tmp_path, limit: int) -> None:
    session = Mock()

    with pytest.raises(ArtifactRetentionError, match="limit"):
        purge_expired_artifacts(
            session,
            artifact_store=LocalArtifactStore(tmp_path),
            actor_id="scheduler-retention-unit",
            limit=limit,
        )

    session.scalars.assert_not_called()


def test_retention_rejects_naive_clock_value(tmp_path) -> None:
    session = Mock()

    with pytest.raises(ArtifactRetentionError, match="timezone-aware"):
        purge_expired_artifacts(
            session,
            artifact_store=LocalArtifactStore(tmp_path),
            actor_id="scheduler-retention-unit",
            now=datetime(2026, 8, 5, 12, 0, 0),
        )

    session.scalars.assert_not_called()
