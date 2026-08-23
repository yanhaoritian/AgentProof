from __future__ import annotations

import asyncio
import os
import uuid
from pathlib import Path

import pytest
from sqlalchemy import func, select

from agentproof.application.quick_demo import (
    load_quick_demo_progress,
    resolve_quick_demo_recipe,
)
from agentproof.application.sample_report import (
    SampleReportPublicationError,
    publish_builtin_sample_report,
)
from agentproof.config import Settings
from agentproof.day7_demo import (
    Day7DemoError,
    drain_demo_run,
    export_demo_evidence,
    run_day7_demo,
)
from agentproof.domain.demo_provenance import BundledDemoProvenance
from agentproof.infrastructure.artifacts import LocalArtifactStore
from agentproof.infrastructure.db.models import (
    AuditLog,
    EvaluationRun,
    GoldenSetVersion,
    Project,
    Report,
    ReportShare,
    SampleReportPublication,
    Target,
    TargetVersion,
)
from agentproof.infrastructure.db.session import SessionLocal
from agentproof.seed_demo import DemoSeedResult


pytestmark = pytest.mark.integration
TEST_ONLY_REVIEWER_ACTOR_ID = "test-only-quick-demo-reviewer"


def _settings(tmp_path: Path) -> Settings:
    return Settings(
        database_url=os.environ["DATABASE_URL"],
        artifact_root=tmp_path / "quick-demo-artifacts",
        public_base_url="http://agentproof.test",
        agentproof_code_sha="quick-demo-integration-code",
        agentproof_image_digest="quick-demo-integration-image",
        casegen_provider="template",
        judge_provider="template",
        allowed_http_target_hosts="",
        allowed_private_target_hosts="",
    )


def _count(session, model) -> int:
    return int(session.scalar(select(func.count()).select_from(model)) or 0)


def test_verified_receipt_runs_one_click_faulty_to_good_vertical(
    client,
    tmp_path: Path,
    monkeypatch,
) -> None:
    settings = _settings(tmp_path)
    formal, _share_url = asyncio.run(
        run_day7_demo(
            acknowledge_synthetic_fixture_review=True,
            fixture_reviewer_actor_id=TEST_ONLY_REVIEWER_ACTOR_ID,
            repetitions=4,
            generation_id="quick-demo-formal-receipt",
            output_root=tmp_path / "formal-evidence",
            settings=settings,
        )
    )
    assert formal["sample_report_publication"]["status"] == "PUBLISHED"

    with SessionLocal() as session:
        recipe = resolve_quick_demo_recipe(session, settings=settings)
        assert recipe is not None
        counts_before = {
            "projects": _count(session, Project),
            "golden_sets": _count(session, GoldenSetVersion),
            "targets": _count(session, Target),
            "target_versions": _count(session, TargetVersion),
            "runs": _count(session, EvaluationRun),
            "publications": _count(session, SampleReportPublication),
            "shares": _count(session, ReportShare),
        }

    monkeypatch.setattr(
        "agentproof.api.routes.ui_quick_demo.get_settings",
        lambda: settings,
    )
    form = {
        "generation_id": "quick-demo-browser-run",
        "idempotency_key": "quick-demo-browser-idempotency",
    }
    started = client.post(
        "/ui/quick-demo/start",
        data=form,
        follow_redirects=False,
    )
    assert started.status_code == 303
    assert started.headers["cache-control"] == "no-store"
    baseline_id = uuid.UUID(started.headers["location"].rsplit("/", 1)[-1])

    replay = client.post(
        "/ui/quick-demo/start",
        data=form,
        follow_redirects=False,
    )
    assert replay.status_code == 303
    assert replay.headers["location"] == started.headers["location"]

    with SessionLocal() as session:
        baseline = session.get(EvaluationRun, baseline_id)
        assert baseline is not None
        assert baseline.frozen_snapshot["bundled_demo_experience"]["purpose"] == (
            "LOCAL_QUICK_EXPERIENCE_NOT_FORMAL_EVIDENCE"
        )
        assert _count(session, Project) == counts_before["projects"]
        assert _count(session, GoldenSetVersion) == counts_before["golden_sets"]
        assert _count(session, Target) == counts_before["targets"]
        assert _count(session, TargetVersion) == counts_before["target_versions"]
        assert _count(session, EvaluationRun) == counts_before["runs"] + 1

    asyncio.run(drain_demo_run(baseline_id, settings=settings))
    with SessionLocal() as session:
        baseline, candidate = load_quick_demo_progress(
            session,
            baseline_run_id=baseline_id,
        )
        assert baseline.state == "COMPLETED"
        assert candidate is not None
        candidate_id = candidate.id
        assert candidate.state == "QUEUED"
        assert candidate.baseline_run_id == baseline.id
        assert candidate.frozen_snapshot["bundled_demo_experience"] == (
            baseline.frozen_snapshot["bundled_demo_experience"]
        )
        assert candidate.frozen_snapshot["harness_comparability"] == (
            baseline.frozen_snapshot["harness_comparability"]
        )

    asyncio.run(drain_demo_run(candidate_id, settings=settings))
    with SessionLocal.begin() as session:
        baseline, candidate = load_quick_demo_progress(
            session,
            baseline_run_id=baseline_id,
        )
        assert candidate is not None and candidate.state == "COMPLETED"
        report = session.scalar(select(Report).where(Report.run_id == candidate.id))
        assert report is not None
        assert any(
            "Local quick experience only" in limitation
            for limitation in report.limitations
        )
        assert _count(session, EvaluationRun) == counts_before["runs"] + 2
        assert _count(session, SampleReportPublication) == counts_before["publications"]
        assert _count(session, ReportShare) == counts_before["shares"]
        quick_audit = session.scalar(
            select(AuditLog).where(
                AuditLog.entity_type == "evaluation_run",
                AuditLog.entity_id == baseline.id,
                AuditLog.action == "quick_demo.started",
            )
        )
        assert quick_audit is not None
        assert quick_audit.actor_type == "USER"
        assert quick_audit.details["formal_evidence"] is False
        with pytest.raises(
            SampleReportPublicationError,
            match="quick-experience",
        ):
            publish_builtin_sample_report(
                session,
                report_id=report.id,
                artifact_store=LocalArtifactStore(settings.artifact_root),
                agentproof_code_sha=settings.agentproof_code_sha,
                agentproof_image_digest=settings.agentproof_image_digest,
                judge_provider="template",
                judge_model="offline-exact-evidence-v1",
                actor_id="quick-demo-publication-rejection-test",
                request_id="quick-demo-publication-rejection-test",
            )
        golden = session.get(GoldenSetVersion, candidate.golden_set_version_id)
        assert golden is not None
        session.expunge(golden)
        quick_provenance = BundledDemoProvenance.model_validate(
            candidate.frozen_snapshot["bundled_demo_provenance"]
        )
        seeded = DemoSeedResult(
            project_id=str(candidate.project_id),
            golden_set_version_id=str(candidate.golden_set_version_id),
            target_version_id=str(candidate.target_version_id),
            faulty_target_version_id=str(baseline.target_version_id),
            case_count=quick_provenance.derived_case_count,
            created=False,
        )

    with pytest.raises(Day7DemoError, match="provenance"):
        export_demo_evidence(
            seeded=seeded,
            golden=golden,
            baseline_run_id=baseline_id,
            candidate_run_id=candidate_id,
            generation_id="quick-demo-browser-run",
            demo_provenance=quick_provenance,
            settings=settings,
            output_root=tmp_path / "rejected-quick-export",
        )

    progress = client.get(
        f"/ui/quick-demo/runs/{baseline_id}",
        follow_redirects=False,
    )
    assert progress.status_code == 303
    report_page = client.get(progress.headers["location"])
    assert report_page.status_code == 200
    assert "本地快速体验，不是正式发布证据" in report_page.text
    assert TEST_ONLY_REVIEWER_ACTOR_ID not in report_page.text

    with SessionLocal.begin() as session:
        publication = session.scalar(select(SampleReportPublication))
        assert publication is not None
        publication_audit = session.scalar(
            select(AuditLog).where(
                AuditLog.entity_type == "sample_report_publication",
                AuditLog.entity_id == publication.id,
                AuditLog.action == "sample_report.published",
            )
        )
        assert publication_audit is not None
        publication_audit.details = {
            **publication_audit.details,
            "manifest_sha256": "0" * 64,
        }
    with SessionLocal() as session:
        assert resolve_quick_demo_recipe(session, settings=settings) is None
