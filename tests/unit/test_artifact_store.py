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


def test_local_artifact_store_safely_deletes_verified_content_once(tmp_path) -> None:
    store = LocalArtifactStore(tmp_path)
    stored = store.put_bytes(
        kind="retention",
        content=b"synthetic retention content",
        mime_type="application/octet-stream",
    )

    assert store.delete_content(
        stored.storage_uri,
        expected_sha256=stored.sha256,
    ) is True
    assert store.delete_content(
        stored.storage_uri,
        expected_sha256=stored.sha256,
    ) is False
    with pytest.raises(FileNotFoundError):
        store.read_bytes(stored.storage_uri, expected_sha256=stored.sha256)


def test_local_artifact_store_rematerializes_verified_registration_content(
    tmp_path,
) -> None:
    store = LocalArtifactStore(tmp_path)
    stored = store.put_bytes(
        kind="retention",
        content=b"registration race recovery bytes",
        mime_type="application/octet-stream",
    )
    assert stored.materialized is True
    assert store.delete_content(
        stored.storage_uri,
        expected_sha256=stored.sha256,
    ) is True

    assert store.ensure_present(stored) is True
    assert store.ensure_present(stored) is False
    assert store.read_bytes(
        stored.storage_uri,
        expected_sha256=stored.sha256,
    ) == b"registration race recovery bytes"


def test_local_artifact_store_delete_rejects_uri_digest_mismatch(tmp_path) -> None:
    store = LocalArtifactStore(tmp_path)
    stored = store.put_text(kind="retention", text="keep this content")

    with pytest.raises(ArtifactIntegrityError, match="content-addressed"):
        store.delete_content(
            stored.storage_uri,
            expected_sha256="f" * 64,
        )

    assert store.read_text(
        stored.storage_uri,
        expected_sha256=stored.sha256,
    ) == "keep this content"


def test_local_artifact_store_delete_refuses_tampered_content(tmp_path) -> None:
    store = LocalArtifactStore(tmp_path)
    stored = store.put_text(kind="retention", text="original synthetic content")
    relative = stored.storage_uri.removeprefix("artifact://")
    (store.root / relative).write_text("tampered synthetic content", encoding="utf-8")

    with pytest.raises(ArtifactIntegrityError, match="before deletion"):
        store.delete_content(
            stored.storage_uri,
            expected_sha256=stored.sha256,
        )

    assert (store.root / relative).is_file()
