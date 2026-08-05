from __future__ import annotations

import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from pathlib import Path
from threading import Barrier, Event

import pytest
from sqlalchemy import func, select

from agentproof.application.artifact_retention import (
    RETENTION_DELETION_REASON,
    purge_expired_artifacts,
)
from agentproof.application.artifact_locks import acquire_artifact_content_lock
from agentproof.application.artifacts import register_artifact
from agentproof.application.workspaces import ensure_default_workspace
from agentproof.infrastructure.artifacts import LocalArtifactStore
from agentproof.infrastructure.db.models import Artifact, AuditLog, Workspace
from agentproof.infrastructure.db.session import SessionLocal


pytestmark = pytest.mark.integration


def _register(
    root: Path,
    *,
    content: bytes,
    expires_relative_to: datetime,
) -> tuple[uuid.UUID, str, str]:
    store = LocalArtifactStore(root)
    stored = store.put_bytes(
        kind="retention-test",
        content=content,
        mime_type="application/octet-stream",
    )
    with SessionLocal.begin() as session:
        workspace = ensure_default_workspace(session)
        artifact = register_artifact(
            session,
            workspace_id=workspace.id,
            stored=stored,
            artifact_store=store,
            actor_id="retention-test-fixture",
            request_id=None,
            retention_days=1,
            now=expires_relative_to - timedelta(days=1),
        )
        return artifact.id, stored.storage_uri, stored.sha256


def test_expired_artifact_content_is_deleted_once_with_audited_tombstone(
    tmp_path: Path,
) -> None:
    now = datetime.now(UTC)
    artifact_id, storage_uri, sha256 = _register(
        tmp_path,
        content=b"expired synthetic content",
        expires_relative_to=now - timedelta(seconds=1),
    )
    future_id, future_uri, future_sha256 = _register(
        tmp_path,
        content=b"future synthetic content",
        expires_relative_to=now + timedelta(days=1),
    )
    store = LocalArtifactStore(tmp_path)

    with SessionLocal.begin() as session:
        first = purge_expired_artifacts(
            session,
            artifact_store=store,
            actor_id="scheduler-retention-test",
            now=now,
        )
    with SessionLocal.begin() as session:
        replay = purge_expired_artifacts(
            session,
            artifact_store=store,
            actor_id="scheduler-retention-test",
            now=now,
        )

    assert first.eligible_count == 1
    assert first.tombstoned_count == 1
    assert first.physical_deleted_count == 1
    assert first.already_missing_count == 0
    assert first.failed_count == 0
    assert replay.eligible_count == 0
    assert replay.tombstoned_count == 0
    assert store.delete_content(storage_uri, expected_sha256=sha256) is False
    assert store.read_bytes(
        future_uri,
        expected_sha256=future_sha256,
    ) == b"future synthetic content"

    with SessionLocal() as session:
        artifact = session.get(Artifact, artifact_id)
        assert artifact is not None
        assert artifact.storage_uri == storage_uri
        assert artifact.sha256 == sha256
        assert artifact.size_bytes == len(b"expired synthetic content")
        assert artifact.content_deleted_at == now
        assert artifact.content_deleted_by == "scheduler-retention-test"
        assert artifact.content_deletion_reason == RETENTION_DELETION_REASON
        future = session.get(Artifact, future_id)
        assert future is not None and future.content_deleted_at is None
        audits = list(
            session.scalars(
                select(AuditLog).where(
                    AuditLog.entity_id == artifact_id,
                    AuditLog.action == "artifact.content_deleted",
                )
            )
        )
        assert len(audits) == 1
        assert audits[0].details["physical_deleted"] is True
        assert audits[0].details["reason"] == RETENTION_DELETION_REASON


def test_missing_expired_content_completes_tombstone_after_interrupted_delete(
    tmp_path: Path,
) -> None:
    now = datetime.now(UTC)
    artifact_id, storage_uri, sha256 = _register(
        tmp_path,
        content=b"interrupted retention content",
        expires_relative_to=now - timedelta(seconds=1),
    )
    store = LocalArtifactStore(tmp_path)
    assert store.delete_content(storage_uri, expected_sha256=sha256) is True

    with SessionLocal.begin() as session:
        result = purge_expired_artifacts(
            session,
            artifact_store=store,
            actor_id="scheduler-retention-recovery",
            now=now,
        )

    assert result.tombstoned_count == 1
    assert result.physical_deleted_count == 0
    assert result.already_missing_count == 1
    with SessionLocal() as session:
        artifact = session.get(Artifact, artifact_id)
        audit_count = session.scalar(
            select(func.count(AuditLog.id)).where(
                AuditLog.entity_id == artifact_id,
                AuditLog.action == "artifact.content_deleted",
            )
        )
        assert artifact is not None and artifact.content_deleted_at == now
        assert audit_count == 1


def test_tampered_expired_content_is_not_tombstoned_or_deleted(tmp_path: Path) -> None:
    now = datetime.now(UTC)
    artifact_id, storage_uri, _sha256 = _register(
        tmp_path,
        content=b"original retention bytes",
        expires_relative_to=now - timedelta(seconds=1),
    )
    relative = storage_uri.removeprefix("artifact://")
    content_path = tmp_path / relative
    content_path.write_bytes(b"tampered retention bytes")

    with SessionLocal.begin() as session:
        result = purge_expired_artifacts(
            session,
            artifact_store=LocalArtifactStore(tmp_path),
            actor_id="scheduler-retention-integrity",
            now=now,
        )

    assert result.eligible_count == 1
    assert result.tombstoned_count == 0
    assert result.failed_count == 1
    assert content_path.read_bytes() == b"tampered retention bytes"
    with SessionLocal() as session:
        artifact = session.get(Artifact, artifact_id)
        audit_count = session.scalar(
            select(func.count(AuditLog.id)).where(
                AuditLog.entity_id == artifact_id,
                AuditLog.action == "artifact.content_deleted",
            )
        )
        assert artifact is not None and artifact.content_deleted_at is None
        assert audit_count == 0


def test_concurrent_retention_workers_create_one_tombstone_and_one_audit(
    tmp_path: Path,
) -> None:
    now = datetime.now(UTC)
    artifact_id, _storage_uri, _sha256 = _register(
        tmp_path,
        content=b"concurrent retention bytes",
        expires_relative_to=now - timedelta(seconds=1),
    )
    barrier = Barrier(2)

    def run(worker_no: int):
        barrier.wait(timeout=5)
        with SessionLocal.begin() as session:
            return purge_expired_artifacts(
                session,
                artifact_store=LocalArtifactStore(tmp_path),
                actor_id=f"scheduler-retention-{worker_no}",
                now=now,
            )

    with ThreadPoolExecutor(max_workers=2) as executor:
        results = list(executor.map(run, range(2)))

    assert sum(result.tombstoned_count for result in results) == 1
    assert sum(result.physical_deleted_count for result in results) == 1
    assert sum(result.failed_count for result in results) == 0
    with SessionLocal() as session:
        artifact = session.get(Artifact, artifact_id)
        audit_count = session.scalar(
            select(func.count(AuditLog.id)).where(
                AuditLog.entity_id == artifact_id,
                AuditLog.action == "artifact.content_deleted",
            )
        )
        assert artifact is not None and artifact.content_deleted_at == now
        assert audit_count == 1


def test_reingested_content_after_tombstone_creates_a_new_live_artifact(
    tmp_path: Path,
) -> None:
    now = datetime.now(UTC)
    old_id, _storage_uri, _sha256 = _register(
        tmp_path,
        content=b"reingested retention bytes",
        expires_relative_to=now - timedelta(seconds=1),
    )
    store = LocalArtifactStore(tmp_path)
    with SessionLocal.begin() as session:
        purge_expired_artifacts(
            session,
            artifact_store=store,
            actor_id="scheduler-retention-reingest",
            now=now,
        )

    stored = store.put_bytes(
        kind="retention-test",
        content=b"reingested retention bytes",
        mime_type="application/octet-stream",
    )
    with SessionLocal.begin() as session:
        workspace = ensure_default_workspace(session)
        current = register_artifact(
            session,
            workspace_id=workspace.id,
            stored=stored,
            artifact_store=store,
            actor_id="retention-reingest",
            request_id=None,
            retention_days=30,
            now=now,
        )
        current_id = current.id

    assert current_id != old_id
    with SessionLocal() as session:
        old = session.get(Artifact, old_id)
        current = session.get(Artifact, current_id)
        assert old is not None and old.content_deleted_at == now
        assert current is not None and current.content_deleted_at is None
        assert current.content_expires_at == now + timedelta(days=30)


def test_registration_reentry_extends_retention_once_with_audit(
    tmp_path: Path,
) -> None:
    now = datetime.now(UTC)
    artifact_id, _storage_uri, _sha256 = _register(
        tmp_path,
        content=b"retention extension bytes",
        expires_relative_to=now + timedelta(days=1),
    )
    store = LocalArtifactStore(tmp_path)
    stored = store.put_bytes(
        kind="retention-test",
        content=b"retention extension bytes",
        mime_type="application/octet-stream",
    )
    assert stored.materialized is False

    with SessionLocal.begin() as session:
        workspace = ensure_default_workspace(session)
        first = register_artifact(
            session,
            workspace_id=workspace.id,
            stored=stored,
            artifact_store=store,
            actor_id="retention-extension",
            request_id="retention-extension-request",
            retention_days=30,
            now=now,
        )
        assert first.id == artifact_id
    with SessionLocal.begin() as session:
        workspace = ensure_default_workspace(session)
        replay = register_artifact(
            session,
            workspace_id=workspace.id,
            stored=store.put_bytes(
                kind="retention-test",
                content=b"retention extension bytes",
                mime_type="application/octet-stream",
            ),
            artifact_store=store,
            actor_id="retention-extension",
            request_id="retention-extension-request",
            retention_days=30,
            now=now,
        )
        assert replay.id == artifact_id

    with SessionLocal() as session:
        artifact = session.get(Artifact, artifact_id)
        audits = list(
            session.scalars(
                select(AuditLog).where(
                    AuditLog.entity_id == artifact_id,
                    AuditLog.action == "artifact.retention_extended",
                )
            )
        )
        assert artifact is not None
        assert artifact.content_expires_at == now + timedelta(days=30)
        assert len(audits) == 1
        assert audits[0].request_id == "retention-extension-request"
        assert audits[0].details["content_expires_at"] == (
            now + timedelta(days=30)
        ).isoformat()
        assert audits[0].details["content_rematerialized"] is False


def test_registration_audits_content_materialization_without_ttl_change(
    tmp_path: Path,
) -> None:
    now = datetime.now(UTC)
    artifact_id, storage_uri, sha256 = _register(
        tmp_path,
        content=b"audited rematerialization bytes",
        expires_relative_to=now + timedelta(days=30),
    )
    store = LocalArtifactStore(tmp_path)
    assert store.delete_content(storage_uri, expected_sha256=sha256) is True
    stored = store.put_bytes(
        kind="retention-test",
        content=b"audited rematerialization bytes",
        mime_type="application/octet-stream",
    )
    assert stored.materialized is True

    with SessionLocal.begin() as session:
        workspace = ensure_default_workspace(session)
        artifact = register_artifact(
            session,
            workspace_id=workspace.id,
            stored=stored,
            artifact_store=store,
            actor_id="content-materialization-auditor",
            request_id="content-materialization-request",
            retention_days=1,
            now=now,
        )
        assert artifact.id == artifact_id

    with SessionLocal() as session:
        artifact = session.get(Artifact, artifact_id)
        audits = list(
            session.scalars(
                select(AuditLog).where(
                    AuditLog.entity_id == artifact_id,
                    AuditLog.action == "artifact.content_materialized",
                )
            )
        )
        assert artifact is not None
        assert artifact.content_expires_at == now + timedelta(days=30)
        assert len(audits) == 1
        assert audits[0].request_id == "content-materialization-request"
        assert audits[0].details["size_bytes"] == len(
            b"audited rematerialization bytes"
        )


def test_cross_workspace_live_reference_prevents_shared_content_unlink(
    tmp_path: Path,
) -> None:
    now = datetime.now(UTC)
    due_id, storage_uri, sha256 = _register(
        tmp_path,
        content=b"cross workspace retained bytes",
        expires_relative_to=now - timedelta(seconds=1),
    )
    store = LocalArtifactStore(tmp_path)
    stored = store.put_bytes(
        kind="retention-test",
        content=b"cross workspace retained bytes",
        mime_type="application/octet-stream",
    )
    with SessionLocal.begin() as session:
        other_workspace = Workspace(name="retention-other-workspace-live")
        session.add(other_workspace)
        session.flush()
        retained = register_artifact(
            session,
            workspace_id=other_workspace.id,
            stored=stored,
            artifact_store=store,
            actor_id="cross-workspace-registration",
            request_id=None,
            retention_days=1,
            now=now,
        )
        retained_id = retained.id

    with SessionLocal.begin() as session:
        first = purge_expired_artifacts(
            session,
            artifact_store=store,
            actor_id="cross-workspace-retention",
            now=now,
        )

    assert first.eligible_count == 1
    assert first.tombstoned_count == 1
    assert first.physical_deleted_count == 0
    assert first.already_missing_count == 0
    assert store.read_bytes(storage_uri, expected_sha256=sha256) == (
        b"cross workspace retained bytes"
    )
    with SessionLocal() as session:
        due = session.get(Artifact, due_id)
        retained = session.get(Artifact, retained_id)
        audit = session.scalar(
            select(AuditLog).where(
                AuditLog.entity_id == due_id,
                AuditLog.action == "artifact.content_deleted",
            )
        )
        assert due is not None and due.content_deleted_at == now
        assert retained is not None and retained.content_deleted_at is None
        assert audit is not None
        assert audit.details["physical_deleted"] is False
        assert audit.details["physical_already_missing"] is False
        assert audit.details["shared_content_retained"] is True
        assert audit.details["live_reference_count_after"] == 1

    later = now + timedelta(days=2)
    with SessionLocal.begin() as session:
        second = purge_expired_artifacts(
            session,
            artifact_store=store,
            actor_id="cross-workspace-retention",
            now=later,
        )
    assert second.eligible_count == 1
    assert second.tombstoned_count == 1
    assert second.physical_deleted_count == 1
    assert store.delete_content(storage_uri, expected_sha256=sha256) is False


def test_all_due_cross_workspace_rows_are_tombstoned_as_one_content_group(
    tmp_path: Path,
) -> None:
    now = datetime.now(UTC)
    first_id, storage_uri, sha256 = _register(
        tmp_path,
        content=b"cross workspace all due bytes",
        expires_relative_to=now - timedelta(seconds=1),
    )
    store = LocalArtifactStore(tmp_path)
    with SessionLocal.begin() as session:
        other_workspace = Workspace(name="retention-other-workspace-due")
        session.add(other_workspace)
        session.flush()
        second = register_artifact(
            session,
            workspace_id=other_workspace.id,
            stored=store.put_bytes(
                kind="retention-test",
                content=b"cross workspace all due bytes",
                mime_type="application/octet-stream",
            ),
            artifact_store=store,
            actor_id="cross-workspace-registration",
            request_id=None,
            retention_days=1,
            now=now - timedelta(days=1, seconds=1),
        )
        second_id = second.id

    with SessionLocal.begin() as session:
        result = purge_expired_artifacts(
            session,
            artifact_store=store,
            actor_id="cross-workspace-group-retention",
            now=now,
            limit=1,
        )

    assert result.eligible_count == 2
    assert result.tombstoned_count == 2
    assert result.physical_deleted_count == 1
    assert result.already_missing_count == 0
    assert store.delete_content(storage_uri, expected_sha256=sha256) is False
    with SessionLocal() as session:
        rows = [session.get(Artifact, artifact_id) for artifact_id in (first_id, second_id)]
        audits = list(
            session.scalars(
                select(AuditLog).where(
                    AuditLog.entity_id.in_([first_id, second_id]),
                    AuditLog.action == "artifact.content_deleted",
                )
            )
        )
        assert all(row is not None and row.content_deleted_at == now for row in rows)
        assert len(audits) == 2
        assert sum(bool(audit.details["physical_deleted"]) for audit in audits) == 1
        assert all(
            audit.details["tombstoned_content_group_size"] == 2
            for audit in audits
        )
        assert all(
            audit.details["live_reference_count_after"] == 0
            for audit in audits
        )


def test_concurrent_registration_extension_wins_and_retention_rechecks_due(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import agentproof.application.artifact_retention as retention_module

    now = datetime.now(UTC)
    artifact_id, storage_uri, sha256 = _register(
        tmp_path,
        content=b"registration wins race bytes",
        expires_relative_to=now - timedelta(seconds=1),
    )
    store = LocalArtifactStore(tmp_path)
    stored = store.put_bytes(
        kind="retention-test",
        content=b"registration wins race bytes",
        mime_type="application/octet-stream",
    )
    registration_ready = Event()
    allow_registration_commit = Event()
    retention_attempted_lock = Event()

    def observed_retention_lock(session, **identity) -> None:
        retention_attempted_lock.set()
        acquire_artifact_content_lock(session, **identity)

    monkeypatch.setattr(
        retention_module,
        "acquire_artifact_content_lock",
        observed_retention_lock,
    )

    def extend_registration() -> uuid.UUID:
        with SessionLocal.begin() as session:
            workspace = ensure_default_workspace(session)
            artifact = register_artifact(
                session,
                workspace_id=workspace.id,
                stored=stored,
                artifact_store=store,
                actor_id="concurrent-registration",
                request_id="concurrent-registration-request",
                retention_days=30,
                now=now,
            )
            registration_ready.set()
            assert allow_registration_commit.wait(timeout=10)
            return artifact.id

    def run_retention():
        with SessionLocal.begin() as session:
            return purge_expired_artifacts(
                session,
                artifact_store=store,
                actor_id="concurrent-retention",
                now=now,
            )

    with ThreadPoolExecutor(max_workers=2) as executor:
        registration_future = executor.submit(extend_registration)
        assert registration_ready.wait(timeout=10)
        retention_future = executor.submit(run_retention)
        assert retention_attempted_lock.wait(timeout=10)
        allow_registration_commit.set()
        assert registration_future.result(timeout=10) == artifact_id
        retention = retention_future.result(timeout=10)

    assert retention.eligible_count == 0
    assert retention.tombstoned_count == 0
    assert retention.physical_deleted_count == 0
    assert store.read_bytes(storage_uri, expected_sha256=sha256) == (
        b"registration wins race bytes"
    )
    with SessionLocal() as session:
        artifact = session.get(Artifact, artifact_id)
        extension_audits = session.scalar(
            select(func.count(AuditLog.id)).where(
                AuditLog.entity_id == artifact_id,
                AuditLog.action == "artifact.retention_extended",
            )
        )
        deletion_audits = session.scalar(
            select(func.count(AuditLog.id)).where(
                AuditLog.entity_id == artifact_id,
                AuditLog.action == "artifact.content_deleted",
            )
        )
        assert artifact is not None and artifact.content_deleted_at is None
        assert artifact.content_expires_at == now + timedelta(days=30)
        assert extension_audits == 1
        assert deletion_audits == 0


def test_retention_wins_race_and_registration_rematerializes_new_live_content(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import agentproof.application.artifact_retention as retention_module
    import agentproof.application.artifacts as artifacts_module

    now = datetime.now(UTC)
    old_id, storage_uri, sha256 = _register(
        tmp_path,
        content=b"retention wins race bytes",
        expires_relative_to=now - timedelta(seconds=1),
    )
    store = LocalArtifactStore(tmp_path)
    retention_has_lock = Event()
    allow_retention_delete = Event()
    registration_attempted_lock = Event()

    def paused_retention_lock(session, **identity) -> None:
        acquire_artifact_content_lock(session, **identity)
        retention_has_lock.set()
        assert allow_retention_delete.wait(timeout=10)

    def observed_registration_lock(session, **identity) -> None:
        registration_attempted_lock.set()
        acquire_artifact_content_lock(session, **identity)

    monkeypatch.setattr(
        retention_module,
        "acquire_artifact_content_lock",
        paused_retention_lock,
    )
    monkeypatch.setattr(
        artifacts_module,
        "acquire_artifact_content_lock",
        observed_registration_lock,
    )

    def run_retention():
        with SessionLocal.begin() as session:
            return purge_expired_artifacts(
                session,
                artifact_store=store,
                actor_id="retention-race-winner",
                now=now,
            )

    def register_after_retention(stored) -> uuid.UUID:
        with SessionLocal.begin() as session:
            workspace = ensure_default_workspace(session)
            artifact = register_artifact(
                session,
                workspace_id=workspace.id,
                stored=stored,
                artifact_store=store,
                actor_id="registration-race-recovery",
                request_id="registration-race-recovery-request",
                retention_days=30,
                now=now,
            )
            return artifact.id

    with ThreadPoolExecutor(max_workers=2) as executor:
        retention_future = executor.submit(run_retention)
        assert retention_has_lock.wait(timeout=10)
        stored = store.put_bytes(
            kind="retention-test",
            content=b"retention wins race bytes",
            mime_type="application/octet-stream",
        )
        assert stored.materialized is False
        registration_future = executor.submit(register_after_retention, stored)
        assert registration_attempted_lock.wait(timeout=10)
        allow_retention_delete.set()
        retention = retention_future.result(timeout=10)
        current_id = registration_future.result(timeout=10)

    assert retention.eligible_count == 1
    assert retention.tombstoned_count == 1
    assert retention.physical_deleted_count == 1
    assert current_id != old_id
    assert store.read_bytes(storage_uri, expected_sha256=sha256) == (
        b"retention wins race bytes"
    )
    with SessionLocal() as session:
        old = session.get(Artifact, old_id)
        current = session.get(Artifact, current_id)
        deletion_audits = session.scalar(
            select(func.count(AuditLog.id)).where(
                AuditLog.entity_id == old_id,
                AuditLog.action == "artifact.content_deleted",
            )
        )
        creation_audit = session.scalar(
            select(AuditLog).where(
                AuditLog.entity_id == current_id,
                AuditLog.action == "artifact.created",
            )
        )
        assert old is not None and old.content_deleted_at == now
        assert current is not None and current.content_deleted_at is None
        assert current.content_expires_at == now + timedelta(days=30)
        assert deletion_audits == 1
        assert creation_audit is not None
        assert creation_audit.details["content_materialized"] is True
