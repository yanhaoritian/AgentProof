from __future__ import annotations

import hashlib
import os
import re
import tempfile
from dataclasses import dataclass, field
from hmac import compare_digest
from pathlib import Path, PurePosixPath


class ArtifactIntegrityError(RuntimeError):
    pass


@dataclass(frozen=True)
class StoredArtifact:
    kind: str
    storage_uri: str
    sha256: str
    size_bytes: int
    mime_type: str
    content_bytes: bytes = field(repr=False, compare=False)
    materialized: bool = field(repr=False, compare=False)


class LocalArtifactStore:
    """Content-addressed local artifact storage used by P0.

    Files are immutable: an existing digest path is never overwritten with
    different bytes. Database records retain the digest and URI.
    """

    def __init__(self, root: Path) -> None:
        self.root = root.resolve()
        self.root.mkdir(parents=True, exist_ok=True)

    def put_text(
        self, *, kind: str, text: str, mime_type: str = "text/plain; charset=utf-8"
    ) -> StoredArtifact:
        return self.put_bytes(kind=kind, content=text.encode("utf-8"), mime_type=mime_type)

    def put_bytes(self, *, kind: str, content: bytes, mime_type: str) -> StoredArtifact:
        stored, _ = self._put_bytes(kind=kind, content=content, mime_type=mime_type)
        return stored

    def ensure_present(self, stored: StoredArtifact) -> bool:
        """Validate and materialize ``stored`` bytes, returning whether written.

        Registration calls this while holding the matching PostgreSQL advisory
        transaction lock.  It closes the gap where retention could unlink a
        digest after the caller's initial ``put_bytes`` and before the database
        registration became visible.
        """

        if hashlib.sha256(stored.content_bytes).hexdigest() != stored.sha256:
            raise ArtifactIntegrityError("stored artifact content digest mismatch")
        if len(stored.content_bytes) != stored.size_bytes:
            raise ArtifactIntegrityError("stored artifact content size mismatch")
        materialized, wrote = self._put_bytes(
            kind=stored.kind,
            content=stored.content_bytes,
            mime_type=stored.mime_type,
        )
        if (
            materialized.storage_uri != stored.storage_uri
            or materialized.sha256 != stored.sha256
            or materialized.size_bytes != stored.size_bytes
            or materialized.mime_type != stored.mime_type
        ):
            raise ArtifactIntegrityError("stored artifact metadata is inconsistent")
        return wrote

    def _put_bytes(
        self,
        *,
        kind: str,
        content: bytes,
        mime_type: str,
    ) -> tuple[StoredArtifact, bool]:
        safe_kind = self._safe_kind(kind)
        digest = hashlib.sha256(content).hexdigest()
        relative = Path(safe_kind) / digest[:2] / digest
        target = (self.root / relative).resolve()
        self._assert_within_root(target)
        target.parent.mkdir(parents=True, exist_ok=True)
        wrote = False
        if target.exists():
            existing = target.read_bytes()
            if hashlib.sha256(existing).hexdigest() != digest:
                raise ArtifactIntegrityError("existing content-addressed artifact has wrong digest")
        else:
            descriptor, temporary_name = tempfile.mkstemp(prefix=".artifact-", dir=target.parent)
            try:
                with os.fdopen(descriptor, "wb") as handle:
                    handle.write(content)
                    handle.flush()
                    os.fsync(handle.fileno())
                os.replace(temporary_name, target)
                wrote = True
            finally:
                if os.path.exists(temporary_name):
                    os.unlink(temporary_name)
        return (
            StoredArtifact(
                kind=safe_kind,
                storage_uri=f"artifact://{relative.as_posix()}",
                sha256=digest,
                size_bytes=len(content),
                mime_type=mime_type,
                content_bytes=content,
                materialized=wrote,
            ),
            wrote,
        )

    def read_bytes(
        self,
        storage_uri: str,
        *,
        expected_sha256: str,
        max_bytes: int | None = None,
    ) -> bytes:
        if max_bytes is not None and max_bytes < 0:
            raise ValueError("max_bytes must be nonnegative")
        target = self._target_for_uri(
            storage_uri,
            expected_sha256=expected_sha256,
        )
        if max_bytes is None:
            content = target.read_bytes()
        else:
            with target.open("rb") as handle:
                content = handle.read(max_bytes + 1)
            if len(content) > max_bytes:
                raise ArtifactIntegrityError("artifact exceeds the configured read limit")
        actual = hashlib.sha256(content).hexdigest()
        if actual != expected_sha256:
            raise ArtifactIntegrityError("artifact digest mismatch")
        return content

    def read_text(self, storage_uri: str, *, expected_sha256: str) -> str:
        return self.read_bytes(storage_uri, expected_sha256=expected_sha256).decode("utf-8")

    def delete_content(self, storage_uri: str, *, expected_sha256: str) -> bool:
        """Delete one verified content-addressed file, returning false if absent.

        The URI must encode the same digest supplied by the database tombstone
        operation.  Existing content is hashed before unlinking, so a malformed
        row or tampered volume cannot make retention delete an unrelated file.
        Repeated and concurrent deletion attempts are harmless.
        """

        target = self._target_for_uri(
            storage_uri,
            expected_sha256=expected_sha256,
        )
        try:
            if not target.is_file():
                if target.exists():
                    raise ArtifactIntegrityError("artifact content path is not a file")
                return False
            digest = hashlib.sha256()
            with target.open("rb") as handle:
                while chunk := handle.read(1024 * 1024):
                    digest.update(chunk)
            if not compare_digest(digest.hexdigest(), expected_sha256):
                raise ArtifactIntegrityError("artifact digest mismatch before deletion")
            target.unlink()
        except FileNotFoundError:
            return False

        self._prune_empty_parents(target.parent)
        return True

    def _target_for_uri(self, storage_uri: str, *, expected_sha256: str) -> Path:
        if not isinstance(storage_uri, str) or not storage_uri.startswith("artifact://"):
            raise ArtifactIntegrityError("unsupported artifact URI")
        if not re.fullmatch(r"[0-9a-f]{64}", expected_sha256):
            raise ArtifactIntegrityError("expected artifact digest is invalid")
        relative_text = storage_uri.removeprefix("artifact://")
        if "\\" in relative_text:
            raise ArtifactIntegrityError("artifact URI path is invalid")
        relative = PurePosixPath(relative_text)
        parts = relative.parts
        if (
            len(parts) != 3
            or relative.as_posix() != relative_text
            or parts[1] != expected_sha256[:2]
            or parts[2] != expected_sha256
        ):
            raise ArtifactIntegrityError("artifact URI is not content-addressed")
        try:
            self._safe_kind(parts[0])
        except ValueError:
            raise ArtifactIntegrityError("artifact URI kind is invalid") from None

        lexical_target = self.root.joinpath(*parts)
        cursor = self.root
        for part in parts:
            cursor /= part
            if cursor.is_symlink():
                raise ArtifactIntegrityError("artifact URI traverses a symbolic link")
        target = lexical_target.resolve()
        self._assert_within_root(target)
        return target

    def _prune_empty_parents(self, parent: Path) -> None:
        cursor = parent
        while cursor != self.root and self.root in cursor.parents:
            try:
                cursor.rmdir()
            except OSError:
                break
            cursor = cursor.parent

    def _assert_within_root(self, target: Path) -> None:
        if target != self.root and self.root not in target.parents:
            raise ArtifactIntegrityError("artifact path escapes configured root")

    @staticmethod
    def _safe_kind(kind: str) -> str:
        if not kind or any(
            character not in "abcdefghijklmnopqrstuvwxyz0123456789_-"
            for character in kind
        ):
            raise ValueError(
                "artifact kind must use lowercase letters, digits, underscore or hyphen"
            )
        return kind
