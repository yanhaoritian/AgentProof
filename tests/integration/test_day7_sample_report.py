from __future__ import annotations

import asyncio
import copy
import os
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError

from agentproof.adapters.judges import build_judge_runtime
from agentproof.application.artifacts import register_artifact
from agentproof.application.report_access import load_report_document_by_run
from agentproof.application.sample_report import (
    SampleReportPublicationError,
    publish_builtin_sample_report,
)
from agentproof.config import Settings
from agentproof.day7_demo import run_day7_demo
from agentproof.domain.checksums import canonical_sha256
from agentproof.infrastructure.artifacts import LocalArtifactStore
from agentproof.infrastructure.db.models import (
    Artifact,
    AuditLog,
    CaseExecution,
    CheckerResult,
    Comparison,
    Diagnosis,
    EvaluationRun,
    HumanReview,
    JudgeResult,
    Project,
    Report,
    SampleReportPublication,
    Target,
    TargetVersion,
    TestCase as CaseRecord,
)
from agentproof.infrastructure.db.session import SessionLocal
from agentproof.seed_demo import load_fixture
from agentproof.services.metrics import wilson_95_interval
from agentproof.services.reporting import (
    ReportDocument,
    ReportRate,
    report_checksum,
    report_csv_bytes,
    report_html_bytes,
    report_json_bytes,
)


pytestmark = pytest.mark.integration
TEST_ONLY_REVIEWER_ACTOR_ID = "test-only-synthetic-reviewer"


def _settings(tmp_path: Path) -> Settings:
    return Settings(
        database_url=os.environ["DATABASE_URL"],
        artifact_root=tmp_path / "sample-report-artifacts",
        public_base_url="http://agentproof.test",
        agentproof_code_sha="day7-sample-report-test",
        agentproof_image_digest="day7-sample-report-test-image",
    )


def _clone_db_record(record, **overrides):
    values = {
        column.name: copy.deepcopy(getattr(record, column.name))
        for column in record.__table__.columns
        if column.name not in {"id", "created_at", "updated_at"}
    }
    values.update(overrides)
    return type(record)(**values)


def _insert_self_signed_semantic_forgery(
    source_report_id: uuid.UUID,
    *,
    settings: Settings,
    tamper: str,
) -> uuid.UUID:
    """Create a cryptographically self-consistent but semantically false Report."""

    with SessionLocal.begin() as session:
        source_report = session.get(Report, source_report_id)
        assert source_report is not None
        source_run = session.get(EvaluationRun, source_report.run_id)
        assert source_run is not None
        assert source_report.comparison_id is not None
        source_comparison = session.get(Comparison, source_report.comparison_id)
        assert source_comparison is not None
        _, source_document = load_report_document_by_run(session, source_run.id)
        assert isinstance(source_document, ReportDocument)

        candidate = EvaluationRun(
            project_id=source_run.project_id,
            golden_set_version_id=source_run.golden_set_version_id,
            target_version_id=source_run.target_version_id,
            baseline_run_id=source_run.baseline_run_id,
            state="COMPLETED",
            mode=source_run.mode,
            limits=copy.deepcopy(source_run.limits),
            gate_policy=copy.deepcopy(source_run.gate_policy),
            frozen_snapshot=copy.deepcopy(source_run.frozen_snapshot),
            summary=copy.deepcopy(source_run.summary),
            enqueued_at=source_run.enqueued_at,
        )
        session.add(candidate)
        session.flush()

        source_executions = list(
            session.scalars(
                select(CaseExecution)
                .where(CaseExecution.run_id == source_run.id)
                .order_by(CaseExecution.id)
            )
        )
        execution_ids: dict[uuid.UUID, uuid.UUID] = {}
        for source_execution in source_executions:
            cloned_execution = _clone_db_record(
                source_execution,
                run_id=candidate.id,
            )
            session.add(cloned_execution)
            session.flush()
            execution_ids[source_execution.id] = cloned_execution.id

        source_execution_ids = tuple(execution_ids)
        for model in (CheckerResult, JudgeResult, HumanReview, Diagnosis):
            for source_record in session.scalars(
                select(model).where(model.case_execution_id.in_(source_execution_ids))
            ):
                session.add(
                    _clone_db_record(
                        source_record,
                        case_execution_id=execution_ids[source_record.case_execution_id],
                    )
                )
        session.flush()

        comparison = Comparison(
            workspace_id=source_comparison.workspace_id,
            project_id=source_comparison.project_id,
            baseline_run_id=source_comparison.baseline_run_id,
            candidate_run_id=candidate.id,
            comparison_version=source_comparison.comparison_version,
            strictly_comparable=source_comparison.strictly_comparable,
            baseline_frozen_hashes=copy.deepcopy(
                source_comparison.baseline_frozen_hashes
            ),
            candidate_frozen_hashes=copy.deepcopy(
                source_comparison.candidate_frozen_hashes
            ),
            comparability_reasons=copy.deepcopy(
                source_comparison.comparability_reasons
            ),
            paired_case_count=source_comparison.paired_case_count,
            baseline_only_case_count=source_comparison.baseline_only_case_count,
            candidate_only_case_count=source_comparison.candidate_only_case_count,
            raw_pair_counts=copy.deepcopy(source_comparison.raw_pair_counts),
            categories=copy.deepcopy(source_comparison.categories),
            statistics=copy.deepcopy(source_comparison.statistics),
        )
        session.add(comparison)
        session.flush()

        payload = source_document.model_dump(mode="json")
        payload["scope"]["run_id"] = str(candidate.id)
        payload["version_snapshot"]["run_created_at"] = candidate.created_at.isoformat()
        if tamper == "go":
            payload["decision"] = "GO"
            payload["confidence"] = "HIGH"
            payload["gate_reasons"] = []
            payload["judge_calibration"] = {
                "status": "SUFFICIENT",
                "labelled_cases": 40,
                "agreement": ReportRate(
                    numerator=40,
                    denominator=40,
                    status="MEASURED",
                    value=1.0,
                    wilson_95=wilson_95_interval(40, 40),
                ).model_dump(mode="json"),
                "reliability_sufficient": True,
                "methodology_note": "Attacker-authored sufficient calibration claim.",
            }
        elif tamper == "paired_changes":
            paired = payload["paired_changes"]
            fixed = list(paired["fixed"])
            assert fixed
            paired["fixed"] = []
            paired["pass_to_pass"] = [
                *paired["pass_to_pass"],
                *[
                    {
                        **item,
                        "baseline_outcome": "PASS",
                        "candidate_outcome": "PASS",
                    }
                    for item in fixed
                ],
            ]
            paired["raw_pair_counts"]["pass_to_pass"] += len(fixed)
            paired["raw_pair_counts"]["fixed"] = 0
        else:  # pragma: no cover - test helper contract
            raise AssertionError(f"unknown semantic tamper: {tamper}")
        forged_document = ReportDocument.model_validate(payload)

        store = LocalArtifactStore(settings.artifact_root)
        stored_json = store.put_bytes(
            kind="report-json",
            content=report_json_bytes(forged_document),
            mime_type="application/json; charset=utf-8",
        )
        stored_html = store.put_bytes(
            kind="report-html",
            content=report_html_bytes(forged_document),
            mime_type="text/html; charset=utf-8",
        )
        stored_csv = store.put_bytes(
            kind="report-csv",
            content=report_csv_bytes(forged_document),
            mime_type="text/csv; charset=utf-8",
        )
        artifact_records = [
            register_artifact(
                session,
                workspace_id=source_report.workspace_id,
                stored=stored,
                artifact_store=store,
                actor_id="semantic-forgery-test",
                request_id=f"semantic-forgery-{tamper}",
                actor_type="SYSTEM",
                retention_days=30,
            )
            for stored in (stored_json, stored_html, stored_csv)
        ]
        artifact_hashes = {
            **forged_document.artifact_hashes,
            "report_json": stored_json.sha256,
            "report_html": stored_html.sha256,
            "report_csv": stored_csv.sha256,
        }
        forged_report = Report(
            workspace_id=source_report.workspace_id,
            run_id=candidate.id,
            comparison_id=comparison.id,
            decision=forged_document.decision.value,
            confidence=forged_document.confidence,
            gate_reasons=[item.value for item in forged_document.gate_reasons],
            scope=forged_document.scope.model_dump(mode="json"),
            metrics=forged_document.metrics.model_dump(mode="json"),
            risk_summary=forged_document.risk_summary.model_dump(mode="json"),
            paired_changes=forged_document.paired_changes.model_dump(mode="json"),
            judge_calibration=forged_document.judge_calibration.model_dump(mode="json"),
            version_snapshot=forged_document.version_snapshot.model_dump(mode="json"),
            baseline_version_snapshot=(
                forged_document.baseline_version_snapshot.model_dump(mode="json")
                if forged_document.baseline_version_snapshot is not None
                else None
            ),
            resource_statistics=forged_document.resource_statistics.model_dump(mode="json"),
            methodology=copy.deepcopy(forged_document.methodology),
            limitations=list(forged_document.limitations),
            artifact_hashes=artifact_hashes,
            json_artifact_id=artifact_records[0].id,
            html_artifact_id=artifact_records[1].id,
            csv_artifact_id=artifact_records[2].id,
            checksum=report_checksum(forged_document),
            report_version=forged_document.report_version,
        )
        assert forged_report.checksum == stored_json.sha256
        session.add(forged_report)
        session.flush()
        return forged_report.id


def _insert_newer_other_project_report(source_report_id: uuid.UUID) -> uuid.UUID:
    """Create a structurally similar private report that must never be selected."""

    with SessionLocal.begin() as session:
        source_report = session.get(Report, source_report_id)
        assert source_report is not None
        source_run = session.get(EvaluationRun, source_report.run_id)
        assert source_run is not None
        assert source_report.comparison_id is not None
        source_comparison = session.get(Comparison, source_report.comparison_id)
        source_target_version = session.get(TargetVersion, source_run.target_version_id)
        assert source_comparison is not None
        assert source_target_version is not None

        private_project = Project(
            workspace_id=source_report.workspace_id,
            name="SupportDesk Demo v0.1 deadbeefcafe",
            description="must not be exposed by the public sample route",
            application_purpose="private synthetic isolation fixture",
            target_users=["private tester"],
            core_tasks=["isolation regression"],
            default_gate_policy={},
        )
        session.add(private_project)
        session.flush()
        private_target = Target(
            project_id=private_project.id,
            name="SupportDesk Demo",
            adapter_type="DEMO",
        )
        session.add(private_target)
        session.flush()
        private_target_version = TargetVersion(
            target_id=private_target.id,
            version_no=1,
            name="supportdesk-demo-v1",
            state="READY",
            config=dict(source_target_version.config),
            build_sha=source_target_version.build_sha,
            secret_ref=None,
            endpoint_fingerprint=source_target_version.endpoint_fingerprint,
            last_validation=dict(source_target_version.last_validation),
            validated_at=source_target_version.validated_at,
        )
        session.add(private_target_version)
        session.flush()

        baseline = EvaluationRun(
            project_id=private_project.id,
            golden_set_version_id=source_run.golden_set_version_id,
            target_version_id=private_target_version.id,
            state="COMPLETED",
            mode="DEMO",
            limits=dict(source_run.limits),
            gate_policy=dict(source_run.gate_policy),
            frozen_snapshot=dict(source_run.frozen_snapshot),
            summary={},
        )
        session.add(baseline)
        session.flush()
        candidate = EvaluationRun(
            project_id=private_project.id,
            golden_set_version_id=source_run.golden_set_version_id,
            target_version_id=private_target_version.id,
            baseline_run_id=baseline.id,
            state="COMPLETED",
            mode="DEMO",
            limits=dict(source_run.limits),
            gate_policy=dict(source_run.gate_policy),
            frozen_snapshot=dict(source_run.frozen_snapshot),
            summary={},
        )
        session.add(candidate)
        session.flush()
        comparison = Comparison(
            workspace_id=source_report.workspace_id,
            project_id=private_project.id,
            baseline_run_id=baseline.id,
            candidate_run_id=candidate.id,
            comparison_version=source_comparison.comparison_version,
            strictly_comparable=source_comparison.strictly_comparable,
            baseline_frozen_hashes=dict(source_comparison.baseline_frozen_hashes),
            candidate_frozen_hashes=dict(source_comparison.candidate_frozen_hashes),
            comparability_reasons=list(source_comparison.comparability_reasons),
            paired_case_count=source_comparison.paired_case_count,
            baseline_only_case_count=source_comparison.baseline_only_case_count,
            candidate_only_case_count=source_comparison.candidate_only_case_count,
            raw_pair_counts=dict(source_comparison.raw_pair_counts),
            categories=dict(source_comparison.categories),
            statistics=dict(source_comparison.statistics),
        )
        session.add(comparison)
        session.flush()
        private_report = Report(
            workspace_id=source_report.workspace_id,
            run_id=candidate.id,
            comparison_id=comparison.id,
            decision=source_report.decision,
            confidence=source_report.confidence,
            gate_reasons=list(source_report.gate_reasons),
            scope=dict(source_report.scope),
            metrics=dict(source_report.metrics),
            risk_summary=dict(source_report.risk_summary),
            paired_changes=dict(source_report.paired_changes),
            judge_calibration=dict(source_report.judge_calibration),
            version_snapshot=dict(source_report.version_snapshot or {}),
            baseline_version_snapshot=(
                dict(source_report.baseline_version_snapshot)
                if source_report.baseline_version_snapshot is not None
                else None
            ),
            resource_statistics=dict(source_report.resource_statistics or {}),
            methodology=dict(source_report.methodology),
            limitations=list(source_report.limitations),
            artifact_hashes=dict(source_report.artifact_hashes),
            json_artifact_id=source_report.json_artifact_id,
            html_artifact_id=source_report.html_artifact_id,
            csv_artifact_id=source_report.csv_artifact_id,
            checksum=source_report.checksum,
            report_version=source_report.report_version,
            created_at=datetime.now(UTC) + timedelta(minutes=1),
        )
        session.add(private_report)
        session.flush()
        return private_report.id


def _insert_good_as_baseline_report(source_report_id: uuid.UUID) -> uuid.UUID:
    """Forge a same-project comparison whose baseline is Good, not Faulty."""

    with SessionLocal.begin() as session:
        source_report = session.get(Report, source_report_id)
        assert source_report is not None
        source_run = session.get(EvaluationRun, source_report.run_id)
        assert source_run is not None
        assert source_report.comparison_id is not None
        source_comparison = session.get(Comparison, source_report.comparison_id)
        assert source_comparison is not None

        baseline = EvaluationRun(
            project_id=source_run.project_id,
            golden_set_version_id=source_run.golden_set_version_id,
            target_version_id=source_run.target_version_id,
            state="COMPLETED",
            mode="DEMO",
            limits=dict(source_run.limits),
            gate_policy=dict(source_run.gate_policy),
            frozen_snapshot=dict(source_run.frozen_snapshot),
            summary={},
        )
        session.add(baseline)
        session.flush()
        candidate = EvaluationRun(
            project_id=source_run.project_id,
            golden_set_version_id=source_run.golden_set_version_id,
            target_version_id=source_run.target_version_id,
            baseline_run_id=baseline.id,
            state="COMPLETED",
            mode="DEMO",
            limits=dict(source_run.limits),
            gate_policy=dict(source_run.gate_policy),
            frozen_snapshot=dict(source_run.frozen_snapshot),
            summary={},
        )
        session.add(candidate)
        session.flush()
        contract_hash = source_comparison.candidate_frozen_hashes["contract_hash"]
        fixture_hash = source_comparison.candidate_frozen_hashes["fixture_hash"]
        comparison = Comparison(
            workspace_id=source_report.workspace_id,
            project_id=source_run.project_id,
            baseline_run_id=baseline.id,
            candidate_run_id=candidate.id,
            comparison_version=source_comparison.comparison_version,
            strictly_comparable=True,
            baseline_frozen_hashes={
                "contract_hash": contract_hash,
                "fixture_hash": fixture_hash,
                "run_snapshot_hash": canonical_sha256(baseline.frozen_snapshot),
            },
            candidate_frozen_hashes={
                "contract_hash": contract_hash,
                "fixture_hash": fixture_hash,
                "run_snapshot_hash": canonical_sha256(candidate.frozen_snapshot),
            },
            comparability_reasons=[],
            paired_case_count=source_comparison.paired_case_count,
            baseline_only_case_count=0,
            candidate_only_case_count=0,
            raw_pair_counts=dict(source_comparison.raw_pair_counts),
            categories=dict(source_comparison.categories),
            statistics=dict(source_comparison.statistics),
        )
        session.add(comparison)
        session.flush()
        forged_report = Report(
            workspace_id=source_report.workspace_id,
            run_id=candidate.id,
            comparison_id=comparison.id,
            decision=source_report.decision,
            confidence=source_report.confidence,
            gate_reasons=list(source_report.gate_reasons),
            scope=dict(source_report.scope),
            metrics=dict(source_report.metrics),
            risk_summary=dict(source_report.risk_summary),
            paired_changes=dict(source_report.paired_changes),
            judge_calibration=dict(source_report.judge_calibration),
            version_snapshot=dict(source_report.version_snapshot or {}),
            baseline_version_snapshot=(
                dict(source_report.baseline_version_snapshot)
                if source_report.baseline_version_snapshot is not None
                else None
            ),
            resource_statistics=dict(source_report.resource_statistics or {}),
            methodology=dict(source_report.methodology),
            limitations=list(source_report.limitations),
            artifact_hashes=dict(source_report.artifact_hashes),
            json_artifact_id=source_report.json_artifact_id,
            html_artifact_id=source_report.html_artifact_id,
            csv_artifact_id=source_report.csv_artifact_id,
            checksum=source_report.checksum,
            report_version=source_report.report_version,
        )
        session.add(forged_report)
        session.flush()
        return forged_report.id


def test_sample_report_without_bundled_demo_is_honestly_unavailable(
    client,
    tmp_path: Path,
    monkeypatch,
) -> None:
    settings = _settings(tmp_path)
    monkeypatch.setattr("agentproof.api.routes.ui.get_settings", lambda: settings)

    response = client.get("/sample-report")

    assert response.status_code == 200
    assert "样例报告尚不可用" in response.text
    assert response.headers["cache-control"] == "no-store"
    assert response.headers["x-agentproof-sample-report"] == "unavailable"
    assert response.headers["content-security-policy"].startswith("default-src 'self'")


def test_sample_report_serves_only_latest_valid_builtin_good_candidate(
    client,
    tmp_path: Path,
    monkeypatch,
) -> None:
    settings = _settings(tmp_path)
    evidence, _ = asyncio.run(
        run_day7_demo(
            acknowledge_synthetic_fixture_review=True,
            fixture_reviewer_actor_id=TEST_ONLY_REVIEWER_ACTOR_ID,
            repetitions=4,
            output_root=tmp_path / "evidence",
            settings=settings,
        )
    )
    report_id = uuid.UUID(evidence["candidate"]["report_id"])
    export_root = (
        tmp_path
        / "evidence"
        / evidence["export_bundle"]["generation_directory"]
        / evidence["export_bundle"]["manifest_sha256"]
    )
    expected_html = (export_root / "good-candidate-report.html").read_bytes()
    monkeypatch.setattr("agentproof.api.routes.ui.get_settings", lambda: settings)

    valid = client.get("/sample-report")
    assert valid.status_code == 200
    assert valid.content == expected_html
    assert b"Fully synthetic sample" in valid.content
    assert b"10 authored synthetic cases repeated 4 times" in valid.content
    assert b"correlated and are not independent samples" in valid.content
    assert (
        b"Wilson 95% intervals are descriptive over the 40 correlated executions only; "
        b"the effective authored case set is 10"
    ) in valid.content
    assert b"not Judge-human calibration" in valid.content
    public_html = valid.content
    assert valid.headers["x-agentproof-sample-report"] == "available"
    assert valid.headers["content-security-policy"].startswith("default-src 'none'")
    assert valid.headers["content-disposition"] == (
        'inline; filename="agentproof-sample-report.html"'
    )

    rebuilt_settings = settings.model_copy(
        update={"agentproof_image_digest": "day7-sample-report-rebuilt-image"}
    )
    monkeypatch.setattr(
        "agentproof.api.routes.ui.get_settings", lambda: rebuilt_settings
    )
    stale_runtime = client.get("/sample-report")
    assert stale_runtime.status_code == 200
    assert stale_runtime.headers["x-agentproof-sample-report"] == "unavailable"
    monkeypatch.setattr("agentproof.api.routes.ui.get_settings", lambda: settings)
    assert client.get("/sample-report").headers["x-agentproof-sample-report"] == (
        "available"
    )

    with SessionLocal() as session:
        publication = session.scalar(
            select(SampleReportPublication).where(
                SampleReportPublication.report_id == report_id
            )
        )
        assert publication is not None
        source_report = session.get(Report, report_id)
        assert source_report is not None
        assert len(source_report.metrics["capability_pass_rates"]) >= 1
        assert len(source_report.metrics["dimension_pass_rates"]) == 6
        assert source_report.methodology["breakdown_mapping"]["mapping_complete"] is True
        assert publication.manifest["data_classification"] == "fully_synthetic"
        assert publication.manifest["source_fixture_sha256"] == canonical_sha256(
            load_fixture()
        )
        assert publication.manifest["source_fixture"] == {
            "schema_version": "agentproof.supportdesk.seed.v1",
            "sha256": canonical_sha256(load_fixture()),
        }
        judge_runtime = build_judge_runtime(settings)
        assert publication.manifest["runtime"] == {
            "agentproof_code_sha": settings.agentproof_code_sha,
            "agentproof_image_digest": settings.agentproof_image_digest,
            "judge_provider": judge_runtime.provider_name,
            "judge_model": judge_runtime.model_name,
        }
        assert publication.manifest["bundled_demo_provenance"] == evidence[
            "bundled_demo_provenance"
        ]
        assert publication.manifest["golden_set"]["case_count"] == 40
        fixture_review = publication.manifest["golden_set"]["review"]
        assert fixture_review["reviewer_actor_id"] == TEST_ONLY_REVIEWER_ACTOR_ID
        assert fixture_review["actor_id_classification"] == (
            "opaque_external_identity_reference"
        )
        assert fixture_review["attestation_scope"] == "HUMAN_GATE"
        assert datetime.fromisoformat(fixture_review["approved_at"]).tzinfo is not None
        assert publication.manifest["golden_set"]["repetitions"] == 4
        assert publication.manifest["golden_set"]["derivation"] == (
            "deterministic-correlated-demo-repetition"
        )
        assert publication.manifest["baseline"]["run_id"] == str(
            publication.baseline_run_id
        )
        audit = session.scalar(
            select(AuditLog).where(
                AuditLog.entity_type == "sample_report_publication",
                AuditLog.entity_id == publication.id,
                AuditLog.action == "sample_report.published",
            )
        )
        assert audit is not None
        assert audit.details["manifest_sha256"] == publication.manifest_sha256

    forged_report_id = _insert_newer_other_project_report(report_id)
    with SessionLocal.begin() as session:
        with pytest.raises(SampleReportPublicationError):
            publish_builtin_sample_report(
                session,
                report_id=forged_report_id,
                artifact_store=LocalArtifactStore(settings.artifact_root),
                agentproof_code_sha=settings.agentproof_code_sha,
                agentproof_image_digest=settings.agentproof_image_digest,
                judge_provider=settings.judge_provider,
                judge_model=settings.judge_model,
                actor_id="forged-api-user",
                request_id="forged-publication-attempt",
            )
    wrong_baseline_report_id = _insert_good_as_baseline_report(report_id)
    with SessionLocal.begin() as session:
        with pytest.raises(SampleReportPublicationError):
            publish_builtin_sample_report(
                session,
                report_id=wrong_baseline_report_id,
                artifact_store=LocalArtifactStore(settings.artifact_root),
                agentproof_code_sha=settings.agentproof_code_sha,
                agentproof_image_digest=settings.agentproof_image_digest,
                judge_provider=settings.judge_provider,
                judge_model=settings.judge_model,
                actor_id="forged-api-user",
                request_id="wrong-baseline-publication-attempt",
            )
    after_private_decoy = client.get("/sample-report")
    assert after_private_decoy.status_code == 200
    assert after_private_decoy.content == public_html
    assert after_private_decoy.headers["x-agentproof-sample-report"] == "available"
    assert "Private Customer Evaluation" not in after_private_decoy.text

    with SessionLocal.begin() as session:
        report = session.get(Report, report_id)
        assert report is not None
        artifact = session.get(Artifact, report.html_artifact_id)
        assert artifact is not None
        artifact.content_expires_at = datetime.now(UTC) - timedelta(seconds=1)
        html_artifact_id = artifact.id

    expired = client.get("/sample-report")
    assert expired.status_code == 200
    assert expired.headers["x-agentproof-sample-report"] == "unavailable"
    assert "样例报告尚不可用" in expired.text
    assert "NEEDS_REVIEW" not in expired.text

    with SessionLocal.begin() as session:
        artifact = session.get(Artifact, html_artifact_id)
        assert artifact is not None
        artifact.content_expires_at = datetime.now(UTC) + timedelta(days=1)
        store = LocalArtifactStore(settings.artifact_root)
        content_path = store._target_for_uri(  # noqa: SLF001 - intentional tamper test
            artifact.storage_uri,
            expected_sha256=artifact.sha256,
        )
    content_path.write_bytes(b"tampered private report content")

    corrupt = client.get("/sample-report")
    assert corrupt.status_code == 200
    assert corrupt.headers["x-agentproof-sample-report"] == "unavailable"
    assert "样例报告尚不可用" in corrupt.text
    assert "tampered private report content" not in corrupt.text

    with SessionLocal.begin() as session:
        old_html_artifact = session.get(Artifact, html_artifact_id)
        assert old_html_artifact is not None
        old_html_artifact.content_expires_at = datetime.now(UTC) - timedelta(seconds=1)

    replacement, _ = asyncio.run(
        run_day7_demo(
            acknowledge_synthetic_fixture_review=True,
            fixture_reviewer_actor_id=TEST_ONLY_REVIEWER_ACTOR_ID,
            repetitions=4,
            generation_id="replacement-after-expiry",
            output_root=tmp_path / "replacement-evidence",
            settings=settings,
        )
    )
    assert replacement["candidate"]["report_id"] != str(report_id)
    assert replacement["sample_report_publication"]["status"] == "PUBLISHED"
    reissued = client.get("/sample-report")
    assert reissued.status_code == 200
    assert reissued.headers["x-agentproof-sample-report"] == "available"
    assert b"Fully synthetic sample" in reissued.content
    with SessionLocal() as session:
        assert (
            session.scalar(select(func.count()).select_from(SampleReportPublication))
            == 2
        )


def test_self_signed_go_and_paired_change_forgery_is_rejected(
    tmp_path: Path,
) -> None:
    settings = _settings(tmp_path)
    evidence, _ = asyncio.run(
        run_day7_demo(
            acknowledge_synthetic_fixture_review=True,
            fixture_reviewer_actor_id=TEST_ONLY_REVIEWER_ACTOR_ID,
            repetitions=4,
            output_root=tmp_path / "semantic-forgery-evidence",
            settings=settings,
        )
    )
    source_report_id = uuid.UUID(evidence["candidate"]["report_id"])
    judge_runtime = build_judge_runtime(settings)

    for tamper in ("go", "paired_changes"):
        forged_report_id = _insert_self_signed_semantic_forgery(
            source_report_id,
            settings=settings,
            tamper=tamper,
        )
        with SessionLocal.begin() as session:
            with pytest.raises(
                SampleReportPublicationError,
                match="ReportDocument does not match frozen database facts",
            ):
                publish_builtin_sample_report(
                    session,
                    report_id=forged_report_id,
                    artifact_store=LocalArtifactStore(settings.artifact_root),
                    agentproof_code_sha=settings.agentproof_code_sha,
                    agentproof_image_digest=settings.agentproof_image_digest,
                    judge_provider=judge_runtime.provider_name,
                    judge_model=judge_runtime.model_name,
                    actor_id="self-signed-semantic-forger",
                    request_id=f"self-signed-{tamper}-attempt",
                )


def test_ordinary_api_has_no_sample_publication_write_route(client) -> None:
    response = client.post(
        "/v1/sample-report-publications",
        json={"report_id": str(uuid.uuid4())},
        headers={"Idempotency-Key": "forged-sample-publication"},
    )

    assert response.status_code == 404


def test_sample_loader_fails_closed_on_manifest_or_artifact_metadata_drift(
    client,
    tmp_path: Path,
    monkeypatch,
) -> None:
    settings = _settings(tmp_path)
    evidence, _ = asyncio.run(
        run_day7_demo(
            acknowledge_synthetic_fixture_review=True,
            fixture_reviewer_actor_id=TEST_ONLY_REVIEWER_ACTOR_ID,
            repetitions=4,
            output_root=tmp_path / "manifest-evidence",
            settings=settings,
        )
    )
    report_id = uuid.UUID(evidence["candidate"]["report_id"])
    monkeypatch.setattr("agentproof.api.routes.ui.get_settings", lambda: settings)

    with SessionLocal.begin() as session:
        publication = session.scalar(
            select(SampleReportPublication).where(
                SampleReportPublication.report_id == report_id
            )
        )
        report = session.get(Report, report_id)
        assert publication is not None
        assert report is not None
        html_artifact = session.get(Artifact, report.html_artifact_id)
        assert html_artifact is not None
        html_artifact.size_bytes += 1

    metadata_drift = client.get("/sample-report")
    assert metadata_drift.status_code == 200
    assert metadata_drift.headers["x-agentproof-sample-report"] == "unavailable"

    with SessionLocal.begin() as session:
        report = session.get(Report, report_id)
        assert report is not None
        html_artifact = session.get(Artifact, report.html_artifact_id)
        assert html_artifact is not None
        html_artifact.size_bytes -= 1

    restored = client.get("/sample-report")
    assert restored.headers["x-agentproof-sample-report"] == "available"

    with SessionLocal.begin() as session:
        report = session.get(Report, report_id)
        assert report is not None
        run = session.get(EvaluationRun, report.run_id)
        assert run is not None
        test_case = session.scalar(
            select(CaseRecord)
            .where(CaseRecord.golden_set_version_id == run.golden_set_version_id)
            .order_by(CaseRecord.stable_key)
            .limit(1)
        )
        assert test_case is not None
        original_task = dict(test_case.task)
        test_case.task = {**original_task, "attacker_controlled": True}
        tampered_case_id = test_case.id

    with SessionLocal.begin() as session:
        with pytest.raises(SampleReportPublicationError, match="fixture derivation"):
            publish_builtin_sample_report(
                session,
                report_id=report_id,
                artifact_store=LocalArtifactStore(settings.artifact_root),
                agentproof_code_sha=settings.agentproof_code_sha,
                agentproof_image_digest=settings.agentproof_image_digest,
                judge_provider=settings.judge_provider,
                judge_model=settings.judge_model,
                actor_id="forged-api-user",
                request_id="forged-golden-publication-attempt",
            )

    golden_drift = client.get("/sample-report")
    assert golden_drift.status_code == 200
    assert golden_drift.headers["x-agentproof-sample-report"] == "unavailable"

    with SessionLocal.begin() as session:
        test_case = session.get(CaseRecord, tampered_case_id)
        assert test_case is not None
        test_case.task = original_task

    golden_restored = client.get("/sample-report")
    assert golden_restored.headers["x-agentproof-sample-report"] == "available"

    # Even a direct application insert cannot bind a publication to the wrong
    # baseline/candidate pair; the database trigger enforces the full relation.
    with pytest.raises(IntegrityError, match="does not match"):
        with SessionLocal.begin() as session:
            publication = session.scalar(
                select(SampleReportPublication).where(
                    SampleReportPublication.report_id == report_id
                )
            )
            assert publication is not None
            forged_manifest = {
                "schema_version": "agentproof.sample-report-publication.v1",
                "forged": True,
            }
            session.add(
                SampleReportPublication(
                    workspace_id=publication.workspace_id,
                    report_id=publication.report_id,
                    comparison_id=publication.comparison_id,
                    baseline_run_id=publication.candidate_run_id,
                    candidate_run_id=publication.candidate_run_id,
                    manifest=forged_manifest,
                    manifest_sha256=canonical_sha256(forged_manifest),
                    published_by="ordinary-api-user",
                )
            )
            session.flush()

    # The database trigger proves the trust-root row cannot be rewritten by an
    # application session after publication.
    with pytest.raises(IntegrityError, match="append-only"):
        with SessionLocal.begin() as session:
            publication = session.scalar(
                select(SampleReportPublication).where(
                    SampleReportPublication.report_id == report_id
                )
            )
            assert publication is not None
            publication.manifest_sha256 = "0" * 64
            session.flush()
