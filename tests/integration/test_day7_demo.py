from __future__ import annotations

import asyncio
import hashlib
import json
import os
import uuid
from pathlib import Path

import pytest
from sqlalchemy import select

from agentproof.config import Settings
from agentproof.day7_demo import (
    Day7DemoError,
    ensure_day7_golden,
    run_day7_demo,
    verify_demo_export_bundle,
)
from agentproof.infrastructure.artifacts import LocalArtifactStore
from agentproof.infrastructure.db.models import Artifact, AuditLog, EvaluationRun
from agentproof.infrastructure.db.session import SessionLocal
from agentproof.seed_demo import seed_demo


pytestmark = pytest.mark.integration
TEST_ONLY_REVIEWER_ACTOR_ID = "test-only-synthetic-reviewer"


def test_day7_demo_requires_explicit_synthetic_review_acknowledgement(
    tmp_path: Path,
) -> None:
    with pytest.raises(Day7DemoError, match="acknowledge"):
        asyncio.run(
            run_day7_demo(
                acknowledge_synthetic_fixture_review=False,
                repetitions=1,
                output_root=tmp_path,
                settings=Settings(
                    database_url=os.environ["DATABASE_URL"],
                    artifact_root=tmp_path / "artifacts",
                ),
            )
        )


def test_day7_demo_requires_explicit_opaque_reviewer_actor(tmp_path: Path) -> None:
    with pytest.raises(Day7DemoError, match="fixture reviewer actor ID"):
        asyncio.run(
            run_day7_demo(
                acknowledge_synthetic_fixture_review=True,
                repetitions=1,
                output_root=tmp_path,
                settings=Settings(
                    database_url=os.environ["DATABASE_URL"],
                    artifact_root=tmp_path / "artifacts",
                ),
            )
        )


def test_explicit_test_only_reviewer_actor_is_audited_in_the_isolated_test_db() -> None:
    # This simulated attestation verifies the Human Gate code path only. It is not
    # release evidence and does not write to the repository's docs/evidence tree.
    with SessionLocal.begin() as session:
        seeded = seed_demo(
            session,
            actor_id="day7-test-seed",
            project_name=f"Day7 isolated gate test {uuid.uuid4().hex}",
        )
        golden = ensure_day7_golden(
            session,
            seeded=seeded,
            repetitions=1,
            acknowledge_synthetic_fixture_review=True,
            actor_id=TEST_ONLY_REVIEWER_ACTOR_ID,
        )
        approval = session.scalar(
            select(AuditLog).where(
                AuditLog.entity_type == "golden_set_version",
                AuditLog.entity_id == golden.id,
                AuditLog.action == "golden_set.approved",
            )
        )
        assert golden.approved_by == TEST_ONLY_REVIEWER_ACTOR_ID
        assert approval is not None
        assert approval.actor_type == "HUMAN"
        assert approval.actor_id == TEST_ONLY_REVIEWER_ACTOR_ID
        assert approval.details["checksum"] == golden.checksum


def test_synthetic_spec_to_comparison_report_e2e_is_reproducible(
    tmp_path: Path,
) -> None:
    settings = Settings(
        database_url=os.environ["DATABASE_URL"],
        artifact_root=tmp_path / "artifacts",
        public_base_url="http://agentproof.test",
        agentproof_code_sha="day7-e2e-test-sha",
        agentproof_image_digest="day7-e2e-test-image",
    )
    output_root = tmp_path / "evidence"

    first, first_share_url = asyncio.run(
        run_day7_demo(
            acknowledge_synthetic_fixture_review=True,
            fixture_reviewer_actor_id=TEST_ONLY_REVIEWER_ACTOR_ID,
            repetitions=1,
            output_root=output_root,
            settings=settings,
        )
    )
    replay, replay_share_url = asyncio.run(
        run_day7_demo(
            acknowledge_synthetic_fixture_review=True,
            fixture_reviewer_actor_id=TEST_ONLY_REVIEWER_ACTOR_ID,
            repetitions=1,
            output_root=output_root,
            settings=settings,
        )
    )

    assert first["data_classification"] == "fully_synthetic"
    assert first["case_count"] == 10
    assert first["baseline"]["state"] == "COMPLETED"
    assert first["baseline"]["decision"] == "NO_GO"
    assert first["candidate"]["state"] == "COMPLETED"
    assert first["candidate"]["decision"] == "NEEDS_REVIEW"
    assert "JUDGE_RELIABILITY_INSUFFICIENT" in first["candidate"]["gate_reasons"]
    assert first["comparison"]["strictly_comparable"] is True
    assert first["comparison"]["paired_case_count"] == 10
    assert first["comparison"]["raw_pair_counts"]["fixed"] >= 1
    assert first["baseline"]["operational_metrics"]["run_completion_rate"][
        "numerator"
    ] == 10
    assert first["candidate"]["operational_metrics"][
        "trace_metadata_completeness"
    ]["numerator"] == 0
    assert first["candidate"]["usage_totals"]["token_status"] == "NOT_MEASURED"
    assert first["candidate"]["usage_totals"]["total_tokens"] is None
    assert first["candidate"]["usage_totals"]["cost_status"] == "MEASURED"
    assert first["candidate"]["usage_totals"]["cost_units"] == 0
    assert first["external_user_validation"] == {
        "status": "NOT_MEASURED",
        "participants": 0,
    }
    assert first["judge_human_calibration"] == {
        "status": "NOT_MEASURED",
        "labels": 0,
    }
    assert first["share"]["token_persisted_in_evidence"] is False
    assert first["fixture_review"]["attestation_scope"] == "HUMAN_GATE"
    assert first["fixture_review"]["reviewer_actor_id"] == TEST_ONLY_REVIEWER_ACTOR_ID
    assert first["sample_report_path"] is None
    assert first["sample_report_publication"] == {
        "status": "NOT_PUBLISHED",
        "reason": "public sample requires the exact bundled 40-case run",
    }
    assert first_share_url == replay_share_url
    assert replay["baseline"]["run_id"] == first["baseline"]["run_id"]
    assert replay["candidate"]["run_id"] == first["candidate"]["run_id"]

    rebuilt_settings = settings.model_copy(
        update={"agentproof_image_digest": "day7-e2e-test-image-rebuilt"}
    )
    rebuilt, _ = asyncio.run(
        run_day7_demo(
            acknowledge_synthetic_fixture_review=True,
            fixture_reviewer_actor_id=TEST_ONLY_REVIEWER_ACTOR_ID,
            repetitions=1,
            output_root=tmp_path / "rebuilt-evidence",
            settings=rebuilt_settings,
        )
    )
    assert rebuilt["baseline"]["run_id"] != first["baseline"]["run_id"]
    assert rebuilt["candidate"]["run_id"] != first["candidate"]["run_id"]
    assert rebuilt["agentproof_image_digest"] == "day7-e2e-test-image-rebuilt"
    with SessionLocal() as session:
        for side in ("baseline", "candidate"):
            run = session.get(EvaluationRun, uuid.UUID(rebuilt[side]["run_id"]))
            assert run is not None
            assert (
                run.frozen_snapshot["agentproof_image_digest"]
                == "day7-e2e-test-image-rebuilt"
            )

    bundle_root = (
        output_root
        / first["export_bundle"]["generation_directory"]
        / first["export_bundle"]["manifest_sha256"]
    )
    assert bundle_root.resolve().is_relative_to(tmp_path.resolve())
    assert not bundle_root.resolve().is_relative_to(
        (Path(__file__).resolve().parents[2] / "docs" / "evidence").resolve()
    )
    evidence_path = bundle_root / "day7-demo-evidence.json"
    persisted = json.loads(evidence_path.read_text(encoding="utf-8"))
    serialized = evidence_path.read_text(encoding="utf-8")
    assert persisted["share"]["token_persisted_in_evidence"] is False
    assert "share_token" not in serialized
    assert first_share_url not in serialized
    for report_files in persisted["report_files"].values():
        for metadata in report_files.values():
            path = bundle_root / metadata["path"]
            content = path.read_bytes()
            assert len(content) == metadata["size_bytes"]
            assert hashlib.sha256(content).hexdigest() == metadata["sha256"]
    assert verify_demo_export_bundle(bundle_root) == persisted
    assert replay["export_bundle"] == first["export_bundle"]
    with SessionLocal() as session:
        export_audits = list(
            session.scalars(
                select(AuditLog).where(
                    AuditLog.entity_type == "day7_demo_export_bundle",
                    AuditLog.entity_id == uuid.UUID(first["candidate"]["report_id"]),
                    AuditLog.action == "day7_demo.export_bundle_registered",
                )
            )
        )
        assert len(export_audits) == 1
        export_audit = export_audits[0]
        assert export_audit.actor_type == "SYSTEM"
        assert export_audit.actor_id == "day7-demo-pipeline"
        assert export_audit.details["generation_id"] == first["generation_id"]
        assert export_audit.details["manifest_sha256"] == first["export_bundle"][
            "manifest_sha256"
        ]
        evidence_artifact = session.get(
            Artifact,
            uuid.UUID(export_audit.details["evidence_artifact_id"]),
        )
        manifest_artifact = session.get(
            Artifact,
            uuid.UUID(export_audit.details["manifest_artifact_id"]),
        )
        assert evidence_artifact is not None
        assert evidence_artifact.kind == "day7-demo-evidence"
        assert evidence_artifact.sha256 == export_audit.details["evidence_sha256"]
        assert manifest_artifact is not None
        assert manifest_artifact.kind == "day7-demo-export-manifest"
        assert manifest_artifact.sha256 == export_audit.details[
            "manifest_file_sha256"
        ]
        artifact_store = LocalArtifactStore(settings.artifact_root)
        assert artifact_store.read_bytes(
            evidence_artifact.storage_uri,
            expected_sha256=evidence_artifact.sha256,
        ) == evidence_path.read_bytes()
        assert artifact_store.read_bytes(
            manifest_artifact.storage_uri,
            expected_sha256=manifest_artifact.sha256,
        ) == (bundle_root / "manifest.json").read_bytes()
    html_text = (bundle_root / "good-candidate-report.html").read_text(
        encoding="utf-8"
    )
    assert "<script" not in html_text.lower()
    assert "NEEDS_REVIEW" in html_text
    assert (
        "Wilson 95% intervals are descriptive over the 10 correlated executions only; "
        "the effective authored case set is 10"
    ) in html_text
    assert "over the 40 correlated executions" not in html_text
