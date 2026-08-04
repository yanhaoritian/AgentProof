import hashlib

import pytest

from agentproof.infrastructure.artifacts.local import ArtifactIntegrityError, LocalArtifactStore


def test_local_artifact_store_is_content_addressed_and_verifies_hash(tmp_path) -> None:
    store = LocalArtifactStore(tmp_path)

    first = store.put_text(kind="spec", text="虚构 PRD")
    replay = store.put_text(kind="spec", text="虚构 PRD")

    assert replay == first
    assert first.sha256 == hashlib.sha256("虚构 PRD".encode()).hexdigest()
    assert store.read_text(first.storage_uri, expected_sha256=first.sha256) == "虚构 PRD"


def test_local_artifact_store_rejects_path_escape(tmp_path) -> None:
    store = LocalArtifactStore(tmp_path)

    with pytest.raises(ArtifactIntegrityError):
        store.read_bytes("artifact://../../outside", expected_sha256="0" * 64)


def test_local_artifact_store_rejects_unsafe_kind(tmp_path) -> None:
    store = LocalArtifactStore(tmp_path)

    with pytest.raises(ValueError):
        store.put_text(kind="../spec", text="x")


def test_local_artifact_store_enforces_a_bounded_read(tmp_path) -> None:
    store = LocalArtifactStore(tmp_path)
    stored = store.put_bytes(
        kind="bounded",
        content=b"0123456789",
        mime_type="application/octet-stream",
    )

    with pytest.raises(ArtifactIntegrityError, match="read limit"):
        store.read_bytes(
            stored.storage_uri,
            expected_sha256=stored.sha256,
            max_bytes=5,
        )
    assert (
        store.read_bytes(
            stored.storage_uri,
            expected_sha256=stored.sha256,
            max_bytes=10,
        )
        == b"0123456789"
    )
