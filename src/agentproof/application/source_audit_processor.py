"""One durable, budget-reserved read-only model call per PostgreSQL lease."""
from __future__ import annotations

import asyncio
import uuid
from contextlib import suppress
from dataclasses import dataclass
from datetime import UTC, datetime

from sqlalchemy import select

from agentproof.application.source_audits import (
    TERMINAL_SOURCE_STATES, SourceAuditError, enqueue_source_round,
    finish_source_audit, get_source_audit, load_source_inputs, move_source_audit,
    source_event, store_source_document,
)
from agentproof.config import Settings, get_settings
from agentproof.domain.checksums import canonical_sha256
from agentproof.domain.enums import SourceAuditState
from agentproof.infrastructure.db.models import Job, SourceAuditRound
from agentproof.infrastructure.db.session import SessionLocal
from agentproof.infrastructure.jobs.postgres_queue import JobLeaseLostError, heartbeat, lease_one, mark_failed, mark_succeeded
from agentproof.services.source_audit_plan import SOURCE_CONSENT_VERSION, advance_source_checkpoint, plan_source_review, source_stop_reason
from agentproof.services.source_review import SourceReviewError, SourceReviewRequest, SourceReviewResponse, request_budget_units, validate_source_review_response


@dataclass(frozen=True)
class ReservedSourceCall:
    request: SourceReviewRequest
    audit_id: uuid.UUID
    round_no: int
    timeout_seconds: float


def _lease(owner: str):
    with SessionLocal.begin() as session:
        job = lease_one(session, owner=owner, allowed_kinds=("audit_source",))
        return (job.id, dict(job.payload_json)) if job else None


def _renew(job_id: uuid.UUID, owner: str) -> None:
    with SessionLocal.begin() as session:
        heartbeat(session, job_id=job_id, owner=owner)


async def _heartbeat_loop(job_id: uuid.UUID, owner: str, stop: asyncio.Event) -> None:
    while not stop.is_set():
        try:
            await asyncio.wait_for(stop.wait(), timeout=25)
        except TimeoutError:
            await asyncio.to_thread(_renew, job_id, owner)


def _prepare(job_id: uuid.UUID, payload: dict, owner: str, settings: Settings, descriptor: dict) -> ReservedSourceCall | None:
    with SessionLocal.begin() as session:
        heartbeat(session, job_id=job_id, owner=owner)
        audit = get_source_audit(session, uuid.UUID(payload["source_audit_id"]), lock=True)
        round_no = int(payload["round_no"])
        if audit.status in TERMINAL_SOURCE_STATES or round_no <= audit.completed_rounds:
            mark_succeeded(session, job_id=job_id, owner=owner)
            return None
        if round_no != audit.completed_rounds + 1:
            raise SourceAuditError("SOURCE_ROUND_CONTRACT_ERROR")
        reservation = session.scalar(select(SourceAuditRound).where(SourceAuditRound.audit_id == audit.id, SourceAuditRound.round_no == round_no, SourceAuditRound.event_kind == "reserved"))
        reason = None
        if reservation:
            reason = "AMBIGUOUS_MODEL_CALL"
        elif audit.consent_version != SOURCE_CONSENT_VERSION:
            reason = "SOURCE_CONSENT_REQUIRED"
        elif not settings.source_audit_enabled:
            reason = "SOURCE_AUDIT_DISABLED"
        elif audit.evaluator_descriptor != descriptor:
            reason = "SOURCE_REVIEW_DESCRIPTOR_MISMATCH"
        elif datetime.now(UTC) >= audit.deadline_at:
            reason = "TIME_LIMIT"
        elif round_no > audit.limits["max_rounds"]:
            reason = "ROUND_LIMIT"
        if reason:
            finish_source_audit(session, audit, settings=settings, actor=owner, reason=reason)
            mark_succeeded(session, job_id=job_id, owner=owner)
            return None
        snapshot, checkpoint = load_source_inputs(session, audit, settings)
        if audit.status == "QUEUED":
            move_source_audit(session, audit, SourceAuditState.READING, owner)
        if audit.status == "READING" and len(checkpoint.read_ids) == len(snapshot.chunks):
            move_source_audit(session, audit, SourceAuditState.REVIEWING, owner)
        try:
            request = plan_source_review(snapshot, checkpoint, phase="reading" if audit.status == "READING" else "reviewing", model=descriptor.get("model"))
        except SourceReviewError as exc:
            if exc.code != "SOURCE_REVIEW_CAPACITY_LIMIT":
                raise
            finish_source_audit(session, audit, settings=settings, actor=owner, reason=exc.code)
            mark_succeeded(session, job_id=job_id, owner=owner)
            return None
        reserved = request_budget_units(request, model=descriptor.get("model"))
        if audit.budget_reserved_units + reserved > audit.limits["budget_units"]:
            finish_source_audit(session, audit, settings=settings, actor=owner, reason="BUDGET_LIMIT")
            mark_succeeded(session, job_id=job_id, owner=owner)
            return None
        request_sha = canonical_sha256({"request": request.model_dump(mode="json"), "descriptor": descriptor})
        receipt = SourceAuditRound(
            audit_id=audit.id, round_no=round_no, event_kind="reserved", phase=request.phase,
            request_sha256=request_sha, evidence_ids=[c.evidence_id for c in request.chunks], reserved_units=reserved,
        )
        session.add(receipt)
        audit.budget_reserved_units += reserved
        session.flush()
        source_event(session, audit, owner, "source_audit.call_reserved", details={"round_no": round_no, "phase": request.phase, "request_sha256": request_sha, "reserved_units": reserved, "evidence_ids": receipt.evidence_ids})
        timeout = max(0.01, min(90.0, (audit.deadline_at - datetime.now(UTC)).total_seconds()))
        return ReservedSourceCall(request, audit.id, round_no, timeout)


def _persist(job_id: uuid.UUID, owner: str, call: ReservedSourceCall, response: SourceReviewResponse, settings: Settings) -> None:
    response = validate_source_review_response(response, call.request)
    with SessionLocal.begin() as session:
        heartbeat(session, job_id=job_id, owner=owner)
        audit = get_source_audit(session, call.audit_id, lock=True)
        if audit.status in TERMINAL_SOURCE_STATES:
            source_event(session, audit, owner, "source_audit.late_result_discarded", details={"round_no": call.round_no})
            mark_succeeded(session, job_id=job_id, owner=owner)
            return
        snapshot, before = load_source_inputs(session, audit, settings)
        provided = {c.evidence_id for c in call.request.chunks}
        if any(f.origin != "ai" or not set(f.evidence_ids) <= provided or f.verification == "static_observation" for f in response.findings):
            raise SourceAuditError("SOURCE_REVIEW_INVALID_OUTPUT")
        if not set(response.follow_up_evidence_ids) <= {c.evidence_id for c in snapshot.chunks}:
            raise SourceAuditError("SOURCE_REVIEW_INVALID_OUTPUT")
        checkpoint = advance_source_checkpoint(before, call.request, response)
        receipt = session.scalar(select(SourceAuditRound).where(SourceAuditRound.audit_id == audit.id, SourceAuditRound.round_no == call.round_no, SourceAuditRound.event_kind == "reserved"))
        if receipt is None or call.round_no != audit.completed_rounds + 1:
            raise SourceAuditError("SOURCE_ROUND_CONTRACT_ERROR")
        artifact = store_source_document(session, audit, {
            "schema_version": "source-round.v1", "audit_id": str(audit.id), "round_no": call.round_no,
            "phase": call.request.phase, "request_sha256": receipt.request_sha256,
            "response": response.model_dump(mode="json"), "checkpoint": checkpoint.model_dump(mode="json"),
        }, kind="source_round", settings=settings, actor=owner)
        session.add(SourceAuditRound(
            audit_id=audit.id, round_no=call.round_no, event_kind="completed", phase=receipt.phase,
            request_sha256=receipt.request_sha256, evidence_ids=receipt.evidence_ids,
            reserved_units=receipt.reserved_units, result_artifact_id=artifact.id,
        ))
        audit.completed_rounds = call.round_no
        audit.reviewed_chunks = len(checkpoint.read_ids)
        audit.checkpoint_artifact_id = artifact.id
        session.flush()
        source_event(session, audit, owner, "source_audit.round_completed", details={"round_no": call.round_no, "result_sha256": artifact.sha256, "reviewed_chunks": audit.reviewed_chunks})
        reason = source_stop_reason(snapshot, checkpoint)
        if reason is None and datetime.now(UTC) >= audit.deadline_at:
            reason = "TIME_LIMIT"
        if reason is None and call.round_no >= audit.limits["max_rounds"]:
            reason = "ROUND_LIMIT"
        if reason:
            finish_source_audit(session, audit, settings=settings, actor=owner, reason=reason)
        else:
            if audit.status == "READING" and audit.reviewed_chunks == audit.total_chunks:
                move_source_audit(session, audit, SourceAuditState.REVIEWING, owner)
            enqueue_source_round(session, audit, call.round_no + 1, owner)
        mark_succeeded(session, job_id=job_id, owner=owner)


def _fail(job_id: uuid.UUID, owner: str, payload: dict, settings: Settings, code: str) -> None:
    with SessionLocal.begin() as session:
        heartbeat(session, job_id=job_id, owner=owner)
        audit = get_source_audit(session, uuid.UUID(payload["source_audit_id"]), lock=True)
        if audit.status not in TERMINAL_SOURCE_STATES:
            try:
                # A savepoint prevents a damaged Artifact from aborting the
                # transaction which must still release the terminal Job.
                with session.begin_nested():
                    finish_source_audit(session, audit, settings=settings, actor=owner, reason=code)
            except Exception:
                audit = get_source_audit(session, audit.id, lock=True)
                audit.stop_reason = "SOURCE_CONTENT_UNAVAILABLE"
                move_source_audit(session, audit, SourceAuditState.FAILED, owner)
        mark_failed(session, job_id=job_id, owner=owner, error_code=code, error_detail="source audit stopped; no automatic model resend", retryable=False)


def mark_dead_source_resource(session, job: Job, actor_id: str) -> None:
    """Scheduler fallback if the last lease expires before any result commit."""
    audit = get_source_audit(session, uuid.UUID(job.payload_json["source_audit_id"]), lock=True)
    if audit.status not in TERMINAL_SOURCE_STATES:
        try:
            with session.begin_nested():
                finish_source_audit(session, audit, settings=get_settings(), actor=actor_id, reason="AMBIGUOUS_MODEL_CALL", actor_type="SCHEDULER")
        except Exception:
            audit = get_source_audit(session, audit.id, lock=True)
            audit.stop_reason = "SOURCE_CONTENT_UNAVAILABLE"
            move_source_audit(session, audit, SourceAuditState.FAILED, actor_id, actor_type="SCHEDULER")


async def process_one_source_audit_job(*, owner: str, settings: Settings, provider) -> bool:
    leased = await asyncio.to_thread(_lease, owner)
    if leased is None:
        return False
    job_id, payload = leased
    stop = asyncio.Event()
    pulse = asyncio.create_task(_heartbeat_loop(job_id, owner, stop))
    try:
        call = await asyncio.to_thread(_prepare, job_id, payload, owner, settings, provider.descriptor)
        if call:
            # No automatic retry: the reservation is durable before network I/O.
            response = await asyncio.wait_for(provider.review(call.request), timeout=call.timeout_seconds)
            await asyncio.to_thread(_persist, job_id, owner, call, response, settings)
    except JobLeaseLostError:
        pass  # Scheduler/reclaim owns recovery; never race it with another call.
    except Exception as exc:
        # Never put provider/source exception text in logs, SQL or audit rows.
        code = getattr(exc, "code", "SOURCE_REVIEW_FAILED")
        if not isinstance(code, str) or not code.startswith("SOURCE_") or len(code) > 80 or not all(c in "ABCDEFGHIJKLMNOPQRSTUVWXYZ_" for c in code):
            code = "SOURCE_REVIEW_FAILED"
        with suppress(JobLeaseLostError):
            await asyncio.to_thread(_fail, job_id, owner, payload, settings, code)
    finally:
        stop.set()
        with suppress(Exception):
            await pulse
    return True
