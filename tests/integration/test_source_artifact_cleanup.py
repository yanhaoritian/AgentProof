from __future__ import annotations

import os
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import func, select

from agentproof.application.artifact_retention import purge_expired_artifacts
from agentproof.application.artifacts import register_artifact
from agentproof.application.source_artifact_cleanup import _reset_scan_cursors, discover_source_orphans, purge_source_staging
from agentproof.application.workspaces import ensure_default_workspace
from agentproof.infrastructure.artifacts import LocalArtifactStore
from agentproof.infrastructure.db.models import Artifact, AuditLog
from agentproof.infrastructure.db.session import SessionLocal


pytestmark = pytest.mark.integration


@pytest.fixture(autouse=True)
def clear_cursor():
    _reset_scan_cursors()
    yield
    _reset_scan_cursors()


def _age(store, stored, now):
    path = store.root / stored.storage_uri.removeprefix("artifact://")
    timestamp = (now - timedelta(hours=25)).timestamp()
    os.utime(path, (timestamp, timestamp))
    return path


def _register(session, store, stored, *, now):
    workspace = ensure_default_workspace(session)
    return register_artifact(session, workspace_id=workspace.id, stored=stored,
                             artifact_store=store, actor_id="source-cleanup-test",
                             request_id=None, retention_days=1, now=now)


def test_source_rollback_orphan_has_durable_receipt_before_crash_recoverable_deletion(tmp_path):
    now = datetime.now(UTC)
    store = LocalArtifactStore(tmp_path)
    stored = store.put_text(kind="source_snapshot", text='{"synthetic_source":"not logged"}')
    with pytest.raises(RuntimeError, match="simulated rollback"):
        with SessionLocal.begin() as session:
            _register(session, store, stored, now=now)
            raise RuntimeError("simulated rollback")
    path = _age(store, stored, now)
    with SessionLocal() as session:
        assert session.scalar(select(func.count()).select_from(Artifact)) == 0
    with SessionLocal.begin() as session:
        assert discover_source_orphans(session, artifact_store=store, actor_id="scheduler-cleanup-test", now=now) == 1
    assert path.exists()
    with SessionLocal() as session:
        receipt = session.scalar(select(Artifact))
        receipt_id = receipt.id
        assert receipt.content_deleted_at is None
        assert session.scalar(select(func.count()).select_from(AuditLog).where(AuditLog.action == "artifact.orphan_discovered")) == 1
    # Simulate a process dying after unlink but before the deletion transaction
    # commits. The earlier discovery transaction remains a durable recovery key.
    with pytest.raises(RuntimeError, match="simulated delete crash"):
        with SessionLocal.begin() as session:
            result = purge_expired_artifacts(session, artifact_store=store, actor_id="scheduler-cleanup-test", now=now)
            assert result.physical_deleted_count == 1
            raise RuntimeError("simulated delete crash")
    assert not path.exists()
    with SessionLocal.begin() as session:
        result = purge_expired_artifacts(session, artifact_store=store, actor_id="scheduler-cleanup-test", now=now)
        assert result.already_missing_count == 1
        assert result.tombstoned_count == 1
    with SessionLocal() as session:
        receipt = session.get(Artifact, receipt_id)
        assert receipt.content_deleted_at == now
        actions = list(session.scalars(select(AuditLog.action).where(AuditLog.entity_id == receipt_id)))
        assert actions.count("artifact.orphan_discovered") == 1
        assert actions.count("artifact.content_deleted") == 1


def test_source_cleanup_skips_pending_registration_using_same_digest_lock(tmp_path):
    now = datetime.now(UTC)
    store = LocalArtifactStore(tmp_path)
    stored = store.put_text(kind="source_round", text='{"synthetic_round":1}')
    path = _age(store, stored, now)
    with SessionLocal.begin() as session:
        ensure_default_workspace(session)
    with SessionLocal.begin() as in_flight:
        _register(in_flight, store, stored, now=now)
        with SessionLocal.begin() as cleanup_session:
            assert discover_source_orphans(cleanup_session, artifact_store=store, actor_id="scheduler-cleanup-test", now=now) == 0
    assert path.exists()
    with SessionLocal() as session:
        assert session.scalar(select(func.count()).select_from(Artifact)) == 1
        assert session.scalar(select(func.count()).select_from(AuditLog).where(AuditLog.action == "artifact.orphan_discovered")) == 0


def test_tombstone_does_not_hide_same_digest_rematerialized_by_failed_reupload(tmp_path):
    now = datetime.now(UTC)
    store = LocalArtifactStore(tmp_path)
    stored = store.put_text(kind="source_snapshot", text='{"synthetic_source":"reuploaded"}')
    with SessionLocal.begin() as session:
        original_id = _register(session, store, stored, now=now - timedelta(days=2)).id
    with SessionLocal.begin() as session:
        assert purge_expired_artifacts(session, artifact_store=store, actor_id="scheduler-old-retention", now=now).physical_deleted_count == 1
    # Re-registering identical content re-materializes its old digest. A failed
    # upload must not make those bytes immortal merely because a tombstone exists.
    with pytest.raises(RuntimeError):
        with SessionLocal.begin() as session:
            _register(session, store, stored, now=now)
            raise RuntimeError("simulated reupload rollback")
    path = _age(store, stored, now)
    with SessionLocal.begin() as session:
        assert discover_source_orphans(session, artifact_store=store, actor_id="scheduler-cleanup-test", now=now) == 1
    with SessionLocal.begin() as session:
        assert purge_expired_artifacts(session, artifact_store=store, actor_id="scheduler-cleanup-test", now=now).physical_deleted_count == 1
    assert not path.exists()
    with SessionLocal() as session:
        original = session.get(Artifact, original_id)
        assert original.content_deleted_by == "scheduler-old-retention"
        assert session.scalar(select(func.count()).select_from(Artifact)) == 2
        assert session.scalar(select(func.count()).select_from(AuditLog).where(AuditLog.action == "artifact.orphan_discovered")) == 1


def test_source_cleanup_does_not_adopt_live_expired_artifacts(tmp_path):
    now = datetime.now(UTC)
    store = LocalArtifactStore(tmp_path)
    stored = store.put_text(kind="source_report", text='{"synthetic_report":true}')
    _age(store, stored, now)
    with SessionLocal.begin() as session:
        _register(session, store, stored, now=now - timedelta(days=2))
    with SessionLocal.begin() as session:
        assert discover_source_orphans(session, artifact_store=store, actor_id="scheduler-cleanup-test", now=now) == 0
    with SessionLocal() as session:
        assert session.scalar(select(func.count()).select_from(Artifact)) == 1


def _old_stage(store, now):
    path = store.root / "source_snapshot" / "ab" / ".artifact-synthetic"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b'{"synthetic staged source":"not public"}')
    timestamp = (now - timedelta(hours=25)).timestamp()
    os.utime(path, (timestamp, timestamp))
    return path


def test_staging_receipt_commits_before_delete_and_recovers_unlink_crash(tmp_path):
    now = datetime.now(UTC)
    store = LocalArtifactStore(tmp_path)
    path = _old_stage(store, now)
    with SessionLocal.begin() as session:
        assert discover_source_orphans(session, artifact_store=store, actor_id="scheduler-cleanup-test", now=now) == 1
    assert path.exists()
    with SessionLocal() as session:
        receipt = session.scalar(select(AuditLog).where(AuditLog.action == "source_stage.discovered"))
        entity_id = receipt.entity_id
        assert receipt.after_state == "LIVE"
        assert "not public" not in str(receipt.details)
    with pytest.raises(RuntimeError):
        with SessionLocal.begin() as session:
            assert purge_source_staging(session, artifact_store=store, actor_id="scheduler-cleanup-test", now=now) == 1
            raise RuntimeError("simulate kill after unlink before commit")
    assert not path.exists()
    _reset_scan_cursors()
    with SessionLocal.begin() as session:
        assert purge_source_staging(session, artifact_store=store, actor_id="scheduler-cleanup-test", now=now) == 1
    with SessionLocal() as session:
        deletion = session.scalar(select(AuditLog).where(AuditLog.action == "source_stage.deleted"))
        assert deletion.entity_id == entity_id
        assert deletion.details["already_missing"] is True
        assert deletion.details["physical_deleted"] is False
        assert deletion.after_state == "DELETED"


def test_uncommitted_staging_discovery_rolls_back_without_deletion(tmp_path):
    now = datetime.now(UTC)
    store = LocalArtifactStore(tmp_path)
    path = _old_stage(store, now)
    with pytest.raises(RuntimeError):
        with SessionLocal.begin() as session:
            assert discover_source_orphans(session, artifact_store=store, actor_id="scheduler-cleanup-test", now=now) == 1
            raise RuntimeError("simulate kill before discovery commit")
    assert path.exists()
    _reset_scan_cursors()
    with SessionLocal.begin() as session:
        assert purge_source_staging(session, artifact_store=store, actor_id="scheduler-cleanup-test", now=now) == 0
        assert discover_source_orphans(session, artifact_store=store, actor_id="scheduler-cleanup-test", now=now) == 1
    with SessionLocal.begin() as session:
        assert purge_source_staging(session, artifact_store=store, actor_id="scheduler-cleanup-test", now=now) == 1
    assert not path.exists()
