from __future__ import annotations

import asyncio
import io
import json
import uuid
import zipfile
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import func, select, text
from sqlalchemy.exc import DBAPIError

from agentproof.adapters.llm.source_review import build_source_review_descriptor
from agentproof.application import source_audit_processor as processor
from agentproof.application.source_audits import get_source_audit
from agentproof.config import get_settings
from agentproof.domain.source_bundle import SourceFinding
from agentproof.infrastructure.db.models import Artifact, AuditLog, Job, SourceAudit, SourceAuditRound
from agentproof.infrastructure.db.session import SessionLocal
from agentproof.infrastructure.jobs.postgres_queue import recover_expired_leases, release_due_retries
from agentproof.services.source_audit_plan import SOURCE_AUDIT_LIMITS
from agentproof.security.source_archive import MAX_ARCHIVE_BYTES
from agentproof.services.source_review import SOURCE_REVIEW_VERSION, SourceReviewError, SourceReviewResponse


pytestmark = pytest.mark.integration


@pytest.fixture(autouse=True)
def source_settings(monkeypatch, tmp_path):
    settings = get_settings()
    monkeypatch.setattr(settings, "source_audit_enabled", True)
    monkeypatch.setattr(settings, "artifact_root", tmp_path / "artifacts")
    monkeypatch.setattr(settings, "control_evaluator_mode", "template")
    yield settings


def archive_bytes(content="def calculate(value):\n    return value + 1\n", path="main.py"):
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr(path, content)
        archive.writestr("README.md", "Synthetic arithmetic helper.\n")
    return buffer.getvalue()


def upload(client, *, data=None, key="synthetic-source-upload", consent=True):
    headers = {"Content-Type": "application/zip", "Idempotency-Key": key}
    if consent:
        headers["X-Source-Consent"] = "screened-source-ai-v1"
    return client.post("/v1/source-audits", content=data if data is not None else archive_bytes(), headers=headers)


class SyntheticProvider:
    def __init__(self, settings, *, fail=False, malformed=False):
        self.descriptor = build_source_review_descriptor(settings)
        self.calls = []
        self.fail = fail
        self.malformed = malformed

    async def review(self, request):
        self.calls.append(request)
        if self.fail:
            raise SourceReviewError("SOURCE_REVIEW_HTTP_ERROR")
        evidence = request.chunks[0].evidence_id
        if self.malformed:
            evidence = "invented"
        findings = []
        if request.phase == "reading":
            findings = [SourceFinding(finding_id="synthetic-finding", origin="ai", category="STATIC_RISK", severity="low", summary="Synthetic review hypothesis.", recommendation="Review the arithmetic contract.", evidence_ids=[evidence], rule_id=SOURCE_REVIEW_VERSION, verification="suspected")]
        elif request.findings:
            findings = [f.model_copy(update={"verification": "dismissed"}) for f in request.findings]
        return SourceReviewResponse(business_summary="Synthetic arithmetic helper.", business_summary_evidence_ids=[evidence], findings=findings, review_complete=True, usage_input_tokens=100, usage_output_tokens=50)


def drive(provider, limit=8):
    for _ in range(limit):
        if not asyncio.run(processor.process_one_source_audit_job(owner="worker-source-test", settings=get_settings(), provider=provider)):
            return
    pytest.fail("source audit did not converge")


def test_upload_review_refute_report_and_idempotency(client, source_settings):
    response = upload(client)
    assert response.status_code == 202, response.text
    audit_id = response.json()["id"]
    replay = upload(client)
    assert replay.status_code == 202 and replay.headers["Idempotency-Replayed"] == "true"
    assert replay.json()["id"] == audit_id
    assert upload(client, data=archive_bytes("x = 9\n")).status_code == 409
    provider = SyntheticProvider(source_settings)
    drive(provider)
    progress = client.get(f"/v1/source-audits/{audit_id}").json()
    assert progress["status"] == "COMPLETED", progress
    assert progress["completed_rounds"] == 2
    report = client.get(f"/v1/source-audits/{audit_id}/report").json()
    assert report["dynamic_tests"] == "NOT_EXECUTED"
    assert report["decision"] == "NEEDS_REVIEW"
    assert report["findings"][0]["verification"] == "dismissed"
    assert report["coverage"]["unread_chunks"] == []
    assert report["methodology"]["actual_input_tokens"] == 200
    with SessionLocal() as session:
        assert session.scalar(select(func.count()).select_from(SourceAudit)) == 1
        receipts = list(session.scalars(select(SourceAuditRound)))
        assert len(receipts) == 4
        assert {r.event_kind for r in receipts} == {"reserved", "completed"}
        assert session.scalar(select(AuditLog.id).where(AuditLog.action == "source_audit.call_reserved"))
        assert all(a.kind != "source_zip" for a in session.scalars(select(Artifact)))


def test_multiple_read_batches_reuse_local_ai_ids_without_losing_findings(client, source_settings):
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        for index in range(6):
            archive.writestr(f"module_{index}.py", f"def calculate_{index}(value):\n    return value + {index}\n")

    class BatchLocalIdProvider(SyntheticProvider):
        async def review(self, request):
            self.calls.append(request)
            evidence = request.chunks[0].evidence_id
            if request.phase == "reading":
                findings = [SourceFinding(
                    finding_id="ai-001", origin="ai", category="STATIC_RISK", severity="low",
                    summary="Synthetic hypothesis for this source batch.",
                    recommendation="Check the arithmetic requirement for this module.",
                    evidence_ids=[evidence], rule_id=SOURCE_REVIEW_VERSION, verification="suspected",
                )]
            else:
                findings = [f.model_copy(update={"verification": "dismissed"}) for f in request.findings]
            return SourceReviewResponse(
                business_summary="Synthetic arithmetic modules.", business_summary_evidence_ids=[evidence],
                findings=findings, review_complete=True, usage_input_tokens=100, usage_output_tokens=50,
            )

    response = upload(client, data=buffer.getvalue(), key="source-multiple-batches")
    assert response.status_code == 202
    audit_id = response.json()["id"]
    provider = BatchLocalIdProvider(source_settings)
    drive(provider)
    assert [call.phase for call in provider.calls] == ["reading", "reading", "reviewing"]
    report = client.get(f"/v1/source-audits/{audit_id}/report").json()
    assert report["methodology"]["stop_reason"] == "REVIEW_FINISHED"
    assert report["coverage"]["reviewed_chunks"] == report["coverage"]["total_chunks"] == 6
    assert len(report["findings"]) == 2
    identifiers = {finding["finding_id"] for finding in report["findings"]}
    assert len(identifiers) == 2 and all(identifier.startswith("AI-") for identifier in identifiers)
    assert all(finding["verification"] == "dismissed" for finding in report["findings"])
    assert {f.finding_id for f in provider.calls[-1].findings} == identifiers
    with SessionLocal() as session:
        receipts = list(session.scalars(select(SourceAuditRound).where(SourceAuditRound.audit_id == uuid.UUID(audit_id))))
        assert len(receipts) == 6


@pytest.mark.parametrize("reason", ["secret", "traversal", "consent"])
def test_rejected_upload_is_audited_without_artifacts(client, reason):
    data = archive_bytes("password = 'synthetic-value'\n") if reason == "secret" else archive_bytes(path="../main.py") if reason == "traversal" else archive_bytes()
    response = upload(client, data=data, consent=reason != "consent")
    assert response.status_code == 400
    assert "synthetic-value" not in response.text
    with SessionLocal() as session:
        assert session.scalar(select(func.count()).select_from(Artifact)) == 0
        assert session.scalar(select(func.count()).select_from(SourceAudit)) == 0
        assert session.scalar(select(AuditLog.id).where(AuditLog.action == "source_audit.upload_rejected"))


@pytest.mark.parametrize("malformed", [False, True])
def test_provider_failure_cannot_be_success_or_retried(client, source_settings, malformed):
    audit_id = upload(client).json()["id"]
    provider = SyntheticProvider(source_settings, fail=not malformed, malformed=malformed)
    drive(provider)
    assert len(provider.calls) == 1
    report = client.get(f"/v1/source-audits/{audit_id}/report").json()
    assert report["coverage"]["reviewed_chunks"] == 0
    assert report["findings"] == []
    assert report["methodology"]["usage_status"] == "NOT_MEASURED"


def test_crash_after_reservation_does_not_resend(client, source_settings):
    audit_id = upload(client).json()["id"]
    provider = SyntheticProvider(source_settings)
    job_id, payload = processor._lease("worker-source-crash")
    call = processor._prepare(job_id, payload, "worker-source-crash", source_settings, provider.descriptor)
    assert call
    with SessionLocal.begin() as session:
        future = datetime.now(UTC) + timedelta(minutes=3)
        assert recover_expired_leases(session, scheduler_id="scheduler-source-test", now=future) == 1
        release_due_retries(session, scheduler_id="scheduler-source-test", now=future)
        # Due time is the test clock. Re-enable claim using the current clock.
        job = session.get(Job, job_id)
        job.run_after = datetime.now(UTC)
    drive(provider)
    assert provider.calls == []
    report = client.get(f"/v1/source-audits/{audit_id}/report").json()
    assert report["methodology"]["stop_reason"] == "AMBIGUOUS_MODEL_CALL"


def test_cancel_prevents_call_and_preserves_partial_report(client, source_settings):
    audit_id = upload(client).json()["id"]
    path = f"/v1/source-audits/{audit_id}/cancel"
    response = client.post(path, json={}, headers={"Idempotency-Key": "source-cancel"})
    assert response.status_code == 200, response.text
    assert response.json()["status"] == "CANCELLED"
    assert client.post(path, json={}, headers={"Idempotency-Key": "source-cancel"}).json() == response.json()
    provider = SyntheticProvider(source_settings)
    drive(provider)
    assert provider.calls == []
    assert client.get(f"/v1/source-audits/{audit_id}/report").json()["methodology"]["stop_reason"] == "CANCELLED"


@pytest.mark.parametrize("limit_key,value,reason", [("budget_units", 1, "BUDGET_LIMIT"), ("max_rounds", 1, "ROUND_LIMIT"), ("wall_seconds", 0, "TIME_LIMIT")])
def test_hard_limits_stop_and_report(client, source_settings, monkeypatch, limit_key, value, reason):
    monkeypatch.setitem(SOURCE_AUDIT_LIMITS, limit_key, value)
    audit_id = upload(client).json()["id"]
    provider = SyntheticProvider(source_settings)
    drive(provider)
    report = client.get(f"/v1/source-audits/{audit_id}/report").json()
    assert report["methodology"]["stop_reason"] == reason
    assert len(provider.calls) <= 1


def test_database_rejects_frozen_input_and_receipt_changes(client, source_settings):
    audit_id = uuid.UUID(upload(client).json()["id"])
    with pytest.raises(DBAPIError), SessionLocal.begin() as session:
        audit = get_source_audit(session, audit_id, lock=True)
        audit.archive_sha256 = "a" * 64
        session.flush()
    provider = SyntheticProvider(source_settings)
    drive(provider)
    with pytest.raises(DBAPIError), SessionLocal.begin() as session:
        receipt = session.scalar(select(SourceAuditRound))
        receipt.reserved_units += 1
        session.flush()
    with pytest.raises(DBAPIError), SessionLocal.begin() as session:
        audit = get_source_audit(session, audit_id, lock=True)
        audit.stop_reason = "forged"
        session.flush()


def test_upload_disabled_and_wrong_origin(client, source_settings, monkeypatch):
    response = client.post("/v1/source-audits", content=archive_bytes(), headers={"Content-Type": "application/zip", "Idempotency-Key": "source-origin", "Origin": "https://untrusted.invalid"})
    assert response.status_code == 403
    monkeypatch.setattr(source_settings, "source_audit_enabled", False)
    assert upload(client).status_code == 404


def test_snapshot_retention_denies_reads_and_stops_worker(client, source_settings):
    audit_id = uuid.UUID(upload(client).json()["id"])
    with SessionLocal.begin() as session:
        audit = get_source_audit(session, audit_id)
        artifact = session.get(Artifact, audit.snapshot_artifact_id)
        artifact.content_expires_at = datetime.now(UTC) - timedelta(seconds=1)
    provider = SyntheticProvider(source_settings)
    drive(provider)
    assert provider.calls == []
    progress = client.get(f"/v1/source-audits/{audit_id}").json()
    assert progress["status"] == "FAILED"
    assert progress["stop_reason"] == "SOURCE_CONTENT_UNAVAILABLE"


def test_cancel_remains_possible_when_snapshot_expired(client):
    audit_id = uuid.UUID(upload(client).json()["id"])
    with SessionLocal.begin() as session:
        audit = get_source_audit(session, audit_id)
        session.get(Artifact, audit.snapshot_artifact_id).content_expires_at = datetime.now(UTC) - timedelta(seconds=1)
    response = client.post(f"/v1/source-audits/{audit_id}/cancel", json={}, headers={"Idempotency-Key": "expired-cancel"})
    assert response.status_code == 200
    assert response.json()["status"] == "CANCELLED"


def test_final_lease_expiry_preserves_partial_report_and_unknown_usage(client, source_settings):
    audit_id = upload(client).json()["id"]
    provider = SyntheticProvider(source_settings)
    assert asyncio.run(processor.process_one_source_audit_job(owner="worker-source-first", settings=source_settings, provider=provider))
    job_id, payload = processor._lease("worker-source-crash")
    assert processor._prepare(job_id, payload, "worker-source-crash", source_settings, provider.descriptor)
    with SessionLocal.begin() as session:
        job = session.get(Job, job_id)
        job.attempt_count = job.max_attempts
        future = datetime.now(UTC) + timedelta(minutes=3)
        recover_expired_leases(session, scheduler_id="scheduler-source-test", now=future, on_dead=processor.mark_dead_source_resource)
    report = client.get(f"/v1/source-audits/{audit_id}/report").json()
    assert report["methodology"]["stop_reason"] == "AMBIGUOUS_MODEL_CALL"
    assert report["methodology"]["usage_status"] == "NOT_MEASURED"
    assert report["methodology"]["actual_input_tokens"] is None
    assert report["methodology"]["incomplete_reserved_calls"] == 1
    assert len(report["findings"]) == 1
    assert len(provider.calls) == 1


def test_third_party_provider_descriptor_change_stops_without_call(client, source_settings):
    audit_id = upload(client).json()["id"]
    provider = SyntheticProvider(source_settings)
    provider.descriptor = {**provider.descriptor, "model": "changed-model"}
    drive(provider)
    assert provider.calls == []
    assert client.get(f"/v1/source-audits/{audit_id}/report").json()["methodology"]["stop_reason"] == "SOURCE_REVIEW_DESCRIPTOR_MISMATCH"


def test_real_control_owner_prefix_is_a_worker_not_user(client, source_settings):
    upload(client)
    provider = SyntheticProvider(source_settings)
    asyncio.run(processor.process_one_source_audit_job(owner="control-opaque", settings=source_settings, provider=provider))
    with SessionLocal() as session:
        events = list(session.scalars(select(AuditLog).where(AuditLog.actor_id == "control-opaque")))
        assert events and {event.actor_type for event in events} == {"WORKER"}


@pytest.mark.parametrize("mime,size,status_code", [("application/octet-stream", 8, 415), ("application/zip", MAX_ARCHIVE_BYTES + 1, 413)])
def test_transport_upload_rejections_are_audited_without_content(client, mime, size, status_code):
    response = client.post("/v1/source-audits", content=b"x" * size, headers={"Content-Type": mime, "Idempotency-Key": "source-transport-reject"})
    assert response.status_code == status_code
    with SessionLocal() as session:
        assert session.scalar(select(func.count()).select_from(Artifact)) == 0
        assert session.scalar(select(AuditLog.id).where(AuditLog.action == "source_audit.upload_rejected"))
