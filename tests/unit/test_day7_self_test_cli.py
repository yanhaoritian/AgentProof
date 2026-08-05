from __future__ import annotations

import json
from pathlib import Path

import pytest
from pydantic import ValidationError

from agentproof import day7_self_test
from agentproof.day7_self_test import (
    EvaluatorSelfTestEvidenceError,
    persist_evaluator_self_test_bundle,
    verify_evaluator_self_test_bundle,
)
from agentproof.services.evaluator_self_test import EvaluatorSelfTestContractError
from agentproof.services.evaluator_self_test_runner import (
    CodeShaSource,
    EvaluatorSelfTestRun,
    resolve_code_sha,
    resolve_image_digest,
    run_evaluator_self_test_sync,
)


CODE_SHA = "b" * 40
IMAGE_DIGEST = f"sha256:{'1' * 64}"
OTHER_IMAGE_DIGEST = f"sha256:{'2' * 64}"


@pytest.fixture(scope="module")
def self_test_result() -> EvaluatorSelfTestRun:
    return run_evaluator_self_test_sync(
        code_sha=CODE_SHA,
        image_digest=IMAGE_DIGEST,
    )


def test_cli_writes_and_replays_a_verified_immutable_bundle(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    self_test_result: EvaluatorSelfTestRun,
) -> None:
    monkeypatch.setattr(
        day7_self_test,
        "run_evaluator_self_test_sync",
        lambda **_: self_test_result,
    )
    output_root = tmp_path / "evidence"
    arguments = [
        "--output-root",
        str(output_root),
        "--generation-id",
        "unit-self-test-001",
        "--code-sha",
        CODE_SHA,
        "--image-digest",
        IMAGE_DIGEST,
    ]

    assert day7_self_test.main(arguments) == 0
    stdout = json.loads(capsys.readouterr().out)
    bundle_root = Path(stdout["bundle_root"])
    verified = verify_evaluator_self_test_bundle(
        bundle_root,
        output_root=output_root,
    )
    before = {
        path.name: (path.read_bytes(), path.stat().st_mtime_ns)
        for path in bundle_root.iterdir()
    }

    assert day7_self_test.main(arguments) == 0
    replay_stdout = json.loads(capsys.readouterr().out)
    after = {
        path.name: (path.read_bytes(), path.stat().st_mtime_ns)
        for path in bundle_root.iterdir()
    }

    assert stdout == replay_stdout
    assert before == after
    assert stdout["mode"] == "IMMUTABLE_BUNDLE"
    assert stdout["output"] == str(verified.evidence_path)
    assert stdout["manifest"] == str(verified.manifest_path)
    assert stdout["agentproof_image_digest"] == IMAGE_DIGEST
    manifest = json.loads(verified.manifest_path.read_text(encoding="utf-8"))[
        "manifest"
    ]
    assert manifest["agentproof_image_digest"] == IMAGE_DIGEST
    assert manifest["code_sha"] == CODE_SHA
    assert manifest["source_tree_sha256"] == self_test_result.source_tree_sha256
    assert (
        manifest["fixture_manifest_hash"]
        == self_test_result.fixture_manifest_hash
    )


def test_tampered_bundle_fails_closed_without_being_repaired(
    tmp_path: Path,
    self_test_result: EvaluatorSelfTestRun,
) -> None:
    output_root = tmp_path / "evidence"
    issued = persist_evaluator_self_test_bundle(
        output_root=output_root,
        generation_id="tamper-test",
        result=self_test_result,
    )
    issued.evidence_path.write_bytes(b"tampered\n")

    with pytest.raises(
        EvaluatorSelfTestEvidenceError,
        match="checksum verification failed",
    ):
        verify_evaluator_self_test_bundle(
            issued.bundle_root,
            output_root=output_root,
        )
    with pytest.raises(
        EvaluatorSelfTestEvidenceError,
        match="checksum verification failed",
    ):
        persist_evaluator_self_test_bundle(
            output_root=output_root,
            generation_id="tamper-test",
            result=self_test_result,
        )

    assert issued.evidence_path.read_bytes() == b"tampered\n"


def test_generation_cannot_be_rebound_to_different_evidence(
    tmp_path: Path,
    self_test_result: EvaluatorSelfTestRun,
) -> None:
    output_root = tmp_path / "evidence"
    persist_evaluator_self_test_bundle(
        output_root=output_root,
        generation_id="single-issuance",
        result=self_test_result,
    )
    different_result = self_test_result.model_copy(
        update={"agentproof_image_digest": OTHER_IMAGE_DIGEST}
    )

    with pytest.raises(
        EvaluatorSelfTestEvidenceError,
        match="already bound to different evidence",
    ):
        persist_evaluator_self_test_bundle(
            output_root=output_root,
            generation_id="single-issuance",
            result=different_result,
        )


@pytest.mark.parametrize(
    "generation_id",
    ["../escape", "nested/path", ".", "..", "trailing."],
)
def test_generation_id_rejects_path_escape(
    generation_id: str,
    tmp_path: Path,
    self_test_result: EvaluatorSelfTestRun,
) -> None:
    output_root = tmp_path / "evidence"

    with pytest.raises(EvaluatorSelfTestEvidenceError, match="generation ID"):
        persist_evaluator_self_test_bundle(
            output_root=output_root,
            generation_id=generation_id,
            result=self_test_result,
        )

    assert not (tmp_path / "escape").exists()


def test_output_root_rejects_symlink_or_reparse_point(
    tmp_path: Path,
    self_test_result: EvaluatorSelfTestRun,
) -> None:
    outside = tmp_path / "outside"
    outside.mkdir()
    linked_root = tmp_path / "linked-evidence"
    try:
        linked_root.symlink_to(outside, target_is_directory=True)
    except OSError as exc:
        pytest.skip(f"directory symlinks are unavailable: {exc}")

    with pytest.raises(
        EvaluatorSelfTestEvidenceError,
        match="symlink or reparse point",
    ):
        persist_evaluator_self_test_bundle(
            output_root=linked_root,
            generation_id="linked-root",
            result=self_test_result,
        )

    assert list(outside.iterdir()) == []


@pytest.mark.parametrize(
    "invalid",
    [
        f"sha256:{'0' * 64}",
        f"sha256:{'A' * 64}",
        f"sha256:{'1' * 63}",
        f"sha256:{'1' * 64} ",
        "not-an-image-id",
    ],
)
def test_image_digest_resolution_rejects_noncanonical_or_placeholder_values(
    monkeypatch: pytest.MonkeyPatch,
    invalid: str,
) -> None:
    monkeypatch.delenv("AGENTPROOF_IMAGE_DIGEST", raising=False)

    with pytest.raises(EvaluatorSelfTestContractError):
        resolve_image_digest(invalid)


def test_image_digest_is_required_and_must_match_environment(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("AGENTPROOF_IMAGE_DIGEST", raising=False)
    with pytest.raises(EvaluatorSelfTestContractError):
        resolve_image_digest()

    monkeypatch.setenv("AGENTPROOF_IMAGE_DIGEST", IMAGE_DIGEST)
    assert resolve_image_digest() == IMAGE_DIGEST
    assert resolve_image_digest(IMAGE_DIGEST) == IMAGE_DIGEST
    with pytest.raises(EvaluatorSelfTestContractError, match="does not match"):
        resolve_image_digest(OTHER_IMAGE_DIGEST)


@pytest.mark.parametrize(
    ("field", "invalid"),
    [
        ("agentproof_image_digest", f"sha256:{'0' * 64}"),
        ("agentproof_image_digest", f"sha256:{'A' * 64}"),
        ("agentproof_image_digest", f"sha256:{'1' * 64} "),
        ("fixture_manifest_hash", f"{'a' * 64} "),
        ("source_tree_sha256", f"{'a' * 64} "),
        ("code_sha", f"{'a' * 40} "),
    ],
)
def test_evidence_schema_rejects_noncanonical_provenance(
    field: str,
    invalid: str,
    self_test_result: EvaluatorSelfTestRun,
) -> None:
    payload = self_test_result.model_dump(mode="json")
    payload[field] = invalid

    with pytest.raises(ValidationError):
        EvaluatorSelfTestRun.model_validate(payload)


def test_source_tree_revision_must_equal_source_tree_hash(
    self_test_result: EvaluatorSelfTestRun,
) -> None:
    payload = self_test_result.model_dump(mode="json")
    payload["code_sha_source"] = CodeShaSource.SOURCE_TREE
    payload["code_sha"] = "e" * 64

    with pytest.raises(ValidationError, match="source-tree code SHA"):
        EvaluatorSelfTestRun.model_validate(payload)


def test_code_sha_resolution_ignores_declared_development_placeholder(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.setenv("AGENTPROOF_CODE_SHA", "unversioned-development")

    code_sha, source = resolve_code_sha(
        repository_root=tmp_path,
        tree_sha256="c" * 64,
    )

    assert code_sha == "c" * 64
    assert source is CodeShaSource.SOURCE_TREE


@pytest.mark.parametrize(
    "invalid",
    ["not-a-code-sha", f"{'a' * 40} ", "A" * 40],
)
def test_code_sha_resolution_rejects_invalid_explicit_revision(
    invalid: str,
    tmp_path: Path,
) -> None:
    with pytest.raises(EvaluatorSelfTestContractError, match="ARGUMENT code SHA"):
        resolve_code_sha(
            invalid,
            repository_root=tmp_path,
            tree_sha256="c" * 64,
        )
