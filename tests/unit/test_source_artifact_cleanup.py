from __future__ import annotations

import os
import stat
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest

from agentproof.application import source_artifact_cleanup as cleanup
from agentproof.application.workspaces import DEFAULT_WORKSPACE_ID
from agentproof.infrastructure.artifacts import LocalArtifactStore
from agentproof.infrastructure.db.models import Artifact, AuditLog
from agentproof.security.redaction import redact_value


NOW = datetime(2030, 1, 1, tzinfo=UTC)


class FakeSession:
    def __init__(self, *, lock_available=True):
        self.rows = []
        self.lock_available = lock_available
        self.reference_checks = 0
        self.on_lock = None

    def scalar(self, statement):
        compiled = statement.compile()
        if "pg_try_advisory_xact_lock" in str(compiled):
            if self.on_lock:
                self.on_lock()
            return self.lock_available
        if "FROM audit_logs" in str(compiled):
            parameters = compiled.params
            return next((row.id for row in self.rows if isinstance(row, AuditLog)
                         and row.entity_type == "source_stage"
                         and row.entity_id == parameters["entity_id_1"]
                         and row.action == parameters["action_1"]), None)
        assert "artifacts.content_deleted_at IS NULL" in str(compiled)
        self.reference_checks += 1
        parameters = compiled.params
        return next((row.id for row in self.rows if isinstance(row, Artifact)
                     and row.kind == parameters["kind_1"] and row.sha256 == parameters["sha256_1"]
                     and row.content_deleted_at is None), None)

    def add(self, row):
        if isinstance(row, AuditLog) and row.id is None:
            row.id = uuid.uuid4()
        self.rows.append(row)

    def scalars(self, statement):
        parameters = statement.compile().params
        completed = {row.entity_id for row in self.rows if isinstance(row, AuditLog)
                     and row.action == "source_stage.deleted"}
        candidates = sorted((row for row in self.rows if isinstance(row, AuditLog)
                             and row.action == "source_stage.discovered"
                             and row.entity_id not in completed), key=lambda row: row.id)
        if "id_1" in parameters:
            candidates = [row for row in candidates if row.id > parameters["id_1"]]
        return candidates[:cleanup.MAX_ORPHAN_CHECKS]

    def flush(self):
        pass


@pytest.fixture(autouse=True)
def isolated_cursors(monkeypatch):
    cleanup._reset_scan_cursors()
    monkeypatch.setattr(cleanup, "ensure_default_workspace", lambda _session: SimpleNamespace(id=DEFAULT_WORKSPACE_ID))
    yield
    cleanup._reset_scan_cursors()


def old_file(store, content=b'{"synthetic":true}', *, kind="source_snapshot", age_hours=25):
    stored = store.put_bytes(kind=kind, content=content, mime_type="application/json")
    path = store.root / stored.storage_uri.removeprefix("artifact://")
    timestamp = (NOW - timedelta(hours=age_hours)).timestamp()
    os.utime(path, (timestamp, timestamp))
    return stored, path


def discover(session, store):
    return cleanup.discover_source_orphans(session, artifact_store=store, actor_id="scheduler-source-cleanup", now=NOW)


@pytest.mark.parametrize("kind", cleanup.SOURCE_ORPHAN_KINDS)
def test_discovery_registers_expired_receipt_and_audit_but_never_unlinks(tmp_path, monkeypatch, kind):
    store = LocalArtifactStore(tmp_path / "artifacts")
    stored, path = old_file(store, kind=kind)
    monkeypatch.setattr(store, "delete_content", lambda *_a, **_k: pytest.fail("discovery must not delete"))
    session = FakeSession()
    assert discover(session, store) == 1
    assert path.read_bytes() == stored.content_bytes
    receipt = next(row for row in session.rows if isinstance(row, Artifact))
    audit = next(row for row in session.rows if isinstance(row, AuditLog))
    assert receipt.sha256 == stored.sha256
    assert receipt.kind == kind
    assert receipt.content_expires_at < NOW
    assert receipt.content_deleted_at is None
    assert audit.action == "artifact.orphan_discovered"
    assert audit.entity_id == receipt.id
    assert audit.details["source_upload_registered"] is False
    assert "synthetic" not in str(audit.details)
    assert discover(session, store) == 0


@pytest.mark.parametrize("hours", [0, 23, 24, -1])
def test_new_or_exactly_24_hour_files_never_adopted(tmp_path, hours):
    store = LocalArtifactStore(tmp_path / "artifacts")
    _, path = old_file(store, age_hours=hours)
    session = FakeSession()
    assert discover(session, store) == 0
    assert path.exists()
    assert session.reference_checks == 0


@pytest.mark.parametrize("kind", ["report_json", "source_snapshots", "source_snapshot_backup", "unrelated"])
def test_unrelated_artifact_kinds_never_touched(tmp_path, kind):
    store = LocalArtifactStore(tmp_path / "artifacts")
    _, path = old_file(store, kind=kind)
    session = FakeSession()
    assert discover(session, store) == 0
    assert path.exists()
    assert not session.rows


@pytest.mark.parametrize("expired", [True, False])
def test_live_reference_in_any_workspace_protects_content(tmp_path, expired):
    store = LocalArtifactStore(tmp_path / "artifacts")
    stored, path = old_file(store)
    session = FakeSession()
    session.rows.append(Artifact(id=uuid.uuid4(), workspace_id=uuid.uuid4(), kind=stored.kind,
                                 sha256=stored.sha256, content_expires_at=NOW + timedelta(days=-1 if expired else 1)))
    assert discover(session, store) == 0
    assert path.exists()
    assert len(session.rows) == 1


def test_old_tombstone_not_modified_and_does_not_hide_rematerialized_rollback_debris(tmp_path):
    store = LocalArtifactStore(tmp_path / "artifacts")
    stored, path = old_file(store)
    old_id = uuid.uuid4()
    tombstone = Artifact(id=old_id, workspace_id=DEFAULT_WORKSPACE_ID, kind=stored.kind,
                         sha256=stored.sha256, content_deleted_at=NOW - timedelta(days=2),
                         content_deleted_by="earlier-maintenance", content_deletion_reason="RETENTION_EXPIRED")
    session = FakeSession()
    session.rows.append(tombstone)
    assert discover(session, store) == 1
    receipts = [row for row in session.rows if isinstance(row, Artifact)]
    assert len(receipts) == 2
    assert receipts[0].id == old_id
    assert receipts[0].content_deleted_by == "earlier-maintenance"
    assert receipts[1].id != old_id
    assert receipts[1].content_deleted_at is None
    assert path.exists()


def test_inflight_registration_lock_is_skipped_nonblocking(tmp_path):
    store = LocalArtifactStore(tmp_path / "artifacts")
    _, path = old_file(store)
    session = FakeSession(lock_available=False)
    assert discover(session, store) == 0
    assert session.reference_checks == 0
    assert path.exists()


def test_file_age_and_references_rechecked_after_lock(tmp_path):
    store = LocalArtifactStore(tmp_path / "artifacts")
    _, path = old_file(store)
    session = FakeSession()
    session.on_lock = lambda: os.utime(path, (NOW.timestamp(), NOW.timestamp()))
    assert discover(session, store) == 0
    assert path.exists()


def test_digest_tampering_and_oversized_content_fail_closed(tmp_path, caplog):
    store = LocalArtifactStore(tmp_path / "artifacts")
    _, path = old_file(store)
    path.write_bytes(b"synthetic-sensitive-value-never-logged")
    timestamp = (NOW - timedelta(days=2)).timestamp()
    os.utime(path, (timestamp, timestamp))
    _, oversized = old_file(store, b"x" * (cleanup.MAX_SOURCE_DOCUMENT_BYTES + 1), kind="source_round")
    session = FakeSession()
    assert discover(session, store) == 0
    assert path.exists() and oversized.exists()
    assert "synthetic-sensitive" not in caplog.text


def test_invalid_names_and_wrong_digest_prefix_not_adopted(tmp_path):
    store = LocalArtifactStore(tmp_path / "artifacts")
    stored, path = old_file(store)
    wrong_prefix = "00" if stored.sha256[:2] != "00" else "01"
    wrong = store.root / stored.kind / wrong_prefix / stored.sha256
    wrong.parent.mkdir(parents=True)
    path.rename(wrong)
    (wrong.parent / "not-a-digest").write_bytes(b"synthetic")
    session = FakeSession()
    assert discover(session, store) == 0
    assert wrong.exists()


@pytest.mark.parametrize("link_level", ["kind", "prefix", "file"])
def test_symlinks_at_every_level_are_never_followed(tmp_path, link_level):
    store = LocalArtifactStore(tmp_path / "artifacts")
    stored, path = old_file(store)
    target = path if link_level == "file" else path.parent if link_level == "prefix" else path.parent.parent
    outside = tmp_path / "outside"
    target.rename(outside)
    try:
        target.symlink_to(outside, target_is_directory=link_level != "file")
    except OSError:
        pytest.skip("Windows symlink permission unavailable")
    session = FakeSession()
    assert discover(session, store) == 0
    assert outside.exists()


def test_windows_reparse_metadata_is_rejected_without_following(tmp_path, monkeypatch):
    store = LocalArtifactStore(tmp_path / "artifacts")
    _, path = old_file(store)
    original = Path.lstat
    def marked(candidate):
        if candidate == path.parent:
            return SimpleNamespace(st_mode=stat.S_IFDIR, st_file_attributes=0x400)
        return original(candidate)
    monkeypatch.setattr(Path, "lstat", marked)
    assert discover(FakeSession(), store) == 0


def test_per_tick_caps_and_resume_cursor_prevent_starvation(tmp_path, monkeypatch):
    assert cleanup.MAX_ORPHAN_CHECKS == 1000
    assert cleanup.MAX_ORPHAN_DISCOVERIES == 100
    monkeypatch.setattr(cleanup, "MAX_ORPHAN_CHECKS", 3)
    monkeypatch.setattr(cleanup, "MAX_ORPHAN_DISCOVERIES", 2)
    store = LocalArtifactStore(tmp_path / "artifacts")
    for index in range(5):
        old_file(store, f"synthetic-{index}".encode())
    session = FakeSession()
    assert discover(session, store) == 2
    assert discover(session, store) == 2
    assert discover(session, store) == 1
    cleanup._reset_scan_cursors()
    session.reference_checks = 0
    assert discover(session, store) == 0
    assert session.reference_checks == 3
    assert discover(session, store) == 0
    assert session.reference_checks == 5


def test_rollbacks_and_process_restarts_can_safely_rediscover(tmp_path):
    store = LocalArtifactStore(tmp_path / "artifacts")
    _, path = old_file(store)
    rolled_back = FakeSession()
    assert discover(rolled_back, store) == 1
    assert path.exists()
    cleanup._reset_scan_cursors()
    fresh_database_view = FakeSession()
    assert discover(fresh_database_view, store) == 1
    assert path.exists()


def test_timestamp_must_be_timezone_aware(tmp_path):
    store = LocalArtifactStore(tmp_path / "artifacts")
    with pytest.raises(ValueError, match="SOURCE_CLEANUP_TIMESTAMP_INVALID"):
        cleanup.discover_source_orphans(FakeSession(), artifact_store=store,
                                        actor_id="scheduler-source-cleanup", now=datetime(2030, 1, 1))


def stage_file(store, *, name=".artifact-synthetic", kind="source_snapshot", age_hours=25):
    path = store.root / kind / "ab" / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b'{"synthetic source":"partial or complete"}')
    timestamp = (NOW - timedelta(hours=age_hours)).timestamp()
    os.utime(path, (timestamp, timestamp))
    return path


def purge_stages(session, store):
    return cleanup.purge_source_staging(session, artifact_store=store,
                                        actor_id="scheduler-source-cleanup", now=NOW)


@pytest.mark.parametrize("kind", cleanup.SOURCE_ORPHAN_KINDS)
def test_staging_receipt_precedes_exact_delete_and_records_state_transition(tmp_path, kind):
    store = LocalArtifactStore(tmp_path / "artifacts")
    path = stage_file(store, kind=kind)
    session = FakeSession()
    assert purge_stages(session, store) == 0
    assert path.exists()
    assert discover(session, store) == 1
    assert path.exists()
    assert not any(isinstance(row, Artifact) for row in session.rows)
    discovery = next(row for row in session.rows if row.action == "source_stage.discovered")
    assert discovery.after_state == "LIVE"
    assert discovery.details["relative_path"] == path.relative_to(store.root).as_posix()
    assert "partial or complete" not in str(discovery.details)
    assert purge_stages(session, store) == 1
    assert not path.exists()
    deletion = next(row for row in session.rows if row.action == "source_stage.deleted")
    assert (deletion.before_state, deletion.after_state) == ("LIVE", "DELETED")
    assert deletion.details["physical_deleted"] is True
    assert deletion.details["already_missing"] is False
    assert purge_stages(session, store) == 0


def test_staging_delete_crash_can_recover_from_receipt_without_guessing_cause(tmp_path):
    store = LocalArtifactStore(tmp_path / "artifacts")
    path = stage_file(store)
    session = FakeSession()
    assert discover(session, store) == 1
    path.unlink()  # Previous physical deletion committed no deletion event.
    assert purge_stages(session, store) == 1
    deletion = next(row for row in session.rows if row.action == "source_stage.deleted")
    assert deletion.details["physical_deleted"] is False
    assert deletion.details["already_missing"] is True


def test_staging_hash_change_fresh_files_and_uncommitted_lock_are_preserved(tmp_path):
    store = LocalArtifactStore(tmp_path / "artifacts")
    fresh = stage_file(store, name=".artifact-fresh", age_hours=0)
    changed = stage_file(store, name=".artifact-changed")
    locked = stage_file(store, name=".artifact-locked")
    session = FakeSession()
    assert discover(session, store) == 2
    changed.write_bytes(b"changed data")
    timestamp = (NOW - timedelta(hours=25)).timestamp()
    os.utime(changed, (timestamp, timestamp))
    session.lock_available = False
    assert purge_stages(session, store) == 0
    assert all(path.exists() for path in (fresh, changed, locked))
    session.lock_available = True
    cleanup._reset_scan_cursors()
    assert purge_stages(session, store) == 1
    assert fresh.exists() and changed.exists() and not locked.exists()


def test_staging_same_filename_new_incarnation_gets_new_receipt(tmp_path):
    store = LocalArtifactStore(tmp_path / "artifacts")
    path = stage_file(store)
    session = FakeSession()
    assert discover(session, store) == 1
    assert purge_stages(session, store) == 1
    stage_file(store, age_hours=26)
    cleanup._reset_scan_cursors()
    assert discover(session, store) == 1
    assert purge_stages(session, store) == 1
    assert not path.exists()
    assert len({row.entity_id for row in session.rows if row.action == "source_stage.discovered"}) == 2


@pytest.mark.parametrize("relative", [
    "../outside", "source_snapshot/../.artifact-test", "unrelated/ab/.artifact-test",
    "source_snapshot/ab/ordinary-file", "source_snapshot/ab/.artifact-test/child",
    "source_snapshot\\ab\\.artifact-test", "/source_snapshot/ab/.artifact-test",
])
def test_forged_stage_receipt_paths_never_authorize_deletion(tmp_path, relative):
    store = LocalArtifactStore(tmp_path / "artifacts")
    path = stage_file(store)
    session = FakeSession()
    assert discover(session, store) == 1
    session.rows[0].details = {**session.rows[0].details, "relative_path": relative}
    assert purge_stages(session, store) == 0
    assert path.exists()


def test_staging_per_tick_receipt_and_delete_caps(tmp_path, monkeypatch):
    monkeypatch.setattr(cleanup, "MAX_ORPHAN_DISCOVERIES", 2)
    monkeypatch.setattr(cleanup, "MAX_ORPHAN_CHECKS", 3)
    store = LocalArtifactStore(tmp_path / "artifacts")
    for index in range(5):
        stage_file(store, name=f".artifact-test-{index}")
    session = FakeSession()
    assert discover(session, store) == 2
    assert discover(session, store) == 2
    assert discover(session, store) == 1
    assert purge_stages(session, store) == 2
    assert purge_stages(session, store) == 2
    assert purge_stages(session, store) == 1


def test_phone_shaped_hash_round_trips_through_audit_redaction():
    digest = "a" * 20 + "13800000000" + "b" * 33
    assert len(digest) == 64
    assert redact_value({"sha256": digest}) != {"sha256": digest}
    detail = {"sha256_alpha": cleanup._encode_stage_digest(digest)}
    assert redact_value(detail) == detail
    assert cleanup._decode_stage_digest(detail["sha256_alpha"]) == digest
    assert cleanup._decode_stage_digest(digest) is None


def test_redaction_unsafe_staging_path_never_becomes_corrupted_receipt(tmp_path):
    store = LocalArtifactStore(tmp_path / "artifacts")
    path = stage_file(store, name=".artifact-13800000000")
    session = FakeSession()
    assert discover(session, store) == 0
    assert not session.rows
    assert path.exists()
