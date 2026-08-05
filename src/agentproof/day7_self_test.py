"""CLI and immutable export bundle for bundled evaluator self-test evidence."""

from __future__ import annotations

import argparse
import hashlib
import hmac
import json
import re
import stat
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Sequence

from agentproof.services.evaluator_self_test import EvaluatorSelfTestContractError
from agentproof.services.evaluator_self_test_runner import (
    EvaluatorSelfTestRun,
    run_evaluator_self_test_sync,
)


SELF_TEST_EXPORT_MANIFEST_SCHEMA = (
    "agentproof.evaluator-self-test-export-manifest.v1"
)
SELF_TEST_EVIDENCE_FILENAME = "evaluator-self-test.json"
SELF_TEST_MANIFEST_FILENAME = "manifest.json"
_SAFE_GENERATION_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
_SHA256 = re.compile(r"^[0-9a-f]{64}$")
_MAX_MANIFEST_BYTES = 64 * 1024
_MAX_EVIDENCE_BYTES = 16 * 1024 * 1024


class EvaluatorSelfTestEvidenceError(ValueError):
    """Raised when immutable self-test evidence cannot be safely issued or read."""


@dataclass(frozen=True, slots=True)
class EvaluatorSelfTestBundle:
    generation_id: str
    manifest_sha256: str
    evidence_sha256: str
    bundle_root: Path
    evidence_path: Path
    manifest_path: Path
    result: EvaluatorSelfTestRun


def _json_bytes(value: object) -> bytes:
    return (
        json.dumps(value, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
    ).encode("utf-8")


def _canonical_sha256(value: object) -> str:
    encoded = json.dumps(
        value,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _generation_directory_name(value: str) -> str:
    if (
        type(value) is not str
        or _SAFE_GENERATION_ID.fullmatch(value) is None
        or value in {".", ".."}
        or value.endswith(".")
    ):
        raise EvaluatorSelfTestEvidenceError(
            "self-test generation ID must be a safe filesystem component using "
            "letters, digits, dot, underscore, or hyphen"
        )
    return value


def _is_link_or_reparse_point(path: Path) -> bool:
    try:
        metadata = path.lstat()
    except FileNotFoundError:
        return False
    except OSError as exc:
        raise EvaluatorSelfTestEvidenceError(
            "self-test evidence path metadata could not be inspected"
        ) from exc
    if stat.S_ISLNK(metadata.st_mode):
        return True
    reparse_flag = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0)
    attributes = getattr(metadata, "st_file_attributes", 0)
    if reparse_flag and attributes & reparse_flag:
        return True
    is_junction = getattr(path, "is_junction", None)
    return bool(callable(is_junction) and is_junction())


def _reject_reparse_components(path: Path, *, label: str) -> None:
    absolute = path.absolute()
    parts = absolute.parts
    if not parts:
        raise EvaluatorSelfTestEvidenceError(f"self-test {label} path is empty")
    current = Path(parts[0])
    for component in parts[1:]:
        current /= component
        if _is_link_or_reparse_point(current):
            raise EvaluatorSelfTestEvidenceError(
                f"self-test {label} must not contain a symlink or reparse point"
            )


def _prepare_output_root(output_root: Path) -> Path:
    unresolved = output_root.absolute()
    _reject_reparse_components(unresolved, label="output root")
    try:
        unresolved.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise EvaluatorSelfTestEvidenceError(
            "self-test output root could not be created"
        ) from exc
    _reject_reparse_components(unresolved, label="output root")
    if not unresolved.is_dir():
        raise EvaluatorSelfTestEvidenceError(
            "self-test output root must be a regular directory"
        )
    return unresolved.resolve(strict=True)


def _require_safe_directory(
    path: Path,
    *,
    output_root: Path,
    label: str,
) -> Path:
    unresolved = path.absolute()
    _reject_reparse_components(unresolved, label=label)
    if not unresolved.is_dir():
        raise EvaluatorSelfTestEvidenceError(
            f"self-test {label} must be a regular directory"
        )
    resolved = unresolved.resolve(strict=True)
    if not resolved.is_relative_to(output_root):
        raise EvaluatorSelfTestEvidenceError(
            f"self-test {label} escapes the configured output root"
        )
    return resolved


def _read_regular_file(path: Path, *, label: str, maximum: int) -> bytes:
    if _is_link_or_reparse_point(path) or not path.is_file():
        raise EvaluatorSelfTestEvidenceError(
            f"self-test {label} is missing or is not a regular file"
        )
    try:
        size = path.stat().st_size
        if size < 0 or size > maximum:
            raise EvaluatorSelfTestEvidenceError(
                f"self-test {label} exceeds its size limit"
            )
        return path.read_bytes()
    except EvaluatorSelfTestEvidenceError:
        raise
    except OSError as exc:
        raise EvaluatorSelfTestEvidenceError(
            f"self-test {label} could not be read"
        ) from exc


def verify_evaluator_self_test_bundle(
    bundle_root: Path,
    *,
    output_root: Path,
) -> EvaluatorSelfTestBundle:
    """Fail closed unless one self-test bundle is complete and content-addressed."""

    trusted_root = _prepare_output_root(output_root)
    unresolved_bundle = bundle_root.absolute()
    bundle = _require_safe_directory(
        unresolved_bundle,
        output_root=trusted_root,
        label="bundle directory",
    )
    generation = _require_safe_directory(
        unresolved_bundle.parent,
        output_root=trusted_root,
        label="generation directory",
    )
    if generation.parent != trusted_root or bundle.parent != generation:
        raise EvaluatorSelfTestEvidenceError(
            "self-test bundle must be directly nested under its generation"
        )
    generation_id = _generation_directory_name(generation.name)
    if _SHA256.fullmatch(bundle.name) is None:
        raise EvaluatorSelfTestEvidenceError(
            "self-test bundle directory is not a manifest SHA-256"
        )

    actual_names: set[str] = set()
    try:
        for item in bundle.iterdir():
            if _is_link_or_reparse_point(item) or not item.is_file():
                raise EvaluatorSelfTestEvidenceError(
                    "self-test bundle contains an unexpected non-regular entry"
                )
            actual_names.add(item.name)
    except EvaluatorSelfTestEvidenceError:
        raise
    except OSError as exc:
        raise EvaluatorSelfTestEvidenceError(
            "self-test bundle could not be enumerated"
        ) from exc
    if actual_names != {SELF_TEST_EVIDENCE_FILENAME, SELF_TEST_MANIFEST_FILENAME}:
        raise EvaluatorSelfTestEvidenceError(
            "self-test bundle contains missing or unlisted files"
        )

    manifest_path = bundle / SELF_TEST_MANIFEST_FILENAME
    manifest_bytes = _read_regular_file(
        manifest_path,
        label="manifest",
        maximum=_MAX_MANIFEST_BYTES,
    )
    try:
        manifest_document = json.loads(manifest_bytes.decode("utf-8"))
    except (UnicodeError, json.JSONDecodeError) as exc:
        raise EvaluatorSelfTestEvidenceError(
            "self-test manifest is not valid UTF-8 JSON"
        ) from exc
    if (
        not isinstance(manifest_document, dict)
        or set(manifest_document) != {"manifest", "manifest_sha256", "files"}
    ):
        raise EvaluatorSelfTestEvidenceError(
            "self-test manifest document has an invalid contract"
        )
    if not hmac.compare_digest(manifest_bytes, _json_bytes(manifest_document)):
        raise EvaluatorSelfTestEvidenceError(
            "self-test manifest bytes are not in canonical export form"
        )
    manifest = manifest_document.get("manifest")
    manifest_sha256 = manifest_document.get("manifest_sha256")
    files = manifest_document.get("files")
    expected_manifest_fields = {
        "schema_version",
        "generation_id",
        "evidence_schema_version",
        "evidence_sha256",
        "fixture_manifest_hash",
        "code_sha",
        "source_tree_sha256",
        "agentproof_image_digest",
    }
    if (
        not isinstance(manifest, dict)
        or set(manifest) != expected_manifest_fields
        or manifest.get("schema_version") != SELF_TEST_EXPORT_MANIFEST_SCHEMA
        or manifest.get("generation_id") != generation_id
        or type(manifest_sha256) is not str
        or _SHA256.fullmatch(manifest_sha256) is None
        or manifest_sha256 != bundle.name
        or not isinstance(files, dict)
        or set(files) != {SELF_TEST_EVIDENCE_FILENAME}
    ):
        raise EvaluatorSelfTestEvidenceError(
            "self-test export manifest has an invalid contract"
        )
    if not hmac.compare_digest(_canonical_sha256(manifest), manifest_sha256):
        raise EvaluatorSelfTestEvidenceError(
            "self-test manifest checksum does not match its content"
        )

    evidence_metadata = files.get(SELF_TEST_EVIDENCE_FILENAME)
    if not isinstance(evidence_metadata, dict) or set(evidence_metadata) != {
        "sha256",
        "size_bytes",
    }:
        raise EvaluatorSelfTestEvidenceError(
            "self-test evidence file metadata is invalid"
        )
    expected_evidence_sha256 = evidence_metadata.get("sha256")
    expected_size = evidence_metadata.get("size_bytes")
    if (
        type(expected_evidence_sha256) is not str
        or _SHA256.fullmatch(expected_evidence_sha256) is None
        or isinstance(expected_size, bool)
        or not isinstance(expected_size, int)
        or expected_size < 0
        or expected_size > _MAX_EVIDENCE_BYTES
        or manifest.get("evidence_sha256") != expected_evidence_sha256
    ):
        raise EvaluatorSelfTestEvidenceError(
            "self-test evidence checksum metadata is invalid"
        )

    evidence_path = bundle / SELF_TEST_EVIDENCE_FILENAME
    evidence_bytes = _read_regular_file(
        evidence_path,
        label="evidence payload",
        maximum=_MAX_EVIDENCE_BYTES,
    )
    evidence_sha256 = hashlib.sha256(evidence_bytes).hexdigest()
    if len(evidence_bytes) != expected_size or not hmac.compare_digest(
        evidence_sha256,
        expected_evidence_sha256,
    ):
        raise EvaluatorSelfTestEvidenceError(
            "self-test evidence checksum verification failed"
        )
    try:
        payload = json.loads(evidence_bytes.decode("utf-8"))
        result = EvaluatorSelfTestRun.model_validate(payload)
    except (UnicodeError, json.JSONDecodeError, ValueError) as exc:
        raise EvaluatorSelfTestEvidenceError(
            "self-test evidence payload does not satisfy its schema"
        ) from exc
    if (
        manifest.get("evidence_schema_version") != result.schema_version
        or manifest.get("fixture_manifest_hash") != result.fixture_manifest_hash
        or manifest.get("code_sha") != result.code_sha
        or manifest.get("source_tree_sha256") != result.source_tree_sha256
        or manifest.get("agentproof_image_digest")
        != result.agentproof_image_digest
    ):
        raise EvaluatorSelfTestEvidenceError(
            "self-test evidence provenance does not match its manifest"
        )
    return EvaluatorSelfTestBundle(
        generation_id=generation_id,
        manifest_sha256=manifest_sha256,
        evidence_sha256=evidence_sha256,
        bundle_root=bundle,
        evidence_path=evidence_path,
        manifest_path=manifest_path,
        result=result,
    )


def persist_evaluator_self_test_bundle(
    *,
    output_root: Path,
    generation_id: str,
    result: EvaluatorSelfTestRun,
) -> EvaluatorSelfTestBundle:
    """Issue once, or verify an exact replay without modifying existing bytes."""

    generation_name = _generation_directory_name(generation_id)
    validated_result = EvaluatorSelfTestRun.model_validate(
        result.model_dump(mode="json")
    )
    evidence_bytes = _json_bytes(validated_result.model_dump(mode="json"))
    evidence_sha256 = hashlib.sha256(evidence_bytes).hexdigest()
    manifest = {
        "schema_version": SELF_TEST_EXPORT_MANIFEST_SCHEMA,
        "generation_id": generation_name,
        "evidence_schema_version": validated_result.schema_version,
        "evidence_sha256": evidence_sha256,
        "fixture_manifest_hash": validated_result.fixture_manifest_hash,
        "code_sha": validated_result.code_sha,
        "source_tree_sha256": validated_result.source_tree_sha256,
        "agentproof_image_digest": validated_result.agentproof_image_digest,
    }
    manifest_sha256 = _canonical_sha256(manifest)
    manifest_document = {
        "manifest": manifest,
        "manifest_sha256": manifest_sha256,
        "files": {
            SELF_TEST_EVIDENCE_FILENAME: {
                "sha256": evidence_sha256,
                "size_bytes": len(evidence_bytes),
            }
        },
    }
    manifest_bytes = _json_bytes(manifest_document)

    trusted_root = _prepare_output_root(output_root)
    generation_path = trusted_root / generation_name
    if _is_link_or_reparse_point(generation_path):
        raise EvaluatorSelfTestEvidenceError(
            "self-test generation directory must not be a symlink or reparse point"
        )
    try:
        generation_path.mkdir(exist_ok=True)
    except OSError as exc:
        raise EvaluatorSelfTestEvidenceError(
            "self-test generation directory could not be created"
        ) from exc
    generation_root = _require_safe_directory(
        generation_path,
        output_root=trusted_root,
        label="generation directory",
    )
    try:
        generation_entries = list(generation_root.iterdir())
    except OSError as exc:
        raise EvaluatorSelfTestEvidenceError(
            "self-test generation directory could not be enumerated"
        ) from exc
    for entry in generation_entries:
        if _is_link_or_reparse_point(entry):
            raise EvaluatorSelfTestEvidenceError(
                "self-test generation contains a symlink or reparse point"
            )
        if entry.name != manifest_sha256:
            raise EvaluatorSelfTestEvidenceError(
                "self-test generation is already bound to different evidence"
            )

    bundle_path = generation_root / manifest_sha256
    if _is_link_or_reparse_point(bundle_path):
        raise EvaluatorSelfTestEvidenceError(
            "self-test bundle directory must not be a symlink or reparse point"
        )
    if bundle_path.exists():
        existing = verify_evaluator_self_test_bundle(
            bundle_path,
            output_root=trusted_root,
        )
        if existing.result != validated_result:
            raise EvaluatorSelfTestEvidenceError(
                "existing self-test evidence does not match this replay"
            )
        return existing

    try:
        bundle_path.mkdir()
        bundle_root = _require_safe_directory(
            bundle_path,
            output_root=trusted_root,
            label="bundle directory",
        )
        with (bundle_root / SELF_TEST_EVIDENCE_FILENAME).open("xb") as handle:
            handle.write(evidence_bytes)
        with (bundle_root / SELF_TEST_MANIFEST_FILENAME).open("xb") as handle:
            handle.write(manifest_bytes)
    except OSError as exc:
        raise EvaluatorSelfTestEvidenceError(
            "self-test bundle could not be written without overwriting evidence"
        ) from exc
    persisted = verify_evaluator_self_test_bundle(
        bundle_root,
        output_root=trusted_root,
    )
    if persisted.result != validated_result:
        raise EvaluatorSelfTestEvidenceError(
            "persisted self-test evidence differs from the generated result"
        )
    return persisted


def _persist_legacy_output(path: Path, result: EvaluatorSelfTestRun) -> Path:
    """Compatibility-only single-file output; never used by release scripts."""

    output = path.absolute()
    parent = _prepare_output_root(output.parent)
    if output.parent.resolve(strict=True) != parent:
        raise EvaluatorSelfTestEvidenceError(
            "legacy self-test output escapes its parent directory"
        )
    if _is_link_or_reparse_point(output):
        raise EvaluatorSelfTestEvidenceError(
            "legacy self-test output must not be a symlink or reparse point"
        )
    validated = EvaluatorSelfTestRun.model_validate(result.model_dump(mode="json"))
    content = _json_bytes(validated.model_dump(mode="json"))
    if output.exists():
        existing = _read_regular_file(
            output,
            label="legacy evidence payload",
            maximum=_MAX_EVIDENCE_BYTES,
        )
        if not hmac.compare_digest(existing, content):
            raise EvaluatorSelfTestEvidenceError(
                "legacy self-test output already exists with different content"
            )
        return output.resolve(strict=True)
    try:
        with output.open("xb") as handle:
            handle.write(content)
    except OSError as exc:
        raise EvaluatorSelfTestEvidenceError(
            "legacy self-test output could not be written exclusively"
        ) from exc
    if not hmac.compare_digest(output.read_bytes(), content):
        raise EvaluatorSelfTestEvidenceError(
            "legacy self-test output changed during persistence"
        )
    return output.resolve(strict=True)


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Run the isolated bundled evaluator mutation self-test.",
    )
    destinations = parser.add_mutually_exclusive_group(required=True)
    destinations.add_argument(
        "--output-root",
        type=Path,
        help="Root for a generation-scoped, manifest-addressed immutable bundle.",
    )
    destinations.add_argument(
        "--output",
        type=Path,
        help="Deprecated compatibility-only immutable single JSON path.",
    )
    parser.add_argument(
        "--generation-id",
        help="Opaque unique issuance ID required with --output-root.",
    )
    parser.add_argument(
        "--fixture",
        type=Path,
        default=None,
        help="Optional frozen synthetic fixture path.",
    )
    parser.add_argument(
        "--code-sha",
        default=None,
        help="Optional 40- or 64-character lowercase hexadecimal code revision.",
    )
    parser.add_argument(
        "--image-digest",
        default=None,
        help="Optional canonical sha256 Docker image ID; must match the environment.",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    try:
        if args.output_root is not None and args.generation_id is None:
            raise EvaluatorSelfTestEvidenceError(
                "--generation-id is required with --output-root"
            )
        if args.output is not None and args.generation_id is not None:
            raise EvaluatorSelfTestEvidenceError(
                "--generation-id is only valid with --output-root"
            )
        result = run_evaluator_self_test_sync(
            fixture_path=args.fixture,
            code_sha=args.code_sha,
            image_digest=args.image_digest,
        )
        if args.output_root is not None:
            bundle = persist_evaluator_self_test_bundle(
                output_root=args.output_root,
                generation_id=args.generation_id,
                result=result,
            )
            response: dict[str, Any] = {
                "mode": "IMMUTABLE_BUNDLE",
                "output": str(bundle.evidence_path),
                "bundle_root": str(bundle.bundle_root),
                "manifest": str(bundle.manifest_path),
                "generation_id": bundle.generation_id,
                "manifest_sha256": bundle.manifest_sha256,
                "evidence_sha256": bundle.evidence_sha256,
            }
        else:
            output = _persist_legacy_output(args.output, result)
            response = {
                "mode": "LEGACY_SINGLE_FILE",
                "output": str(output),
                "evidence_sha256": hashlib.sha256(output.read_bytes()).hexdigest(),
            }
        response.update(
            {
                "fixture_manifest_hash": result.fixture_manifest_hash,
                "code_sha": result.code_sha,
                "source_tree_sha256": result.source_tree_sha256,
                "agentproof_image_digest": result.agentproof_image_digest,
                "observation_count": result.observation_count,
                "confusion": result.confusion.model_dump(mode="json"),
            }
        )
    except (
        EvaluatorSelfTestContractError,
        EvaluatorSelfTestEvidenceError,
        OSError,
        ValueError,
    ) as exc:
        print(f"evaluator self-test failed: {exc}", file=sys.stderr)
        return 2
    print(json.dumps(response, ensure_ascii=False, sort_keys=True))
    return 0


__all__ = [
    "EvaluatorSelfTestBundle",
    "EvaluatorSelfTestEvidenceError",
    "SELF_TEST_EVIDENCE_FILENAME",
    "SELF_TEST_EXPORT_MANIFEST_SCHEMA",
    "SELF_TEST_MANIFEST_FILENAME",
    "main",
    "persist_evaluator_self_test_bundle",
    "verify_evaluator_self_test_bundle",
]


if __name__ == "__main__":
    raise SystemExit(main())
