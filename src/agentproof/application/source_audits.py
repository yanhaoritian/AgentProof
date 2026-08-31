"""Source audit commands; uploaded bytes never become an Artifact."""
from __future__ import annotations

import hashlib
import json
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from agentproof.adapters.llm.source_review import build_source_review_descriptor
from agentproof.application.artifact_access import load_live_artifact
from agentproof.application.artifacts import register_artifact
from agentproof.application.workspaces import DEFAULT_WORKSPACE_ID, ensure_default_workspace
from agentproof.config import Settings
from agentproof.domain.checksums import canonical_sha256
from agentproof.domain.enums import SourceAuditState
from agentproof.domain.source_bundle import SourceSnapshot
from agentproof.domain.state_machines import transition_source_audit
from agentproof.infrastructure.artifacts import LocalArtifactStore
from agentproof.infrastructure.audit import append_audit
from agentproof.infrastructure.db.models import Artifact, Job, Project, SourceAudit, SourceAuditRound
from agentproof.infrastructure.idempotency import find_stored_response, save_response
from agentproof.security.identifiers import validate_opaque_identifier
from agentproof.security.source_archive import SourceArchiveError, inspect_source_archive
from agentproof.services.source_audit_plan import (
    SOURCE_AUDIT_LIMITS, SOURCE_CONSENT_VERSION, SourceCheckpoint, build_source_report,
)
from agentproof.services.source_static import inspect_source_snapshot
from agentproof.services.source_review import SourceReviewError


TERMINAL_SOURCE_STATES = {"COMPLETED", "CANCELLED", "FAILED"}


class SourceAuditError(ValueError):
    def __init__(self, code: str):
        self.code = code
        super().__init__(code)


@dataclass(frozen=True)
class SourceCommandResult:
    body: dict[str, Any]
    status_code: int
    replayed: bool = False


def source_progress(audit: SourceAudit) -> dict[str, Any]:
    return {
        "id": str(audit.id), "status": audit.status,
        "archive_sha256": audit.archive_sha256,
        "completed_rounds": audit.completed_rounds,
        "reviewed_chunks": audit.reviewed_chunks, "total_chunks": audit.total_chunks,
        "stop_reason": audit.stop_reason, "report_available": audit.report_artifact_id is not None,
        "limits": audit.limits, "budget_reserved_units": audit.budget_reserved_units,
    }


def source_event(session: Session, audit: SourceAudit, actor: str, action: str, *, before: str | None = None, details: dict | None = None, actor_type: str = "WORKER") -> None:
    append_audit(
        session, workspace_id=audit.workspace_id, actor_type=actor_type,
        actor_id=actor, action=action, entity_type="source_audit", entity_id=audit.id,
        before_state=before, after_state=audit.status, details=details,
    )


def move_source_audit(session: Session, audit: SourceAudit, target: SourceAuditState, actor: str, *, actor_type: str = "WORKER") -> None:
    before = audit.status
    audit.status = transition_source_audit(before, target, report_artifact_persisted=audit.report_artifact_id is not None).value
    source_event(session, audit, actor, "source_audit.transitioned", before=before, actor_type=actor_type)


def store_source_document(session: Session, audit: SourceAudit, data: dict, *, kind: str, settings: Settings, actor: str, actor_type: str = "WORKER") -> Artifact:
    store = LocalArtifactStore(settings.artifact_root)
    stored = store.put_text(kind=kind, text=json.dumps(data, ensure_ascii=False, sort_keys=True, separators=(",", ":")), mime_type="application/json")
    return register_artifact(
        session, workspace_id=audit.workspace_id, stored=stored, artifact_store=store,
        actor_id=actor, actor_type=actor_type, request_id=None,
        retention_days=1 if kind in {"source_snapshot", "source_round"} else settings.content_retention_days,
    )


def read_source_document(session: Session, artifact_id: uuid.UUID, *, settings: Settings, kind: str, workspace_id: uuid.UUID) -> dict:
    artifact = load_live_artifact(session, artifact_id)
    if artifact.kind != kind or artifact.workspace_id != workspace_id:
        raise SourceAuditError("SOURCE_CONTENT_UNAVAILABLE")
    data = LocalArtifactStore(settings.artifact_root).read_bytes(artifact.storage_uri, expected_sha256=artifact.sha256, max_bytes=4_194_304)
    return json.loads(data)


def load_source_inputs(session: Session, audit: SourceAudit, settings: Settings) -> tuple[SourceSnapshot, SourceCheckpoint]:
    snapshot = SourceSnapshot.model_validate(read_source_document(session, audit.snapshot_artifact_id, settings=settings, kind="source_snapshot", workspace_id=audit.workspace_id))
    if snapshot.archive_sha256 != audit.archive_sha256:
        raise SourceAuditError("SOURCE_CONTENT_UNAVAILABLE")
    checkpoint = SourceCheckpoint()
    if audit.checkpoint_artifact_id:
        document = read_source_document(session, audit.checkpoint_artifact_id, settings=settings, kind="source_round", workspace_id=audit.workspace_id)
        if document.get("audit_id") != str(audit.id) or document.get("round_no") != audit.completed_rounds:
            raise SourceAuditError("SOURCE_CONTENT_UNAVAILABLE")
        checkpoint = SourceCheckpoint.model_validate(document["checkpoint"])
    if len(checkpoint.read_ids) != audit.reviewed_chunks or not set(checkpoint.read_ids) <= {c.evidence_id for c in snapshot.chunks}:
        raise SourceAuditError("SOURCE_CONTENT_UNAVAILABLE")
    return snapshot, checkpoint


def enqueue_source_round(session: Session, audit: SourceAudit, round_no: int, actor: str, *, actor_type: str = "WORKER") -> Job:
    job = Job(
        workspace_id=audit.workspace_id, kind="audit_source",
        payload_json={"source_audit_id": str(audit.id), "round_no": round_no},
        dedupe_key=canonical_sha256({"source_audit_id": str(audit.id), "round_no": round_no, "version": "source-agent-v1"}),
        state="READY", max_attempts=2,
    )
    session.add(job)
    session.flush()
    append_audit(session, workspace_id=audit.workspace_id, actor_type=actor_type, actor_id=actor, action="job.created", entity_type="job", entity_id=job.id, after_state="READY", details={"source_audit_id": str(audit.id), "round_no": round_no})
    return job


def create_source_audit(session: Session, *, data: bytes, consent: str | None, idempotency_key: str, actor: str, settings: Settings) -> SourceCommandResult:
    actor = validate_opaque_identifier(actor, label="source reviewer")
    workspace = ensure_default_workspace(session)
    archive_hash = hashlib.sha256(data).hexdigest()
    request_hash = canonical_sha256({"archive_sha256": archive_hash, "consent": consent, "actor": actor})
    route = "POST /v1/source-audits"
    stored = find_stored_response(session, workspace_id=workspace.id, route_key=route, idempotency_key=idempotency_key, request_hash=request_hash)
    if stored:
        return SourceCommandResult(stored.body, stored.status_code, True)
    code = None
    snapshot = None
    if consent != SOURCE_CONSENT_VERSION:
        code = "SOURCE_CONSENT_REQUIRED"
    else:
        try:
            snapshot = inspect_source_archive(data)
        except SourceArchiveError as exc:
            code = exc.code
    if code:
        body = {"detail": code}
        append_audit(session, workspace_id=workspace.id, actor_type="USER", actor_id=actor, action="source_audit.upload_rejected", entity_type="source_upload", entity_id=uuid.uuid4(), details={"reason": code, "archive_sha256": archive_hash})
        save_response(session, workspace_id=workspace.id, route_key=route, idempotency_key=idempotency_key, request_hash=request_hash, status_code=400, body=body)
        return SourceCommandResult(body, 400)
    assert snapshot is not None
    try:
        descriptor = build_source_review_descriptor(settings)
    except SourceReviewError:
        raise SourceAuditError("SOURCE_REVIEW_CONFIGURATION") from None
    # A workspace-wide lock bounds queued cost even under concurrent uploads.
    session.execute(select(func.pg_advisory_xact_lock(0x5352434155444954)))
    active = session.scalar(select(func.count()).select_from(SourceAudit).where(SourceAudit.workspace_id == workspace.id, SourceAudit.status.not_in(TERMINAL_SOURCE_STATES)))
    if active >= 3:
        raise SourceAuditError("SOURCE_AUDIT_BUSY")
    project = Project(workspace_id=workspace.id, name=f"源码审计-{uuid.uuid4().hex}", description="上传源码的只读审计，不执行代码。")
    session.add(project)
    session.flush()
    append_audit(session, workspace_id=workspace.id, actor_type="USER", actor_id=actor, action="project.created", entity_type="project", entity_id=project.id, details={"source": "source_audit"})
    audit = SourceAudit(
        id=uuid.uuid4(), workspace_id=workspace.id, project_id=project.id,
        archive_sha256=archive_hash, status="QUEUED", consent_version=SOURCE_CONSENT_VERSION,
        consent_actor=actor, evaluator_descriptor=descriptor,
        limits=dict(SOURCE_AUDIT_LIMITS), completed_rounds=0, budget_reserved_units=0,
        reviewed_chunks=0, total_chunks=len(snapshot.chunks),
        deadline_at=datetime.now(UTC) + timedelta(seconds=SOURCE_AUDIT_LIMITS["wall_seconds"]),
    )
    artifact = store_source_document(session, audit, snapshot.model_dump(mode="json"), kind="source_snapshot", settings=settings, actor=actor, actor_type="USER")
    audit.snapshot_artifact_id = artifact.id
    session.add(audit)
    session.flush()
    source_event(session, audit, actor, "source_audit.created", details={"consent_version": audit.consent_version, "archive_sha256": archive_hash, "snapshot_sha256": artifact.sha256, "evaluator_descriptor": audit.evaluator_descriptor, "limits": audit.limits}, actor_type="USER")
    enqueue_source_round(session, audit, 1, actor, actor_type="USER")
    body = source_progress(audit)
    save_response(session, workspace_id=workspace.id, route_key=route, idempotency_key=idempotency_key, request_hash=request_hash, status_code=202, body=body)
    return SourceCommandResult(body, 202)


def get_source_audit(session: Session, audit_id: uuid.UUID, *, lock: bool = False) -> SourceAudit:
    statement = select(SourceAudit).where(SourceAudit.id == audit_id, SourceAudit.workspace_id == DEFAULT_WORKSPACE_ID)
    if lock:
        statement = statement.with_for_update()
    audit = session.scalar(statement)
    if audit is None:
        raise SourceAuditError("SOURCE_AUDIT_NOT_FOUND")
    return audit


def finish_source_audit(session: Session, audit: SourceAudit, *, settings: Settings, actor: str, reason: str, cancelled: bool = False, actor_type: str = "WORKER") -> None:
    if audit.status in TERMINAL_SOURCE_STATES:
        return
    snapshot, checkpoint = load_source_inputs(session, audit, settings)
    if not cancelled and audit.status != "REPORTING":
        move_source_audit(session, audit, SourceAuditState.REPORTING, actor, actor_type=actor_type)
    document = build_source_report(
        audit_id=str(audit.id), snapshot=snapshot, checkpoint=checkpoint,
        rule_findings=inspect_source_snapshot(snapshot), descriptor=audit.evaluator_descriptor,
        completed_rounds=audit.completed_rounds, budget_reserved_units=audit.budget_reserved_units,
        stop_reason=reason,
        incomplete_reserved_calls=max(0, session.scalar(select(func.count()).select_from(SourceAuditRound).where(SourceAuditRound.audit_id == audit.id, SourceAuditRound.event_kind == "reserved")) - audit.completed_rounds),
    )
    artifact = store_source_document(session, audit, document, kind="source_report", settings=settings, actor=actor, actor_type=actor_type)
    audit.report_artifact_id = artifact.id
    audit.stop_reason = reason
    # Persist the report pointer before validating the final transition.
    session.flush()
    move_source_audit(session, audit, SourceAuditState.CANCELLED if cancelled else SourceAuditState.COMPLETED, actor, actor_type=actor_type)
    source_event(session, audit, actor, "source_audit.report_created", details={"report_sha256": artifact.sha256, "stop_reason": reason}, actor_type=actor_type)


def cancel_source_audit(session: Session, *, audit_id: uuid.UUID, idempotency_key: str, settings: Settings, actor: str) -> SourceCommandResult:
    actor = validate_opaque_identifier(actor, label="source reviewer")
    route = f"POST /v1/source-audits/{audit_id}/cancel"
    request_hash = canonical_sha256({"actor": actor})
    stored = find_stored_response(session, workspace_id=DEFAULT_WORKSPACE_ID, route_key=route, idempotency_key=idempotency_key, request_hash=request_hash)
    if stored:
        return SourceCommandResult(stored.body, stored.status_code, True)
    audit = get_source_audit(session, audit_id, lock=True)
    if audit.status not in TERMINAL_SOURCE_STATES:
        try:
            with session.begin_nested():
                finish_source_audit(session, audit, settings=settings, actor=actor, reason="CANCELLED", cancelled=True, actor_type="USER")
        except Exception:
            # Cancellation is still possible after evidence retention expires.
            audit = get_source_audit(session, audit_id, lock=True)
            audit.stop_reason = "CANCELLED"
            move_source_audit(session, audit, SourceAuditState.CANCELLED, actor, actor_type="USER")
    body = source_progress(audit)
    save_response(session, workspace_id=audit.workspace_id, route_key=route, idempotency_key=idempotency_key, request_hash=request_hash, status_code=200, body=body)
    return SourceCommandResult(body, 200)
