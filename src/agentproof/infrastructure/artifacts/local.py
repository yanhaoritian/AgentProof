from __future__ import annotations

import hashlib
import os
import tempfile
from dataclasses import dataclass
from pathlib import Path


class ArtifactIntegrityError(RuntimeError):
    pass


@dataclass(frozen=True)
class StoredArtifact:
    kind: str
    storage_uri: str
    sha256: str
    size_bytes: int
    mime_type: str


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
        safe_kind = self._safe_kind(kind)
        digest = hashlib.sha256(content).hexdigest()
        relative = Path(safe_kind) / digest[:2] / digest
        target = (self.root / relative).resolve()
        self._assert_within_root(target)
        target.parent.mkdir(parents=True, exist_ok=True)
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
            finally:
                if os.path.exists(temporary_name):
                    os.unlink(temporary_name)
        return StoredArtifact(
            kind=safe_kind,
            storage_uri=f"artifact://{relative.as_posix()}",
            sha256=digest,
            size_bytes=len(content),
            mime_type=mime_type,
        )

    def read_bytes(
        self,
        storage_uri: str,
        *,
        expected_sha256: str,
        max_bytes: int | None = None,
    ) -> bytes:
        if not storage_uri.startswith("artifact://"):
            raise ArtifactIntegrityError("unsupported artifact URI")
        if max_bytes is not None and max_bytes < 0:
            raise ValueError("max_bytes must be nonnegative")
        relative = Path(storage_uri.removeprefix("artifact://"))
        target = (self.root / relative).resolve()
        self._assert_within_root(target)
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

    def _assert_within_root(self, target: Path) -> None:
        if target != self.root and self.root not in target.parents:
            raise ArtifactIntegrityError("artifact path escapes configured root")

    @staticmethod
    def _safe_kind(kind: str) -> str:
        if not kind or any(character not in "abcdefghijklmnopqrstuvwxyz0123456789_-" for character in kind):
            raise ValueError("artifact kind must use lowercase letters, digits, underscore or hyphen")
        return kind
