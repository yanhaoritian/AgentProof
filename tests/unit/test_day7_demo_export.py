from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest

from agentproof.day7_demo import (
    DAY7_EVIDENCE_SCHEMA,
    Day7DemoError,
    _persist_demo_export_bundle,
    fixture_review_material,
    main,
    verify_demo_export_bundle,
)
from agentproof.domain.checksums import canonical_sha256
from agentproof.seed_demo import load_fixture


def _payload() -> tuple[dict[str, object], dict[str, bytes]]:
    contents = {
        "faulty-baseline-report.json": b'{"decision":"NO_GO"}\n',
        "faulty-baseline-report.html": b"<html>NO_GO</html>\n",
        "faulty-baseline-report.csv": b"metric,value\ndecision,NO_GO\n",
        "good-candidate-report.json": b'{"decision":"NEEDS_REVIEW"}\n',
        "good-candidate-report.html": b"<html>NEEDS_REVIEW</html>\n",
        "good-candidate-report.csv": b"metric,value\ndecision,NEEDS_REVIEW\n",
    }

    def metadata(filename: str) -> dict[str, object]:
        content = contents[filename]
        return {
            "path": filename,
            "sha256": hashlib.sha256(content).hexdigest(),
            "size_bytes": len(content),
        }

    evidence: dict[str, object] = {
        "schema_version": DAY7_EVIDENCE_SCHEMA,
        "generation_id": "unit-generation-001",
        "data_classification": "fully_synthetic",
        "report_files": {
            "baseline": {
                extension: metadata(f"faulty-baseline-report.{extension}")
                for extension in ("json", "html", "csv")
            },
            "candidate": {
                extension: metadata(f"good-candidate-report.{extension}")
                for extension in ("json", "html", "csv")
            },
        },
    }
    return evidence, contents


def _bundle_root(output_root: Path, evidence: dict[str, object]) -> Path:
    export = evidence["export_bundle"]
    assert isinstance(export, dict)
    return (
        output_root
        / str(export["generation_directory"])
        / str(export["manifest_sha256"])
    )


def test_export_bundle_is_generation_scoped_checksum_verified_and_replay_safe(
    tmp_path: Path,
) -> None:
    evidence, contents = _payload()
    first = _persist_demo_export_bundle(
        output_root=tmp_path,
        generation_id="unit-generation-001",
        evidence=evidence,
        report_contents=contents,
    )
    bundle_root = _bundle_root(tmp_path, first)
    before = {
        path.name: (path.stat().st_mtime_ns, path.read_bytes())
        for path in bundle_root.iterdir()
    }

    replay = _persist_demo_export_bundle(
        output_root=tmp_path,
        generation_id="unit-generation-001",
        evidence=evidence,
        report_contents=contents,
    )

    assert replay == first
    assert verify_demo_export_bundle(bundle_root) == first
    assert {
        path.name: (path.stat().st_mtime_ns, path.read_bytes())
        for path in bundle_root.iterdir()
    } == before
    assert bundle_root.resolve().is_relative_to(tmp_path.resolve())


def test_export_bundle_refuses_to_overwrite_tampered_existing_evidence(
    tmp_path: Path,
) -> None:
    evidence, contents = _payload()
    persisted = _persist_demo_export_bundle(
        output_root=tmp_path,
        generation_id="unit-generation-001",
        evidence=evidence,
        report_contents=contents,
    )
    bundle_root = _bundle_root(tmp_path, persisted)
    report_path = bundle_root / "good-candidate-report.html"
    report_path.write_bytes(b"tampered")

    with pytest.raises(Day7DemoError, match="checksum verification failed"):
        verify_demo_export_bundle(bundle_root)
    with pytest.raises(Day7DemoError, match="checksum verification failed"):
        _persist_demo_export_bundle(
            output_root=tmp_path,
            generation_id="unit-generation-001",
            evidence=evidence,
            report_contents=contents,
        )
    assert report_path.read_bytes() == b"tampered"


def test_export_bundle_rejects_unsafe_or_mismatched_generation_ids(
    tmp_path: Path,
) -> None:
    evidence, contents = _payload()
    with pytest.raises(Day7DemoError, match="safe filesystem component"):
        _persist_demo_export_bundle(
            output_root=tmp_path,
            generation_id="unsafe:component",
            evidence={**evidence, "generation_id": "unsafe:component"},
            report_contents=contents,
        )
    with pytest.raises(Day7DemoError, match="requested generation"):
        _persist_demo_export_bundle(
            output_root=tmp_path,
            generation_id="different-generation",
            evidence=evidence,
            report_contents=contents,
        )


def test_export_bundle_rejects_generation_and_bundle_symlink_escape(
    tmp_path: Path,
) -> None:
    evidence, contents = _payload()
    output_root = tmp_path / "evidence"
    outside = tmp_path / "outside"
    output_root.mkdir()
    outside.mkdir()
    generation_link = output_root / "unit-generation-001"
    try:
        generation_link.symlink_to(outside, target_is_directory=True)
    except OSError:
        pytest.skip("directory symlinks are unavailable on this platform")

    with pytest.raises(Day7DemoError, match="symlink or reparse point"):
        _persist_demo_export_bundle(
            output_root=output_root,
            generation_id="unit-generation-001",
            evidence=evidence,
            report_contents=contents,
        )
    assert list(outside.iterdir()) == []

    generation_link.unlink()
    generation_link.mkdir()
    reference = _persist_demo_export_bundle(
        output_root=tmp_path / "reference",
        generation_id="unit-generation-001",
        evidence=evidence,
        report_contents=contents,
    )
    export = reference["export_bundle"]
    assert isinstance(export, dict)
    bundle_link = generation_link / str(export["manifest_sha256"])
    bundle_link.symlink_to(outside, target_is_directory=True)
    with pytest.raises(Day7DemoError, match="symlink or reparse point"):
        _persist_demo_export_bundle(
            output_root=output_root,
            generation_id="unit-generation-001",
            evidence=evidence,
            report_contents=contents,
        )
    assert list(outside.iterdir()) == []


def test_fixture_review_material_is_exact_and_cli_has_no_database_side_effect(
    capsys: object,
) -> None:
    expected_fixture = load_fixture()

    material = fixture_review_material()
    main(["--show-fixture-review-material"])
    emitted = json.loads(capsys.readouterr().out)

    assert emitted == json.loads(json.dumps(material))
    assert material["canonical_fixture_sha256"] == canonical_sha256(expected_fixture)
    assert material["source_case_count"] == 10
    assert len(material["source_case_stable_keys"]) == 10
    assert material["attestation_scope"] == "HUMAN_GATE"
    assert material["not_judge_human_calibration"] is True
