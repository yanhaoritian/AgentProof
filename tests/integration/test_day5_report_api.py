from __future__ import annotations

import hashlib
import json
import os
import re
import uuid
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import timedelta
from pathlib import Path
from threading import Barrier

import pytest
from sqlalchemy import select

from agentproof.api.schemas.reports import ReportShareCreate
from agentproof.application.artifacts import register_artifact
from agentproof.application.report_access import ReportWriteResult, create_report_share
from agentproof.config import Settings
from agentproof.domain.enums import GateDecision, GateReasonCode
from agentproof.infrastructure.artifacts import LocalArtifactStore
from agentproof.infrastructure.db.models import (
    ApiIdempotencyKey,
    Artifact,
    AuditLog,
    Comparison,
    EvaluationRun,
    Project,
    Report,
    ReportShare,
)
from agentproof.infrastructure.db.session import SessionLocal
from agentproof.seed_demo import seed_demo
from agentproof.services.reporting import (
    JudgeCalibration,
    ReportDocument,
    ReportMetrics,
    ReportPair,
    ReportPairedChanges,
    ReportRate,
    ReportRiskSummary,
    ReportScope,
    report_checksum,
    report_csv_bytes,
    report_html_bytes,
    report_json_bytes,
)


pytestmark = pytest.mark.integration


@dataclass(frozen=True, slots=True)
class SeededReport:
    workspace_id: uuid.UUID
    comparison_id: uuid.UUID
    report_id: uuid.UUID
    artifacts: dict[str, uuid.UUID]
    contents: dict[str, bytes]


def _rate(numerator: int, denominator: int) -> ReportRate:
    return ReportRate(
        numerator=numerator,
        denominator=denominator,
        value=numerator / denominator if denominator else 0.0,
    )


def _document(*, project_id: uuid.UUID, run_id: uuid.UUID) -> ReportDocument:
    return ReportDocument(
        decision=GateDecision.NEEDS_REVIEW,
        confidence="LOW",
        gate_reasons=(GateReasonCode.JUDGE_RELIABILITY_INSUFFICIENT,),
        scope=ReportScope(
            project_id=str(project_id),
            run_id=str(run_id),
            target_version="candidate-v2",
            baseline_version="baseline-v1",
            golden_set_version="golden-v1",
            valid_cases=2,
            invalid_cases=0,
            inconclusive_cases=0,
        ),
        metrics=ReportMetrics(
            total_cases=2,
            passed_cases=1,
            failed_cases=1,
            target_error_cases=0,
            target_timeout_cases=0,
            evaluator_error_cases=0,
            ambiguous_delivery_cases=0,
            skipped_cases=0,
            cancelled_cases=0,
            overall_pass_rate=_rate(1, 2),
            critical_case_pass_rate=_rate(1, 1),
            infra_error_rate=_rate(0, 2),
        ),
        risk_summary=ReportRiskSummary(
            confirmed_critical_failures=0,
            critical_regressions=0,
            unresolved_human_disagreements=0,
            diagnosis_reason_counts={"WRONG_TOOL": 1},
        ),
        paired_changes=ReportPairedChanges(
            regressed=(
                ReportPair(
                    stable_key="<script>window.synthetic_xss=true</script>",
                    baseline_outcome="PASS",
                    candidate_outcome="FAIL",
                    severity="HIGH",
                ),
            ),
            raw_pair_counts={"regressed": 1, "intersection": 2},
        ),
        judge_calibration=JudgeCalibration(
            status="NOT_MEASURED",
            labelled_cases=0,
            reliability_sufficient=False,
            methodology_note="No independent labelled calibration set has been measured.",
        ),
        methodology={"gate_engine": "deterministic", "api_key": "[REDACTED]"},
        limitations=("Judge agreement has not been measured.",),
        artifact_hashes={"golden_set": "a" * 64},
    )


def _settings(tmp_path: Path) -> Settings:
    return Settings(
        database_url=os.environ["DATABASE_URL"],
        artifact_root=tmp_path / "day5-report-artifacts",
        public_base_url="https://reports.invalid/base",
        share_link_ttl_hours=48,
    )


def _seed_report(settings: Settings) -> SeededReport:
    store = LocalArtifactStore(settings.artifact_root)
    with SessionLocal.begin() as session:
        seeded = seed_demo(session)
        project_id = uuid.UUID(seeded.project_id)
        project = session.get(Project, project_id)
        assert project is not None
        baseline = EvaluationRun(
            project_id=project.id,
            golden_set_version_id=uuid.UUID(seeded.golden_set_version_id),
            target_version_id=uuid.UUID(seeded.target_version_id),
            state="COMPLETED",
            mode="DEMO",
            limits={"max_cases": 2},
            gate_policy={"overall_pass_rate": 0.9},
            frozen_snapshot={"contract_sha256": "1" * 64},
            summary={},
        )
        session.add(baseline)
        session.flush()
        candidate = EvaluationRun(
            project_id=project.id,
            golden_set_version_id=uuid.UUID(seeded.golden_set_version_id),
            target_version_id=uuid.UUID(seeded.faulty_target_version_id),
            baseline_run_id=baseline.id,
            state="COMPLETED",
            mode="DEMO",
            limits={"max_cases": 2},
            gate_policy={"overall_pass_rate": 0.9},
            frozen_snapshot={"contract_sha256": "1" * 64},
            summary={},
        )
        session.add(candidate)
        session.flush()
        comparison = Comparison(
            workspace_id=project.workspace_id,
            project_id=project.id,
            baseline_run_id=baseline.id,
            candidate_run_id=candidate.id,
            comparison_version="stable-key-v1",
            strictly_comparable=True,
            baseline_frozen_hashes={"contract": "1" * 64},
            candidate_frozen_hashes={"contract": "1" * 64},
            comparability_reasons=[],
            paired_case_count=2,
            baseline_only_case_count=0,
            candidate_only_case_count=0,
            raw_pair_counts={"regressed": 1, "pass_to_pass": 1},
            categories={"regressed": ["synthetic_case"]},
            statistics={"sample_count": 2},
        )
        session.add(comparison)
        session.flush()

        document = _document(project_id=project.id, run_id=candidate.id)
        contents = {
            "json": report_json_bytes(document),
            "html": report_html_bytes(document),
            "csv": report_csv_bytes(document),
        }
        mime_types = {
            "json": "application/json",
            "html": "text/html; charset=utf-8",
            "csv": "text/csv; charset=utf-8",
        }
        artifact_ids: dict[str, uuid.UUID] = {}
        artifact_digests: dict[str, str] = {}
        for artifact_format, content in contents.items():
            stored = store.put_bytes(
                kind=f"report-{artifact_format}",
                content=content,
                mime_type=mime_types[artifact_format],
            )
            artifact = register_artifact(
                session,
                workspace_id=project.workspace_id,
                stored=stored,
                actor_id="day5-report-worker",
                request_id="day5-report-seed",
            )
            artifact_ids[artifact_format] = artifact.id
            artifact_digests[artifact_format] = artifact.sha256

        payload = document.model_dump(mode="json")
        report = Report(
            workspace_id=project.workspace_id,
            run_id=candidate.id,
            comparison_id=comparison.id,
            decision=document.decision.value,
            confidence=document.confidence,
            gate_reasons=[reason.value for reason in document.gate_reasons],
            scope=payload["scope"],
            metrics=payload["metrics"],
            risk_summary=payload["risk_summary"],
            paired_changes=payload["paired_changes"],
            judge_calibration=payload["judge_calibration"],
            methodology=payload["methodology"],
            limitations=payload["limitations"],
            artifact_hashes={
                **payload["artifact_hashes"],
                **{
                    f"report_{artifact_format}": digest
                    for artifact_format, digest in artifact_digests.items()
                },
            },
            json_artifact_id=artifact_ids["json"],
            html_artifact_id=artifact_ids["html"],
            csv_artifact_id=artifact_ids["csv"],
            checksum=report_checksum(document),
            report_version=document.report_version,
        )
        session.add(report)
        session.flush()
        return SeededReport(
            workspace_id=project.workspace_id,
            comparison_id=comparison.id,
            report_id=report.id,
            artifacts=artifact_ids,
            contents=contents,
        )


def test_report_and_comparison_reads_and_sha_verified_downloads(
    client, tmp_path, monkeypatch
) -> None:
    settings = _settings(tmp_path)
    monkeypatch.setattr("agentproof.api.routes.reports.get_settings", lambda: settings)
    seeded = _seed_report(settings)

    comparison = client.get(f"/v1/comparisons/{seeded.comparison_id}")
    assert comparison.status_code == 200, comparison.text
    assert comparison.json()["paired_case_count"] == 2
    assert comparison.headers["cache-control"] == "no-store"

    report = client.get(f"/v1/reports/{seeded.report_id}")
    assert report.status_code == 200, report.text
    assert report.json()["decision"] == "NEEDS_REVIEW"
    assert report.json()["available_formats"] == ["json", "html", "csv"]
    assert "storage_uri" not in report.text
    assert str(settings.artifact_root) not in report.text
    assert report.headers["referrer-policy"] == "no-referrer"

    for artifact_format, expected in seeded.contents.items():
        download = client.get(
            f"/v1/reports/{seeded.report_id}/download",
            params={"format": artifact_format},
        )
        assert download.status_code == 200, download.text
        assert download.content == expected
        assert download.headers["cache-control"] == "no-store"
        assert download.headers["x-content-type-options"] == "nosniff"
        assert download.headers["content-disposition"] == (
            f'attachment; filename="agentproof-report-{seeded.report_id}.{artifact_format}"'
        )
        if artifact_format == "html":
            assert "default-src 'none'" in download.headers["content-security-policy"]

    invalid_format = client.get(
        f"/v1/reports/{seeded.report_id}/download",
        params={"format": "pdf"},
    )
    assert invalid_format.status_code == 422

    with SessionLocal() as session:
        artifact = session.get(Artifact, seeded.artifacts["html"])
        assert artifact is not None
        relative = artifact.storage_uri.removeprefix("artifact://")
    (settings.artifact_root / relative).write_bytes(b"tampered synthetic artifact")
    corrupt = client.get(
        f"/v1/reports/{seeded.report_id}/download",
        params={"format": "html"},
    )
    assert corrupt.status_code == 409
    assert "artifact://" not in corrupt.text
    assert str(settings.artifact_root) not in corrupt.text


def test_share_token_is_reconstructed_on_replay_and_never_persisted_plaintext(
    client, tmp_path, monkeypatch
) -> None:
    settings = _settings(tmp_path)
    monkeypatch.setattr("agentproof.api.routes.reports.get_settings", lambda: settings)
    seeded = _seed_report(settings)
    headers = {
        "Idempotency-Key": "day5-share-create",
        "X-Actor-Id": "release-owner",
        "X-Request-Id": "request-day5-share",
    }
    created = client.post(
        f"/v1/reports/{seeded.report_id}/shares",
        headers=headers,
        json={"ttl_hours": 24},
    )
    assert created.status_code == 201, created.text
    body = created.json()
    token = body["share_token"]
    assert body["token_returned"] is True
    assert re.fullmatch(r"[A-Za-z0-9_-]{64}", token)
    assert body["share_url"].endswith(f"/share/reports/{token}")
    assert created.headers["cache-control"] == "no-store"

    digest = hashlib.sha256(token.encode("ascii")).hexdigest()
    with SessionLocal() as session:
        share = session.get(ReportShare, body["id"])
        assert share is not None
        assert share.token_sha256 == digest
        assert token not in json.dumps(share.audit_metadata)
        stored = session.scalar(
            select(ApiIdempotencyKey).where(
                ApiIdempotencyKey.route_key
                == f"POST /v1/reports/{seeded.report_id}/shares"
            )
        )
        assert stored is not None
        assert token not in json.dumps(stored.response_json)
        assert digest not in json.dumps(stored.response_json)
        audit = session.scalar(
            select(AuditLog).where(
                AuditLog.entity_id == share.id,
                AuditLog.action == "report_share.created",
            )
        )
        assert audit is not None
        assert token not in json.dumps(audit.details)
        assert digest not in json.dumps(audit.details)

    replay = client.post(
        f"/v1/reports/{seeded.report_id}/shares",
        headers=headers,
        json={"ttl_hours": 24},
    )
    assert replay.status_code == 201
    assert replay.headers["idempotency-replayed"] == "true"
    assert replay.json()["id"] == body["id"]
    assert replay.json() == body

    conflict = client.post(
        f"/v1/reports/{seeded.report_id}/shares",
        headers=headers,
        json={"ttl_hours": 12},
    )
    assert conflict.status_code == 409
    too_long = client.post(
        f"/v1/reports/{seeded.report_id}/shares",
        headers={**headers, "Idempotency-Key": "day5-share-too-long"},
        json={"ttl_hours": 49},
    )
    assert too_long.status_code == 422
    invalid_header = client.post(
        f"/v1/reports/{seeded.report_id}/shares",
        headers={**headers, "Idempotency-Key": "x" * 201},
        json={"ttl_hours": 24},
    )
    assert invalid_header.status_code == 422
    assert "x" * 201 not in invalid_header.text
    validation_secret = "sk-proj-syntheticvalidationsecret"
    invalid_body = client.post(
        f"/v1/reports/{seeded.report_id}/shares",
        headers={**headers, "Idempotency-Key": "day5-share-invalid-body"},
        json={"ttl_hours": validation_secret},
    )
    assert invalid_body.status_code == 422
    assert invalid_body.json() == {"detail": "request validation failed"}
    assert validation_secret not in invalid_body.text
    assert invalid_body.headers["cache-control"] == "no-store"


def test_public_share_is_read_only_and_revocation_errors_do_not_reveal_existence(
    client, tmp_path, monkeypatch
) -> None:
    settings = _settings(tmp_path)
    monkeypatch.setattr("agentproof.api.routes.reports.get_settings", lambda: settings)
    seeded = _seed_report(settings)
    create_headers = {
        "Idempotency-Key": "day5-public-share",
        "X-Actor-Id": "release-owner",
    }
    created = client.post(
        f"/v1/reports/{seeded.report_id}/shares",
        headers=create_headers,
        json={"ttl_hours": 1},
    )
    assert created.status_code == 201, created.text
    share_id = created.json()["id"]
    token = created.json()["share_token"]

    public = client.get(f"/share/reports/{token}")
    assert public.status_code == 200, public.text
    assert public.headers["cache-control"] == "no-store"
    assert public.headers["referrer-policy"] == "no-referrer"
    assert public.headers["x-content-type-options"] == "nosniff"
    assert "frame-ancestors 'none'" in public.headers["content-security-policy"]
    assert "<script>" not in public.text.lower()
    assert "&lt;script&gt;" in public.text.lower()
    assert token not in public.text
    assert "artifact://" not in public.text
    with SessionLocal() as session:
        share = session.get(ReportShare, share_id)
        assert share is not None
        assert share.access_count == 0
        assert share.last_accessed_at is None

    revoke_body = {
        "action": "revoke",
        "reason": "Authorization: Bearer synthetic-secret-value",
    }
    revoke_headers = {
        "Idempotency-Key": "day5-share-revoke",
        "X-Actor-Id": "release-owner",
        "X-Request-Id": "request-day5-revoke",
    }
    revoked = client.post(
        f"/v1/report-shares/{share_id}/revoke",
        headers=revoke_headers,
        json=revoke_body,
    )
    assert revoked.status_code == 200, revoked.text
    assert revoked.json()["state"] == "REVOKED"
    replay = client.post(
        f"/v1/report-shares/{share_id}/revoke",
        headers=revoke_headers,
        json=revoke_body,
    )
    assert replay.status_code == 200
    assert replay.headers["idempotency-replayed"] == "true"
    with SessionLocal() as session:
        share = session.get(ReportShare, share_id)
        assert share is not None
        assert share.revoke_reason == "Authorization: [REDACTED]"
        audits = list(
            session.scalars(
                select(AuditLog).where(
                    AuditLog.entity_id == share.id,
                    AuditLog.action == "report_share.revoked",
                )
            )
        )
        assert len(audits) == 1
        assert audits[0].before_state == "ACTIVE"
        assert audits[0].after_state == "REVOKED"
        assert "synthetic-secret-value" not in json.dumps(audits[0].details)

    expired = client.post(
        f"/v1/reports/{seeded.report_id}/shares",
        headers={
            "Idempotency-Key": "day5-expired-share",
            "X-Actor-Id": "release-owner",
        },
        json={"ttl_hours": 1},
    )
    assert expired.status_code == 201, expired.text
    expired_token = expired.json()["share_token"]
    with SessionLocal.begin() as session:
        expired_share = session.get(ReportShare, expired.json()["id"])
        assert expired_share is not None
        expired_share.expires_at = expired_share.created_at + timedelta(microseconds=1)

    unknown_token = "A" * 64
    invalid_responses = [
        client.get(f"/share/reports/{token}"),
        client.get(f"/share/reports/{expired_token}"),
        client.get(f"/share/reports/{unknown_token}"),
        client.get("/share/reports/not-a-valid-token"),
    ]
    assert {response.status_code for response in invalid_responses} == {404}
    assert len({response.text for response in invalid_responses}) == 1
    for response, secret_value in zip(
        invalid_responses,
        (token, expired_token, unknown_token, "not-a-valid-token"),
        strict=True,
    ):
        assert secret_value not in response.text
        assert response.headers["cache-control"] == "no-store"
        assert response.headers["referrer-policy"] == "no-referrer"


def test_concurrent_share_create_replays_one_resource_without_persisting_token(
    tmp_path,
) -> None:
    settings = _settings(tmp_path)
    seeded = _seed_report(settings)
    start = Barrier(2)

    def invoke() -> ReportWriteResult:
        start.wait(timeout=5)
        with SessionLocal.begin() as session:
            return create_report_share(
                session,
                report_id=seeded.report_id,
                command=ReportShareCreate(ttl_hours=24),
                settings=settings,
                idempotency_key="day5-concurrent-share",
                actor_id="release-owner",
                request_id="request-day5-concurrent",
            )

    with ThreadPoolExecutor(max_workers=2) as executor:
        results = list(executor.map(lambda _index: invoke(), range(2)))

    assert sum(result.replayed for result in results) == 1
    assert results[0].response == results[1].response
    token = results[0].response["share_token"]
    assert isinstance(token, str) and len(token) == 64
    with SessionLocal() as session:
        shares = list(
            session.scalars(
                select(ReportShare).where(ReportShare.report_id == seeded.report_id)
            )
        )
        idempotency_rows = list(
            session.scalars(
                select(ApiIdempotencyKey).where(
                    ApiIdempotencyKey.route_key
                    == f"POST /v1/reports/{seeded.report_id}/shares",
                    ApiIdempotencyKey.idempotency_key == "day5-concurrent-share",
                )
            )
        )
        assert len(shares) == 1
        assert len(idempotency_rows) == 1
        assert token not in json.dumps(idempotency_rows[0].response_json)
