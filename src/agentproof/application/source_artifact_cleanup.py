"""Durably discover old source orphans before normal retention deletes them.

The caller MUST commit this transaction before calling ``purge_expired_artifacts``.
No bytes are deleted here. A crash before commit leaves an orphan to rediscover;
a crash after commit leaves an ordinary, recoverable Artifact retention record.
"""

from __future__ import annotations

import os
import hashlib
import re
import stat
import threading
import uuid
from collections import OrderedDict
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path, PurePosixPath

from sqlalchemy import exists, func, select
from sqlalchemy.orm import Session, aliased

from agentproof.application.artifact_locks import artifact_content_lock_key
from agentproof.application.workspaces import ensure_default_workspace
from agentproof.domain.enums import ArtifactContentState
from agentproof.domain.state_machines import transition_artifact_content
from agentproof.infrastructure.artifacts import ArtifactIntegrityError, LocalArtifactStore
from agentproof.infrastructure.audit import append_audit
from agentproof.infrastructure.db.models import Artifact, AuditLog
from agentproof.security.identifiers import validate_opaque_identifier
from agentproof.security.redaction import redact_value


SOURCE_ORPHAN_KINDS = ("source_snapshot", "source_round", "source_report")
MAX_ORPHAN_CHECKS = 1000
MAX_ORPHAN_DISCOVERIES = 100
SOURCE_ORPHAN_MIN_AGE = timedelta(hours=24)
MAX_SOURCE_DOCUMENT_BYTES = 4_194_304
_DIGEST = re.compile(r"^[0-9a-f]{64}$")
_STAGING_NAME = re.compile(r"^\.artifact-[a-zA-Z0-9_-]{1,64}$")
_STAGE_NAMESPACE = uuid.UUID("1bfb7bd6-1e29-48ca-9993-fc8f5fce3238")
_HEX_TO_ALPHA = str.maketrans("0123456789abcdef", "abcdefghijklmnop")
_ALPHA_TO_HEX = str.maketrans("abcdefghijklmnop", "0123456789abcdef")

# This is only a bounded scan-position cache, never authoritative task state.
# Restarting safely rescans from the beginning. Keeping the iterator prevents a
# large directory of retained files from starving later orphans on every tick.
_SCANNERS: OrderedDict[str, Iterator[tuple[str, Path]]] = OrderedDict()
_SCANNER_LOCK = threading.Lock()
_STAGE_CURSORS: dict[str, uuid.UUID] = {}


def _regular_path(root: Path, path: Path, *, directory: bool) -> os.stat_result | None:
    """Reject symlinks, Windows junctions/reparse points, and escaped parents."""
    try:
        if root.resolve(strict=True) != root:
            return None
        relative = path.relative_to(root)
        cursor = root
        result = root.lstat()
        for part in relative.parts:
            cursor /= part
            result = cursor.lstat()
            if stat.S_ISLNK(result.st_mode) or getattr(result, "st_file_attributes", 0) & 0x400:
                return None
            if cursor != path and not stat.S_ISDIR(result.st_mode):
                return None
        if path.resolve(strict=True) != path:
            return None
        if directory and not stat.S_ISDIR(result.st_mode):
            return None
        if not directory and not stat.S_ISREG(result.st_mode):
            return None
        return result
    except (OSError, ValueError):
        return None


def _scan_entries(root: Path) -> Iterator[tuple[str, Path]]:
    # Only three explicit source kinds and the fixed 256 SHA prefixes are ever
    # inspected; no arbitrary tree recursion or caller-provided pattern exists.
    for kind in SOURCE_ORPHAN_KINDS:
        kind_path = root / kind
        if _regular_path(root, kind_path, directory=True) is None:
            continue
        for prefix_number in range(256):
            prefix = f"{prefix_number:02x}"
            directory = kind_path / prefix
            if _regular_path(root, directory, directory=True) is None:
                continue
            try:
                with os.scandir(directory) as entries:
                    for entry in entries:
                        # Even unexpected entries count toward the per-tick cap.
                        yield kind, Path(entry.path)
            except OSError:
                continue


def _next_entry(root: Path) -> tuple[str, Path] | None:
    key = str(root)
    with _SCANNER_LOCK:
        scanner = _SCANNERS.get(key)
        if scanner is None:
            while len(_SCANNERS) >= 4:
                _, previous = _SCANNERS.popitem(last=False)
                previous.close()
            scanner = _scan_entries(root)
            _SCANNERS[key] = scanner
        _SCANNERS.move_to_end(key)
        try:
            return next(scanner)
        except StopIteration:
            _SCANNERS.pop(key, None)
            return None


def _reset_scan_cursors() -> None:
    """Close transient scan handles (also used by maintenance unit tests)."""
    with _SCANNER_LOCK:
        for scanner in _SCANNERS.values():
            scanner.close()
        _SCANNERS.clear()
        _STAGE_CURSORS.clear()


def _stage_relative_path(root: Path, relative: str) -> Path | None:
    if not isinstance(relative, str) or "\\" in relative:
        return None
    parts = PurePosixPath(relative).parts
    if (len(parts) != 3 or PurePosixPath(relative).as_posix() != relative
            or parts[0] not in SOURCE_ORPHAN_KINDS
            or re.fullmatch(r"[0-9a-f]{2}", parts[1]) is None
            or _STAGING_NAME.fullmatch(parts[2]) is None):
        return None
    return root.joinpath(*parts)


def _stage_file_state(root: Path, path: Path) -> tuple[str, os.stat_result | None]:
    """Distinguish genuinely absent files from links, devices, or bad parents."""
    try:
        if root.resolve(strict=True) != root:
            return "unsafe", None
        cursor = root
        for part in path.relative_to(root).parts:
            cursor /= part
            try:
                value = cursor.lstat()
            except FileNotFoundError:
                return "missing", None
            if stat.S_ISLNK(value.st_mode) or getattr(value, "st_file_attributes", 0) & 0x400:
                return "unsafe", None
            if cursor != path and not stat.S_ISDIR(value.st_mode):
                return "unsafe", None
        if not stat.S_ISREG(value.st_mode) or path.resolve(strict=True) != path:
            return "unsafe", None
        return "present", value
    except (OSError, ValueError):
        return "unsafe", None


def _stage_lock(session: Session, relative: str) -> bool:
    digest = hashlib.sha256(relative.encode("ascii")).hexdigest()
    return bool(session.scalar(select(func.pg_try_advisory_xact_lock(
        artifact_content_lock_key(kind="source_staging", sha256=digest),
    ))))


def _encode_stage_digest(digest: str) -> str:
    return digest.translate(_HEX_TO_ALPHA)


def _decode_stage_digest(encoded: object) -> str | None:
    if not isinstance(encoded, str) or re.fullmatch(r"[a-p]{64}", encoded) is None:
        return None
    return encoded.translate(_ALPHA_TO_HEX)


def _read_stage(root: Path, path: Path) -> tuple[str, os.stat_result] | None:
    state, before = _stage_file_state(root, path)
    if state != "present" or before is None or before.st_size > MAX_SOURCE_DOCUMENT_BYTES:
        return None
    try:
        with path.open("rb") as handle:
            content = handle.read(MAX_SOURCE_DOCUMENT_BYTES + 1)
    except OSError:
        return None
    state, after = _stage_file_state(root, path)
    if state != "present" or after is None or len(content) > MAX_SOURCE_DOCUMENT_BYTES:
        return None
    if (before.st_dev, before.st_ino, before.st_size, before.st_mtime_ns) != (
        after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns,
    ) or len(content) != after.st_size:
        return None
    return hashlib.sha256(content).hexdigest(), after


def _discover_stage(session: Session, *, root: Path, path: Path, actor: str,
                    workspace_id: uuid.UUID, cutoff: float) -> bool:
    relative = path.relative_to(root).as_posix()
    if _stage_relative_path(root, relative) is None:
        return False
    state, before = _stage_file_state(root, path)
    if state != "present" or before is None or before.st_mtime >= cutoff:
        return False
    if not _stage_lock(session, relative):
        return False
    checked = _read_stage(root, path)
    if checked is None:
        return False
    digest, current = checked
    if current.st_mtime >= cutoff:
        return False
    # Include the file incarnation so a later temp-name reuse cannot inherit a
    # former deletion receipt for the same path and bytes.
    entity_id = uuid.uuid5(_STAGE_NAMESPACE, f"{relative}\0{digest}\0{current.st_mtime_ns}")
    if session.scalar(select(AuditLog.id).where(
        AuditLog.entity_type == "source_stage", AuditLog.entity_id == entity_id,
        AuditLog.action == "source_stage.discovered",
    ).limit(1)) is not None:
        return False
    detail = {
        "relative_path": relative, "sha256_alpha": _encode_stage_digest(digest),
        "size_bytes": current.st_size, "mtime_ns": current.st_mtime_ns,
        "reason": "ORPHAN_SOURCE_STAGING",
    }
    # Audit redaction is intentionally conservative. Machine receipts use a
    # letters-only hash, and an unexpected path must survive redaction exactly
    # before it can become deletion authority. Never weaken global redaction.
    if redact_value(detail) != detail:
        return False
    append_audit(session, workspace_id=workspace_id, actor_type="SCHEDULER", actor_id=actor,
                 action="source_stage.discovered", entity_type="source_stage", entity_id=entity_id,
                 after_state=ArtifactContentState.LIVE.value, details=detail)
    session.flush()
    return True


def discover_source_orphans(
    session: Session, *, artifact_store: LocalArtifactStore, actor_id: str,
    now: datetime | None = None,
) -> int:
    """Register at most 100 old orphan receipts after at most 1000 checks.

    Any live database Artifact row, including another workspace's reference or
    a due row still awaiting retention, protects its physical content. Historical
    tombstones stay immutable but do not protect rematerialized rollback debris.
    A nonblocking
    digest lock shares the registration/retention lock namespace. Initial writes
    which have not yet acquired that lock are protected by the age threshold;
    registration re-materializes bytes while holding the same lock if needed.
    """
    actor = validate_opaque_identifier(actor_id, label="source maintenance actor")
    timestamp = now or datetime.now(UTC)
    if timestamp.tzinfo is None or timestamp.utcoffset() is None:
        raise ValueError("SOURCE_CLEANUP_TIMESTAMP_INVALID")
    cutoff = (timestamp - SOURCE_ORPHAN_MIN_AGE).timestamp()
    root = artifact_store.root
    discovered = 0
    # Take the default-workspace lock before digest locks, matching creation's
    # lock ordering even after the very first upload transaction rolls back.
    workspace = ensure_default_workspace(session)
    for _ in range(MAX_ORPHAN_CHECKS):
        candidate = _next_entry(root)
        if candidate is None:
            break
        kind, path = candidate
        digest = path.name
        if _STAGING_NAME.fullmatch(digest):
            discovered += int(_discover_stage(session, root=root, path=path, actor=actor,
                                              workspace_id=workspace.id, cutoff=cutoff))
            if discovered >= MAX_ORPHAN_DISCOVERIES:
                break
            continue
        if (not _DIGEST.fullmatch(digest) or path.parent.name != digest[:2]
                or path.parent.parent != root / kind):
            continue
        before = _regular_path(root, path, directory=False)
        if (before is None or before.st_mtime >= cutoff
                or before.st_size > MAX_SOURCE_DOCUMENT_BYTES):
            continue
        lock_key = artifact_content_lock_key(kind=kind, sha256=digest)
        if not session.scalar(select(func.pg_try_advisory_xact_lock(lock_key))):
            continue
        if session.scalar(select(Artifact.id).where(
            Artifact.kind == kind, Artifact.sha256 == digest, Artifact.content_deleted_at.is_(None),
        ).limit(1)) is not None:
            continue
        current = _regular_path(root, path, directory=False)
        if current is None or current.st_mtime >= cutoff or current.st_size > MAX_SOURCE_DOCUMENT_BYTES:
            continue
        uri = f"artifact://{kind}/{digest[:2]}/{digest}"
        try:
            content = artifact_store.read_bytes(
                uri, expected_sha256=digest, max_bytes=MAX_SOURCE_DOCUMENT_BYTES,
            )
        except (ArtifactIntegrityError, OSError):
            continue
        after = _regular_path(root, path, directory=False)
        if after is None or (
            current.st_dev, current.st_ino, current.st_size, current.st_mtime_ns
        ) != (after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns):
            continue
        receipt = Artifact(
            id=uuid.uuid4(), workspace_id=workspace.id, kind=kind, storage_uri=uri,
            sha256=digest, size_bytes=len(content), mime_type="application/json",
            content_expires_at=timestamp - timedelta(seconds=1),
        )
        session.add(receipt)
        session.flush()
        append_audit(
            session, workspace_id=workspace.id, actor_type="SCHEDULER", actor_id=actor,
            action="artifact.orphan_discovered", entity_type="artifact", entity_id=receipt.id,
            details={
                "kind": kind, "sha256": digest, "size_bytes": receipt.size_bytes,
                "reason": "ORPHAN_SOURCE_CONTENT", "source_upload_registered": False,
                "content_expires_at": receipt.content_expires_at.isoformat(),
                "content_last_modified_at": datetime.fromtimestamp(after.st_mtime, UTC).isoformat(),
            },
        )
        discovered += 1
        if discovered >= MAX_ORPHAN_DISCOVERIES:
            break
    session.flush()
    return discovered


def purge_source_staging(
    session: Session, *, artifact_store: LocalArtifactStore, actor_id: str,
    now: datetime | None = None,
) -> int:
    """Delete up to 100 previously discovered temp files, or audit their absence.

    Call only in a NEW transaction after discovery commits. Every deletion is
    recoverable through that durable receipt, including a crash after unlink
    but before this transaction commits. There are no recursive deletes, user
    paths, wildcard deletes, or content stored in the AuditLog.
    """
    actor = validate_opaque_identifier(actor_id, label="source maintenance actor")
    timestamp = now or datetime.now(UTC)
    if timestamp.tzinfo is None or timestamp.utcoffset() is None:
        raise ValueError("SOURCE_CLEANUP_TIMESTAMP_INVALID")
    cutoff = (timestamp - SOURCE_ORPHAN_MIN_AGE).timestamp()
    root = artifact_store.root
    finished = aliased(AuditLog)
    statement = select(AuditLog).where(
        AuditLog.entity_type == "source_stage", AuditLog.action == "source_stage.discovered",
        ~exists(select(finished.id).where(
            finished.entity_type == "source_stage", finished.action == "source_stage.deleted",
            finished.entity_id == AuditLog.entity_id,
        )),
    )
    cursor = _STAGE_CURSORS.get(str(root))
    if cursor:
        statement = statement.where(AuditLog.id > cursor)
    candidates = list(session.scalars(statement.order_by(AuditLog.id).limit(MAX_ORPHAN_CHECKS)))
    if not candidates:
        _STAGE_CURSORS.pop(str(root), None)
        return 0
    deleted = 0
    for receipt in candidates:
        _STAGE_CURSORS[str(root)] = receipt.id
        detail = receipt.details
        if not isinstance(detail, dict):
            continue
        relative, digest = detail.get("relative_path"), _decode_stage_digest(detail.get("sha256_alpha"))
        size, mtime_ns = detail.get("size_bytes"), detail.get("mtime_ns")
        path = _stage_relative_path(root, relative)
        if (path is None or not isinstance(digest, str) or not _DIGEST.fullmatch(digest)
                or type(size) is not int or not 0 <= size <= MAX_SOURCE_DOCUMENT_BYTES
                or type(mtime_ns) is not int or mtime_ns <= 0):
            continue
        if receipt.entity_id != uuid.uuid5(_STAGE_NAMESPACE, f"{relative}\0{digest}\0{mtime_ns}"):
            continue
        if not _stage_lock(session, relative):
            continue
        if session.scalar(select(AuditLog.id).where(
            AuditLog.entity_type == "source_stage", AuditLog.entity_id == receipt.entity_id,
            AuditLog.action == "source_stage.deleted",
        ).limit(1)) is not None:
            continue
        state, current = _stage_file_state(root, path)
        already_missing = state == "missing"
        if not already_missing:
            if state != "present" or current is None or current.st_mtime >= cutoff:
                continue
            checked = _read_stage(root, path)
            if checked is None:
                continue
            current_digest, current = checked
            if current_digest != digest or current.st_size != size or current.st_mtime_ns != mtime_ns:
                continue
            try:
                # Exact, revalidated regular file under one approved source kind.
                path.unlink()
            except FileNotFoundError:
                already_missing = True
            except OSError:
                continue
        state = transition_artifact_content(ArtifactContentState.LIVE, ArtifactContentState.DELETED)
        append_audit(session, workspace_id=receipt.workspace_id, actor_type="SCHEDULER", actor_id=actor,
                     action="source_stage.deleted", entity_type="source_stage", entity_id=receipt.entity_id,
                     before_state=ArtifactContentState.LIVE.value, after_state=state.value, details={
                         "relative_path": relative, "sha256_alpha": _encode_stage_digest(digest), "size_bytes": size,
                         "physical_deleted": not already_missing, "already_missing": already_missing,
                         "reason": "ORPHAN_SOURCE_STAGING",
                     })
        deleted += 1
        if deleted >= MAX_ORPHAN_DISCOVERIES:
            break
    session.flush()
    return deleted
