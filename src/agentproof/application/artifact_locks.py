"""PostgreSQL transaction locks for content-addressed Artifact operations."""

from __future__ import annotations

import hashlib

from sqlalchemy import func, select
from sqlalchemy.orm import Session


def artifact_content_lock_key(
    *,
    kind: str,
    sha256: str,
) -> int:
    """Return a stable signed bigint key for one physical content path.

    ``LocalArtifactStore`` paths are ``kind/sha256`` and are shared by all
    workspaces, so the lock must intentionally omit ``workspace_id``. Advisory
    hash collisions only serialize unrelated content; they cannot bypass the
    database uniqueness or integrity checks.
    """

    identity = f"agentproof:artifact-content:v1:{kind}:{sha256}"
    digest = hashlib.sha256(identity.encode("utf-8")).digest()
    return int.from_bytes(digest[:8], byteorder="big", signed=True)


def acquire_artifact_content_lock(
    session: Session,
    *,
    kind: str,
    sha256: str,
) -> None:
    """Serialize register/materialize/delete until the transaction ends."""

    key = artifact_content_lock_key(
        kind=kind,
        sha256=sha256,
    )
    session.execute(select(func.pg_advisory_xact_lock(key)))


__all__ = ["acquire_artifact_content_lock", "artifact_content_lock_key"]
