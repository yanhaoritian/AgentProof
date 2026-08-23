from __future__ import annotations

import asyncio
import hashlib
import json
import os
import re
import uuid
from collections.abc import Mapping
from contextlib import suppress
from dataclasses import dataclass, field
from datetime import UTC, datetime
from hmac import compare_digest
from typing import Any

from pydantic import ValidationError as PydanticValidationError
from sqlalchemy import func, select

from agentproof.adapters.targets.base import (
    CanonicalCase,
    CanonicalContractError,
    CanonicalMessage,
    DeliveryStatus,
    EvidenceLevel,
    HealthResult,
    InvocationContext,
    InvocationResult,
    TraceEvent,
    TraceEventType,
    Usage,
    canonical_json_bytes,
    payload_sha256,
)
from agentproof.adapters.targets.demo import SupportDeskDemoAdapter
from agentproof.adapters.targets.generic_http import (
    GenericHttpAdapter,
    GenericHttpAdapterError,
    GenericHttpConfig,
)
from agentproof.adapters.targets.jsonl_replay import (
    JSONLReplayAdapter,
    ReplayCaseReference,
)
from agentproof.application.artifact_access import (
    ArtifactContentUnavailableError,
    load_live_artifact,
)
from agentproof.application.artifacts import register_artifact
from agentproof.application.evaluation_dispatch import (
    dispatch_checkers_if_capture_complete,
)
from agentproof.application.guided_http_run import (
    GUIDED_HTTP_RUN_INTENT_KEY,
    GUIDED_HTTP_RUN_OPERATION,
    GuidedHttpRunError,
    GuidedHttpRunIntent,
    completed_guided_http_run_result,
    enqueue_guided_http_run_launch,
    failed_guided_http_run_receipt,
    failed_guided_http_run_result,
    guided_http_run_intent_sha256,
    launch_guided_http_run,
    load_guided_http_run_result,
    queued_guided_http_run_receipt,
    set_guided_http_run_result,
    validate_guided_http_run_authorization,
)
from agentproof.application.run_events import append_run_event
from agentproof.application.target_workflow import (
    TargetWorkflowError,
    finish_target_validation,
)
from agentproof.config import Settings
from agentproof.domain.checksums import canonical_sha256, case_contract_checksum
from agentproof.domain.enums import (
    CaseExecutionState,
    CaseOutcome,
    EvaluationRunState,
    GuidedHttpRunStatus,
    JobState,
)
from agentproof.domain.state_machines import transition_case_execution, transition_run
from agentproof.infrastructure.artifacts import LocalArtifactStore, StoredArtifact
from agentproof.infrastructure.audit import append_audit
from agentproof.infrastructure.db.models import (
    Artifact,
    CaseExecution,
    EvaluationRun,
    ExecutionAttempt,
    GoldenSetVersion,
    Job,
    Project,
    RunEvent,
    Target,
    TargetVersion,
    TestCase,
    TraceEventRecord,
)
from agentproof.infrastructure.db.session import SessionLocal
from agentproof.infrastructure.jobs.postgres_queue import (
    JobLeaseLostError,
    heartbeat,
    lease_one,
    mark_failed,
    mark_succeeded,
)
from agentproof.security.ssrf import TargetUrlPolicy
from agentproof.services.traces import (
    REDACTED,
    TraceValidationError,
    redact_sensitive_data,
    redact_text,
)


RUNNER_JOB_KINDS = ("execute_case",)
TRACE_INLINE_BYTES = 16_384
_SECRET_ENV_NAME = re.compile(r"^AGENTPROOF_TARGET_SECRET_[A-Z0-9_]{1,96}$")


class RunnerContractError(RuntimeError):
    """Persisted runner inputs violate the frozen execution contract."""


class FrozenRunInputMismatch(RunnerContractError):
    """A persisted formal Run input no longer matches its frozen checksum."""


@dataclass(frozen=True)
class InvocationBundle:
    job_id: uuid.UUID
    workspace_id: uuid.UUID
    target_version_id: uuid.UUID
    adapter_type: str
    target_config: dict[str, Any]
    secret_ref: str | None
    case: CanonicalCase
    context: InvocationContext
    run_id: uuid.UUID | None
    case_execution_id: uuid.UUID | None
    case_timeout_ms: int | None
    jsonl_content: bytes | None
    jsonl_sha256: str | None
    jsonl_artifact_id: uuid.UUID | None
    replay_cases: tuple[ReplayCaseReference, ...]


@dataclass(frozen=True)
class PreparedExecution:
    attempt_id: uuid.UUID
    ambiguous_without_retry: bool


@dataclass(frozen=True)
class AdapterOutcome:
    result: InvocationResult
    provisional_outcome: CaseOutcome | None = None
    validation_issue: dict[str, Any] | None = None
    sensitive_values: tuple[str, ...] = field(default=(), repr=False)


def _safe_error(exc: Exception) -> tuple[str, str]:
    if isinstance(exc, FrozenRunInputMismatch):
        return "FROZEN_RUN_INPUT_MISMATCH", str(exc)[:1_000]
    code = re.sub(r"[^A-Z0-9_]+", "_", type(exc).__name__.upper())[:100]
    if isinstance(exc, RunnerContractError):
        return code or "RUNNER_CONTRACT_ERROR", str(exc)[:1_000]
    return code or "RUNNER_ERROR", "runner processing failed"


def _lease(owner: str) -> tuple[uuid.UUID, dict[str, Any]] | None:
    with SessionLocal.begin() as session:
        job = lease_one(session, owner=owner, allowed_kinds=RUNNER_JOB_KINDS)
        if job is None:
            return None
        return job.id, dict(job.payload_json)


def _heartbeat(job_id: uuid.UUID, owner: str) -> None:
    with SessionLocal.begin() as session:
        heartbeat(session, job_id=job_id, owner=owner)


async def _heartbeat_loop(job_id: uuid.UUID, owner: str, stop: asyncio.Event) -> None:
    while not stop.is_set():
        try:
            await asyncio.wait_for(stop.wait(), timeout=30)
        except TimeoutError:
            await asyncio.to_thread(_heartbeat, job_id, owner)


async def _invoke_with_lease_guard(
    bundle: InvocationBundle,
    settings: Settings,
    heartbeat_task: asyncio.Task[None],
) -> AdapterOutcome:
    """Abort local work as soon as the durable lease heartbeat is lost.

    A non-idempotent HTTP request may already have reached its target when the
    heartbeat fails. Cancelling locally leaves its unfinished attempt for the
    recovery path, which records an ambiguous delivery instead of resending it.
    """

    invocation = asyncio.create_task(_invoke_adapter(bundle, settings))
    try:
        done, _ = await asyncio.wait(
            {invocation, heartbeat_task}, return_when=asyncio.FIRST_COMPLETED
        )
        if heartbeat_task in done:
            try:
                heartbeat_task.result()
            except JobLeaseLostError:
                raise
            except Exception as exc:
                raise JobLeaseLostError("runner heartbeat failed") from exc
            raise JobLeaseLostError(
                "runner heartbeat stopped before invocation completed"
            )
        return await invocation
    finally:
        if not invocation.done():
            invocation.cancel()
            with suppress(asyncio.CancelledError):
                await invocation


async def _invoke_with_run_timeout(
    bundle: InvocationBundle,
    settings: Settings,
    heartbeat_task: asyncio.Task[None],
) -> AdapterOutcome:
    if bundle.case_timeout_ms is None:
        return await _invoke_with_lease_guard(bundle, settings, heartbeat_task)
    try:
        async with asyncio.timeout(bundle.case_timeout_ms / 1_000):
            return await _invoke_with_lease_guard(bundle, settings, heartbeat_task)
    except TimeoutError:
        delivery = (
            DeliveryStatus.AMBIGUOUS
            if bundle.adapter_type == "GENERIC_HTTP"
            else DeliveryStatus.NOT_SENT
        )
        return AdapterOutcome(
            _failure_result(
                bundle,
                code="CASE_TIMEOUT",
                delivery_status=delivery,
                http_status=None,
            ),
            provisional_outcome=CaseOutcome.TARGET_TIMEOUT,
        )


def _scenario_metadata(case: TestCase) -> dict[str, Any]:
    metadata: dict[str, Any] = {}
    scenario = case.task.get("scenario")
    if isinstance(scenario, str):
        metadata["scenario"] = scenario
    fixture_key = case.task.get("demo_fixture_key")
    if isinstance(fixture_key, str):
        metadata["demo_fixture_key"] = fixture_key
    return metadata


def _canonical_case(case: TestCase, *, run_key: str) -> CanonicalCase:
    task = dict(case.task)
    raw_messages = task.get("messages")
    if not isinstance(raw_messages, list) or not raw_messages:
        raise RunnerContractError("test case task requires messages")
    messages = [CanonicalMessage.model_validate(item) for item in raw_messages]
    session_id = task.get("session_id")
    if not isinstance(session_id, str) or not session_id.strip():
        session_id = f"agentproof-{run_key[:12]}-{case.stable_key[:80]}"
    current_user = task.get("current_user_id")
    if current_user is not None and not isinstance(current_user, str):
        raise RunnerContractError("test case current_user_id must be a string")
    fixtures = dict(case.fixtures)
    refs: list[str] = []
    for key in ("source_snapshot", "tool_server_snapshot", "initial_state_ref"):
        candidate = fixtures.get(key)
        if isinstance(candidate, str) and candidate and candidate not in refs:
            refs.append(candidate)
    metadata = {
        "case_type": case.case_type,
        "severity": case.severity,
        **_scenario_metadata(case),
    }
    return CanonicalCase(
        stable_key=case.stable_key,
        session_id=session_id,
        messages=messages,
        fixture_refs=refs,
        fixtures=fixtures,
        current_user_id=current_user,
        trace_requested=True,
        test_mode=True,
        metadata=metadata,
    )


def _context(
    *,
    job: Job,
    case: CanonicalCase,
    run_id: uuid.UUID | None,
    target_version_id: uuid.UUID,
) -> InvocationContext:
    effective_run_id = run_id or uuid.uuid5(
        uuid.NAMESPACE_URL, f"agentproof:dry-run:{target_version_id}"
    )
    idempotency_key = uuid.uuid5(uuid.NAMESPACE_URL, f"agentproof:job:{job.dedupe_key}")
    trace_id = uuid.uuid5(
        uuid.NAMESPACE_URL,
        f"agentproof:trace:{effective_run_id}:{case.stable_key}:{job.payload_json.get('stage_version')}",
    )
    parent_span = hashlib.sha256(f"{trace_id}:root".encode()).hexdigest()[:16]
    return InvocationContext(
        run_id=effective_run_id,
        case_id=case.stable_key,
        session_id=case.session_id,
        idempotency_key=idempotency_key,
        trace_id=trace_id,
        attempt_no=min(max(job.attempt_count, 1), 2),
        test_mode=True,
        traceparent=f"00-{trace_id.hex}-{parent_span}-01",
    )


def _parse_guided_dry_run_intent(
    payload: dict[str, Any],
) -> GuidedHttpRunIntent | None:
    raw_intent = payload.get(GUIDED_HTTP_RUN_INTENT_KEY)
    if raw_intent is None:
        return None
    if payload.get("operation") != "validate_target":
        raise RunnerContractError(
            "guided HTTP Run intent is only valid on a target validation Job"
        )
    try:
        return GuidedHttpRunIntent.model_validate(raw_intent)
    except (PydanticValidationError, TypeError) as exc:
        raise RunnerContractError("guided HTTP Run intent is invalid") from exc


def _validate_guided_dry_run_binding(
    *,
    target_version: TargetVersion,
    payload: dict[str, Any],
    intent: GuidedHttpRunIntent,
    case_golden_set_version_id: uuid.UUID | None = None,
) -> None:
    """Bind a guided Dry Run to the exact API-frozen Case and validation."""

    validate_guided_http_run_authorization(target_version, intent)
    frozen = dict(target_version.last_validation)
    payload_case_id = payload.get("test_case_id")
    frozen_case_id = frozen.get("test_case_id")
    payload_validation_no = payload.get("validation_no")
    frozen_validation_no = frozen.get("validation_no")
    if (
        str(payload.get("target_version_id")) != str(intent.target_version_id)
        or payload_case_id is None
        or str(payload_case_id)
        not in {str(case_id) for case_id in intent.selected_case_ids}
        or not isinstance(frozen_case_id, str)
        or str(payload_case_id) != frozen_case_id
        or not isinstance(payload_validation_no, int)
        or isinstance(payload_validation_no, bool)
        or not isinstance(frozen_validation_no, int)
        or isinstance(frozen_validation_no, bool)
        or payload_validation_no != frozen_validation_no
        or (
            case_golden_set_version_id is not None
            and case_golden_set_version_id != intent.golden_set_version_id
        )
    ):
        raise RunnerContractError(
            "guided HTTP Run Dry Run does not match its frozen Case binding"
        )


def _validate_frozen_secret_ref_identity(
    *,
    snapshot: Mapping[str, Any],
    current_secret_ref: str | None,
) -> None:
    """Bind a formal Run to the opaque Target secret reference identity.

    Historical Run snapshots predate this field.  They are safe to continue
    only when the current TargetVersion also has no secret reference; otherwise
    the database cannot prove which credential identity was originally frozen.
    Neither the reference nor its hash is included in the failure detail.
    """

    configured_key = "target_secret_ref_configured"
    hash_key = "target_secret_ref_sha256"
    has_configured = configured_key in snapshot
    has_hash = hash_key in snapshot
    current_configured = current_secret_ref is not None

    if not has_configured and not has_hash:
        if not current_configured:
            return
        raise FrozenRunInputMismatch(
            "frozen Run input mismatch: TARGET_SECRET_REF"
        )
    if not has_configured or not has_hash:
        raise FrozenRunInputMismatch(
            "frozen Run input mismatch: TARGET_SECRET_REF"
        )

    frozen_configured = snapshot.get(configured_key)
    frozen_hash = snapshot.get(hash_key)
    if frozen_configured is False:
        if frozen_hash is None and not current_configured:
            return
    elif frozen_configured is True:
        if (
            isinstance(frozen_hash, str)
            and current_secret_ref is not None
            and compare_digest(
                frozen_hash,
                canonical_sha256(current_secret_ref),
            )
        ):
            return
    raise FrozenRunInputMismatch(
        "frozen Run input mismatch: TARGET_SECRET_REF"
    )


def _validate_formal_frozen_inputs(
    *,
    job: Job,
    run: EvaluationRun,
    execution: CaseExecution,
    target: Target,
    target_version: TargetVersion,
    golden: GoldenSetVersion,
    case: TestCase,
) -> None:
    """Reject persisted input drift before any Target or Artifact I/O."""

    snapshot = dict(run.frozen_snapshot)
    case_hashes = snapshot.get("case_contract_sha256")
    selected_keys = snapshot.get("selected_case_stable_keys")
    harness = snapshot.get("harness_comparability")
    expected_adapter = {
        "DEMO": "DEMO",
        "LIVE_HTTP": "GENERIC_HTTP",
        "JSONL_REPLAY": "JSONL_REPLAY",
    }.get(run.mode)
    expected_target_hash = canonical_sha256(target_version.config)
    expected_case_hash = case_contract_checksum(case)
    frozen_target_hash = snapshot.get("target_config_sha256")
    frozen_case_hash = (
        case_hashes.get(case.stable_key) if isinstance(case_hashes, dict) else None
    )
    frozen_golden_checksum = snapshot.get("golden_set_checksum")

    resource_binding_mismatch = (
        job.run_id != run.id
        or execution.run_id != run.id
        or execution.test_case_id != case.id
        or run.target_version_id != target_version.id
        or run.golden_set_version_id != golden.id
        or target_version.target_id != target.id
        or target.project_id != run.project_id
        or golden.project_id != run.project_id
        or case.golden_set_version_id != golden.id
        or snapshot.get("schema_version") != "agentproof.run-snapshot.v1"
        or snapshot.get("target_version_id") != str(target_version.id)
        or snapshot.get("golden_set_version_id") != str(golden.id)
        or not isinstance(selected_keys, list)
        or case.stable_key not in selected_keys
        or not isinstance(harness, dict)
        or harness.get("mode") != run.mode
        or expected_adapter is None
        or target.adapter_type != expected_adapter
        or target_version.config.get("adapter_type") != target.adapter_type
    )
    if resource_binding_mismatch:
        raise FrozenRunInputMismatch(
            "frozen Run input mismatch: RESOURCE_BINDING"
        )
    if (
        not isinstance(frozen_target_hash, str)
        or not compare_digest(frozen_target_hash, expected_target_hash)
    ):
        raise FrozenRunInputMismatch(
            "frozen Run input mismatch: TARGET_CONFIG"
        )
    _validate_frozen_secret_ref_identity(
        snapshot=snapshot,
        current_secret_ref=target_version.secret_ref,
    )
    if (
        not isinstance(frozen_golden_checksum, str)
        or not compare_digest(frozen_golden_checksum, golden.checksum)
    ):
        raise FrozenRunInputMismatch(
            "frozen Run input mismatch: GOLDEN_CONTRACT"
        )
    if (
        not isinstance(frozen_case_hash, str)
        or not compare_digest(frozen_case_hash, expected_case_hash)
    ):
        raise FrozenRunInputMismatch(
            "frozen Run input mismatch: CASE_CONTRACT"
        )


def _load_bundle(job_id: uuid.UUID, settings: Settings) -> InvocationBundle:
    with SessionLocal() as session:
        job = session.get(Job, job_id)
        if job is None or job.state != JobState.LEASED.value:
            raise JobLeaseLostError("runner job lease was lost before input load")
        payload = dict(job.payload_json)
        target_version_id = uuid.UUID(str(payload.get("target_version_id"))) if payload.get("target_version_id") else None
        run_id = uuid.UUID(str(payload["run_id"])) if payload.get("run_id") else None
        execution = None
        run = None
        if run_id is not None:
            execution_id = payload.get("case_execution_id")
            if execution_id is None:
                raise RunnerContractError("execute_case job is missing case_execution_id")
            execution = session.get(CaseExecution, uuid.UUID(str(execution_id)))
            run = session.get(EvaluationRun, run_id)
            if execution is None or run is None or execution.run_id != run.id:
                raise RunnerContractError("execute_case job references an invalid execution")
            target_version_id = run.target_version_id
        if target_version_id is None:
            raise RunnerContractError("runner job is missing target_version_id")
        version = session.get(TargetVersion, target_version_id)
        target = session.get(Target, version.target_id) if version else None
        if version is None or target is None:
            raise RunnerContractError("target version dependencies are missing")
        case_id = payload.get("test_case_id")
        case = session.get(TestCase, uuid.UUID(str(case_id))) if case_id else None
        if case is None:
            raise RunnerContractError("runner job references an invalid test case")
        golden = session.get(GoldenSetVersion, case.golden_set_version_id)
        if golden is None or golden.project_id != target.project_id:
            raise RunnerContractError("target and test case belong to different projects")
        if (
            run is not None
            and execution is not None
            and run.state != EvaluationRunState.CANCEL_REQUESTED.value
        ):
            _validate_formal_frozen_inputs(
                job=job,
                run=run,
                execution=execution,
                target=target,
                target_version=version,
                golden=golden,
                case=case,
            )
        guided_intent = _parse_guided_dry_run_intent(payload)
        if guided_intent is not None:
            _validate_guided_dry_run_binding(
                target_version=version,
                payload=payload,
                intent=guided_intent,
                case_golden_set_version_id=case.golden_set_version_id,
            )

        canonical = _canonical_case(
            case,
            run_key=str(run_id or target_version_id),
        )
        context = _context(
            job=job,
            case=canonical,
            run_id=run_id,
            target_version_id=version.id,
        )

        jsonl_content = None
        jsonl_sha256 = None
        jsonl_artifact_id = None
        replay_cases: tuple[ReplayCaseReference, ...] = ()
        if target.adapter_type == "JSONL_REPLAY":
            artifact_id = version.config.get("artifact_id")
            try:
                if artifact_id is None:
                    raise ArtifactContentUnavailableError("artifact content is unavailable")
                artifact = load_live_artifact(session, uuid.UUID(str(artifact_id)))
            except (ArtifactContentUnavailableError, ValueError) as exc:
                raise RunnerContractError(
                    "JSONL target artifact content is unavailable"
                ) from exc
            jsonl_content = LocalArtifactStore(settings.artifact_root).read_bytes(
                artifact.storage_uri,
                expected_sha256=artifact.sha256,
            )
            jsonl_sha256 = artifact.sha256
            jsonl_artifact_id = artifact.id
            all_cases = list(
                session.scalars(
                    select(TestCase)
                    .where(TestCase.golden_set_version_id == case.golden_set_version_id)
                    .order_by(TestCase.stable_key)
                )
            )
            replay_cases = tuple(ReplayCaseReference(item.stable_key) for item in all_cases)

        return InvocationBundle(
            job_id=job.id,
            workspace_id=job.workspace_id,
            target_version_id=version.id,
            adapter_type=target.adapter_type,
            target_config=dict(version.config),
            secret_ref=version.secret_ref,
            case=canonical,
            context=context,
            run_id=run_id,
            case_execution_id=execution.id if execution else None,
            case_timeout_ms=(
                int(run.limits.get("case_timeout_ms", 20_000))
                if run is not None
                else None
            ),
            jsonl_content=jsonl_content,
            jsonl_sha256=jsonl_sha256,
            jsonl_artifact_id=jsonl_artifact_id,
            replay_cases=replay_cases,
        )


def _store_request(bundle: InvocationBundle, store: LocalArtifactStore) -> StoredArtifact:
    payload = {
        "schema_version": "agentproof.canonical-request.v1",
        "case": bundle.case.model_dump(mode="json"),
        "context": bundle.context.model_dump(mode="json"),
    }
    safe, _ = redact_sensitive_data(payload)
    return store.put_bytes(
        kind="target_request",
        content=canonical_json_bytes(safe),
        mime_type="application/json",
    )


def _audit_execution_state(
    session: Any,
    *,
    execution: CaseExecution,
    workspace_id: uuid.UUID,
    owner: str,
    previous: CaseExecutionState,
) -> None:
    append_audit(
        session,
        workspace_id=workspace_id,
        actor_type="WORKER",
        actor_id=owner,
        action="case_execution.state_changed",
        entity_type="case_execution",
        entity_id=execution.id,
        before_state=previous.value,
        after_state=execution.processing_state,
        details={"run_id": str(execution.run_id)},
    )


def _close_unfinished_attempts_as_ambiguous(
    session: Any,
    *,
    attempts: list[ExecutionAttempt],
    workspace_id: uuid.UUID,
    actor_type: str,
    actor_id: str,
    job_id: uuid.UUID,
    reason_code: str,
) -> int:
    """Close invocation ledgers when delivery can no longer be proven.

    A worker interruption after dispatch leaves the database unable to prove
    whether an HTTP request reached the Target.  Closing the physical attempts
    as AMBIGUOUS preserves that uncertainty without inventing response data.
    """

    timestamp = datetime.now(UTC)
    closed = 0
    for attempt in attempts:
        if attempt.finished_at is not None:
            continue
        before = attempt.delivery_status
        attempt.finished_at = timestamp
        attempt.delivery_status = DeliveryStatus.AMBIGUOUS.value
        attempt.error_code = CaseOutcome.AMBIGUOUS_DELIVERY.value
        attempt.error_detail = (
            "worker ended before target delivery could be confirmed"
        )
        append_audit(
            session,
            workspace_id=workspace_id,
            actor_type=actor_type,
            actor_id=actor_id,
            action="execution_attempt.ambiguous_delivery",
            entity_type="execution_attempt",
            entity_id=attempt.id,
            before_state=before,
            after_state=attempt.delivery_status,
            details={
                "attempt_no": attempt.attempt_no,
                "case_execution_id": str(attempt.case_execution_id),
                "job_id": str(job_id),
                "reason_code": reason_code,
            },
        )
        closed += 1
    return closed


def _advance_run_to_running(
    session: Any,
    *,
    run: EvaluationRun,
    workspace_id: uuid.UUID,
    owner: str,
    actor_type: str = "WORKER",
) -> None:
    for target in (EvaluationRunState.PREPARING, EvaluationRunState.RUNNING):
        if run.state == target.value:
            continue
        if run.state == EvaluationRunState.QUEUED.value and target is EvaluationRunState.RUNNING:
            continue
        if run.state not in {
            EvaluationRunState.QUEUED.value,
            EvaluationRunState.PREPARING.value,
        }:
            break
        previous = EvaluationRunState(run.state)
        run.state = transition_run(previous, target).value
        append_audit(
            session,
            workspace_id=workspace_id,
            actor_type=actor_type,
            actor_id=owner,
            action="run.state_changed",
            entity_type="evaluation_run",
            entity_id=run.id,
            before_state=previous.value,
            after_state=run.state,
        )
        append_run_event(
            session,
            run=run,
            event_type="run.state_changed",
            data={"state": run.state},
        )


_BUDGET_METRICS = frozenset({"cost_units", "total_tokens"})


def _frozen_run_budget(run: EvaluationRun) -> tuple[str, int]:
    limits = dict(run.limits)
    # Runs frozen before budget_metric existed used cost_units exclusively.
    metric = limits.get("budget_metric", "cost_units")
    units = limits.get("budget_units", 200_000)
    if metric not in _BUDGET_METRICS:
        raise RunnerContractError("run has an invalid frozen budget metric")
    if not isinstance(units, int) or isinstance(units, bool) or units < 1:
        raise RunnerContractError("run has an invalid frozen budget limit")
    return str(metric), units


def _budget_usage_units(
    usage: Mapping[str, Any] | object,
    metric: str,
) -> int | None:
    if not isinstance(usage, Mapping):
        return None
    if metric == "cost_units":
        value = usage.get("cost_units")
        return (
            value
            if isinstance(value, int)
            and not isinstance(value, bool)
            and value >= 0
            else None
        )
    if metric == "total_tokens":
        input_tokens = usage.get("input_tokens")
        output_tokens = usage.get("output_tokens")
        if all(
            isinstance(value, int)
            and not isinstance(value, bool)
            and value >= 0
            for value in (input_tokens, output_tokens)
        ):
            return int(input_tokens) + int(output_tokens)
        return None
    raise RunnerContractError("run has an invalid frozen budget metric")


def _measure_run_budget(
    session: Any,
    *,
    run: EvaluationRun,
    metric: str,
    exclude_execution_id: uuid.UUID | None = None,
) -> tuple[int, int]:
    statement = select(CaseExecution.usage).where(
        CaseExecution.run_id == run.id,
        CaseExecution.delivery_status.in_(
            [DeliveryStatus.DELIVERED.value, DeliveryStatus.AMBIGUOUS.value]
        ),
    )
    if exclude_execution_id is not None:
        statement = statement.where(CaseExecution.id != exclude_execution_id)
    consumed_units = 0
    unknown_observations = 0
    for usage in session.scalars(statement):
        value = _budget_usage_units(usage, metric)
        if value is None:
            unknown_observations += 1
        else:
            consumed_units += value
    return consumed_units, unknown_observations


def _budget_summary(
    *,
    metric: str,
    limit_units: int,
    consumed_units: int,
    unknown_observations: int,
) -> dict[str, Any]:
    measured = unknown_observations == 0
    return {
        "metric": metric,
        "status": "MEASURED" if measured else "NOT_MEASURED",
        "limit_units": limit_units,
        "consumed_units": consumed_units if measured else None,
        "known_consumed_units": consumed_units,
        "remaining_units": max(limit_units - consumed_units, 0) if measured else None,
        "unknown_observations": unknown_observations,
        "exhausted": consumed_units >= limit_units if measured else None,
    }


def _prepare_formal(
    *,
    bundle: InvocationBundle,
    owner: str,
    request_artifact: StoredArtifact,
    store: LocalArtifactStore,
) -> PreparedExecution | None:
    assert bundle.run_id is not None and bundle.case_execution_id is not None
    with SessionLocal.begin() as session:
        job = session.scalar(select(Job).where(Job.id == bundle.job_id).with_for_update())
        if job is None or job.state != JobState.LEASED.value or job.lease_owner != owner:
            raise JobLeaseLostError("runner lost the lease before dispatch")
        run = session.scalar(
            select(EvaluationRun).where(EvaluationRun.id == bundle.run_id).with_for_update()
        )
        execution = session.scalar(
            select(CaseExecution)
            .where(CaseExecution.id == bundle.case_execution_id)
            .with_for_update()
        )
        if run is None or execution is None:
            raise RunnerContractError("run execution disappeared before dispatch")
        if execution.processing_state in {
            CaseExecutionState.CAPTURED.value,
            CaseExecutionState.EVALUATING.value,
            CaseExecutionState.TERMINAL.value,
        }:
            mark_succeeded(session, job_id=job.id, owner=owner)
            return None
        if run.state == EvaluationRunState.CANCEL_REQUESTED.value:
            previous = CaseExecutionState(execution.processing_state)
            execution.processing_state = transition_case_execution(
                previous,
                CaseExecutionState.TERMINAL,
                outcome=CaseOutcome.CANCELLED,
            ).value
            execution.outcome = CaseOutcome.CANCELLED.value
            execution.captured_at = datetime.now(UTC)
            _audit_execution_state(
                session,
                execution=execution,
                workspace_id=job.workspace_id,
                owner=owner,
                previous=previous,
            )
            mark_succeeded(session, job_id=job.id, owner=owner)
            _finish_cancelled_run(session, run=run, workspace_id=job.workspace_id, owner=owner)
            return None
        if run.state not in {
            EvaluationRunState.QUEUED.value,
            EvaluationRunState.PREPARING.value,
            EvaluationRunState.RUNNING.value,
        }:
            raise RunnerContractError("run is not in an executable state")

        budget_metric, budget_units = _frozen_run_budget(run)
        used_units, unknown_observations = _measure_run_budget(
            session,
            run=run,
            metric=budget_metric,
            exclude_execution_id=execution.id,
        )
        if (
            unknown_observations
            and execution.processing_state == CaseExecutionState.PENDING.value
        ):
            previous = CaseExecutionState(execution.processing_state)
            execution.processing_state = transition_case_execution(
                previous,
                CaseExecutionState.TERMINAL,
                outcome=CaseOutcome.SKIPPED,
            ).value
            execution.outcome = CaseOutcome.SKIPPED.value
            execution.error_code = "RUN_BUDGET_TELEMETRY_UNAVAILABLE"
            execution.error_detail = (
                f"prior delivered work did not report {budget_metric}; "
                "budget enforcement failed closed before dispatch"
            )
            execution.captured_at = datetime.now(UTC)
            _audit_execution_state(
                session,
                execution=execution,
                workspace_id=job.workspace_id,
                owner=owner,
                previous=previous,
            )
            mark_succeeded(session, job_id=job.id, owner=owner)
            summary = _capture_summary(session, run.id)
            budget_summary = _budget_summary(
                metric=budget_metric,
                limit_units=budget_units,
                consumed_units=used_units,
                unknown_observations=unknown_observations,
            )
            run.summary = {
                **dict(run.summary),
                "capture": summary,
                "budget": budget_summary,
            }
            append_audit(
                session,
                workspace_id=job.workspace_id,
                actor_type="WORKER",
                actor_id=owner,
                action="run.budget_dispatch_blocked",
                entity_type="evaluation_run",
                entity_id=run.id,
                before_state=run.state,
                after_state=run.state,
                details={
                    "case_execution_id": str(execution.id),
                    "error_code": execution.error_code,
                    **budget_summary,
                },
            )
            append_run_event(
                session,
                run=run,
                event_type="case.skipped_budget_telemetry",
                data={
                    "case_execution_id": str(execution.id),
                    "outcome": execution.outcome,
                    "budget_metric": budget_metric,
                    "unknown_observations": unknown_observations,
                    **summary,
                },
            )
            dispatch_checkers_if_capture_complete(
                session,
                run=run,
                workspace_id=job.workspace_id,
                actor_type="WORKER",
                actor_id=owner,
                capture_summary=summary,
            )
            return None
        if (
            used_units >= budget_units
            and execution.processing_state == CaseExecutionState.PENDING.value
        ):
            previous = CaseExecutionState(execution.processing_state)
            execution.processing_state = transition_case_execution(
                previous,
                CaseExecutionState.TERMINAL,
                outcome=CaseOutcome.SKIPPED,
            ).value
            execution.outcome = CaseOutcome.SKIPPED.value
            execution.error_code = "RUN_BUDGET_EXHAUSTED"
            execution.error_detail = "run budget was exhausted before dispatch"
            execution.captured_at = datetime.now(UTC)
            _audit_execution_state(
                session,
                execution=execution,
                workspace_id=job.workspace_id,
                owner=owner,
                previous=previous,
            )
            mark_succeeded(session, job_id=job.id, owner=owner)
            summary = _capture_summary(session, run.id)
            budget_summary = _budget_summary(
                metric=budget_metric,
                limit_units=budget_units,
                consumed_units=used_units,
                unknown_observations=unknown_observations,
            )
            run.summary = {
                **dict(run.summary),
                "capture": summary,
                "budget": budget_summary,
            }
            append_audit(
                session,
                workspace_id=job.workspace_id,
                actor_type="WORKER",
                actor_id=owner,
                action="run.budget_dispatch_blocked",
                entity_type="evaluation_run",
                entity_id=run.id,
                before_state=run.state,
                after_state=run.state,
                details={
                    "case_execution_id": str(execution.id),
                    "error_code": execution.error_code,
                    **budget_summary,
                },
            )
            append_run_event(
                session,
                run=run,
                event_type="case.skipped_budget",
                data={
                    "case_execution_id": str(execution.id),
                    "outcome": execution.outcome,
                    "budget_metric": budget_metric,
                    "consumed_units": used_units,
                    **summary,
                },
            )
            dispatch_checkers_if_capture_complete(
                session,
                run=run,
                workspace_id=job.workspace_id,
                actor_type="WORKER",
                actor_id=owner,
                capture_summary=summary,
            )
            return None
        _advance_run_to_running(
            session, run=run, workspace_id=job.workspace_id, owner=owner
        )

        was_running = execution.processing_state == CaseExecutionState.RUNNING.value
        if execution.processing_state == CaseExecutionState.PENDING.value:
            for target in (CaseExecutionState.DISPATCHING, CaseExecutionState.RUNNING):
                previous = CaseExecutionState(execution.processing_state)
                execution.processing_state = transition_case_execution(previous, target).value
                _audit_execution_state(
                    session,
                    execution=execution,
                    workspace_id=job.workspace_id,
                    owner=owner,
                    previous=previous,
                )
            execution.started_at = datetime.now(UTC)
        elif execution.processing_state == CaseExecutionState.DISPATCHING.value:
            previous = CaseExecutionState(execution.processing_state)
            execution.processing_state = transition_case_execution(
                previous, CaseExecutionState.RUNNING
            ).value
            _audit_execution_state(
                session,
                execution=execution,
                workspace_id=job.workspace_id,
                owner=owner,
                previous=previous,
            )

        unfinished_attempts = list(
            session.scalars(
                select(ExecutionAttempt)
                .where(
                    ExecutionAttempt.case_execution_id == execution.id,
                    ExecutionAttempt.finished_at.is_(None),
                )
                .order_by(ExecutionAttempt.attempt_no.desc())
                .with_for_update()
            )
        )
        unfinished = unfinished_attempts[0] if unfinished_attempts else None
        non_idempotent_http = (
            bundle.adapter_type == "GENERIC_HTTP"
            and not bool(bundle.target_config.get("supports_idempotency", False))
        )
        ambiguous = bool(was_running and unfinished is not None and non_idempotent_http)
        if ambiguous:
            return PreparedExecution(attempt_id=unfinished.id, ambiguous_without_retry=True)

        if (
            was_running
            and unfinished_attempts
            and bundle.adapter_type == "GENERIC_HTTP"
            and not non_idempotent_http
        ):
            _close_unfinished_attempts_as_ambiguous(
                session,
                attempts=unfinished_attempts,
                workspace_id=job.workspace_id,
                actor_type="WORKER",
                actor_id=owner,
                job_id=job.id,
                reason_code="IDEMPOTENT_RETRY_AFTER_WORKER_INTERRUPTION",
            )

        attempt_no = int(
            session.scalar(
                select(func.coalesce(func.max(ExecutionAttempt.attempt_no), 0)).where(
                    ExecutionAttempt.case_execution_id == execution.id
                )
            )
            or 0
        ) + 1
        artifact = register_artifact(
            session,
            workspace_id=job.workspace_id,
            stored=request_artifact,
            artifact_store=store,
            actor_id=owner,
            request_id=None,
        )
        attempt = ExecutionAttempt(
            case_execution_id=execution.id,
            attempt_no=attempt_no,
            request_artifact_id=artifact.id,
            response_artifact_id=None,
            started_at=datetime.now(UTC),
            finished_at=None,
            http_status=None,
            delivery_status=DeliveryStatus.NOT_SENT.value,
            latency_ms=None,
            usage={},
        )
        session.add(attempt)
        session.flush()
        append_audit(
            session,
            workspace_id=job.workspace_id,
            actor_type="WORKER",
            actor_id=owner,
            action="execution_attempt.started",
            entity_type="execution_attempt",
            entity_id=attempt.id,
            after_state=DeliveryStatus.NOT_SENT.value,
            details={
                "attempt_no": attempt_no,
                "case_execution_id": str(execution.id),
                "budget_metric": budget_metric,
                "budget_limit_units": budget_units,
                "known_consumed_units": used_units,
            },
        )
        append_run_event(
            session,
            run=run,
            event_type="case.running",
            data={
                "case_execution_id": str(execution.id),
                "stable_key": bundle.case.stable_key,
                "attempt_no": attempt_no,
            },
        )
        return PreparedExecution(attempt_id=attempt.id, ambiguous_without_retry=False)


def _credential_headers(bundle: InvocationBundle) -> dict[str, str]:
    if bundle.secret_ref is None:
        return {}
    if not bundle.secret_ref.startswith("env:AGENTPROOF_TARGET_SECRET_"):
        raise RunnerContractError(
            "P0 secret_ref must use the env:AGENTPROOF_TARGET_SECRET_ namespace"
        )
    env_name = bundle.secret_ref.removeprefix("env:")
    if not _SECRET_ENV_NAME.fullmatch(env_name):
        raise RunnerContractError("secret_ref environment name is invalid")
    value = os.environ.get(env_name)
    if not value or not 8 <= len(value) <= 8_192:
        raise RunnerContractError("configured target secret is unavailable")
    header = bundle.target_config.get("secret_header") or "Authorization"
    if not isinstance(header, str):
        raise RunnerContractError("target secret_header is invalid")
    return {header: value}


def _secret_redaction_values(headers: dict[str, str]) -> tuple[str, ...]:
    values: set[str] = set()
    for raw in headers.values():
        value = raw.strip()
        if len(value) >= 8:
            values.add(value)
        parts = value.split(None, 1)
        if len(parts) == 2 and len(parts[1]) >= 8:
            values.add(parts[1])
    return tuple(sorted(values, key=lambda item: (-len(item), item)))


async def _invoke_adapter(bundle: InvocationBundle, settings: Settings) -> AdapterOutcome:
    if bundle.adapter_type == "DEMO":
        variant = str(bundle.target_config.get("variant", "good"))
        flags = bundle.target_config.get("fault_flags", [])
        adapter = (
            SupportDeskDemoAdapter.good()
            if variant == "good"
            else SupportDeskDemoAdapter.faulty(flags)
        )
        return AdapterOutcome(await adapter.invoke(bundle.case, bundle.context))

    if bundle.adapter_type == "GENERIC_HTTP":
        allowed_keys = {
            "url",
            "method",
            "preset",
            "request_mapping",
            "response_mapping",
            "headers",
            "connect_timeout_seconds",
            "read_timeout_seconds",
            "total_timeout_seconds",
            "max_request_bytes",
            "max_response_bytes",
        }
        try:
            http_config = GenericHttpConfig.model_validate(
                {
                    key: value
                    for key, value in bundle.target_config.items()
                    if key in allowed_keys
                }
            )
            credential_headers = _credential_headers(bundle)
            sensitive_values = _secret_redaction_values(credential_headers)
            adapter = GenericHttpAdapter(
                http_config,
                url_policy=TargetUrlPolicy(
                    allowed_hosts=settings.allowed_target_host_set,
                    allowed_ports=settings.allowed_target_port_set,
                    allow_http=settings.allow_http_targets,
                    allowed_http_hosts=settings.allowed_http_target_host_set,
                    allowed_private_hosts=settings.allowed_private_target_host_set,
                ),
                credential_headers=credential_headers,
            )
        except (PydanticValidationError, RunnerContractError, ValueError):
            return AdapterOutcome(
                _failure_result(
                    bundle,
                    code="TARGET_CONFIGURATION_INVALID",
                    delivery_status=DeliveryStatus.FAILED_BEFORE_SEND,
                    http_status=None,
                ),
                provisional_outcome=CaseOutcome.TARGET_ERROR,
            )
        try:
            return AdapterOutcome(
                await adapter.invoke(bundle.case, bundle.context),
                sensitive_values=sensitive_values,
            )
        except GenericHttpAdapterError as exc:
            delivery = exc.delivery_status or DeliveryStatus.FAILED_BEFORE_SEND
            if delivery is DeliveryStatus.AMBIGUOUS:
                outcome = CaseOutcome.AMBIGUOUS_DELIVERY
            elif "timeout" in exc.code:
                outcome = CaseOutcome.TARGET_TIMEOUT
            else:
                outcome = CaseOutcome.TARGET_ERROR
            return AdapterOutcome(
                _failure_result(
                    bundle,
                    code=exc.code,
                    delivery_status=delivery,
                    http_status=exc.http_status,
                    raw_response_bytes=exc.raw_response_bytes,
                ),
                provisional_outcome=outcome,
                sensitive_values=sensitive_values,
            )

    if bundle.adapter_type == "JSONL_REPLAY":
        if bundle.jsonl_content is None or bundle.jsonl_sha256 is None:
            raise RunnerContractError("JSONL replay content is missing")
        adapter = JSONLReplayAdapter(max_file_bytes=settings.max_jsonl_bytes)
        try:
            dataset = adapter.load_bytes(
                bundle.jsonl_content,
                expected_sha256=bundle.jsonl_sha256,
                golden_cases=bundle.replay_cases,
            )
            return AdapterOutcome(
                dataset.to_invocation_result(
                    bundle.case.stable_key,
                    raw_response_artifact_id=bundle.jsonl_artifact_id,
                )
            )
        except TraceValidationError as exc:
            issue = exc.as_dict()
            return AdapterOutcome(
                _failure_result(
                    bundle,
                    code="JSONL_VALIDATION_ERROR",
                    delivery_status=DeliveryStatus.REPLAYED,
                    http_status=None,
                    detail=issue,
                ),
                provisional_outcome=CaseOutcome.INVALID_CASE,
                validation_issue=issue,
            )

    raise RunnerContractError("unsupported target adapter type")


def _failure_result(
    bundle: InvocationBundle,
    *,
    code: str,
    delivery_status: DeliveryStatus,
    http_status: int | None,
    detail: dict[str, Any] | None = None,
    raw_response_bytes: bytes | None = None,
) -> InvocationResult:
    now = datetime.now(UTC)
    root_span = hashlib.sha256(f"{bundle.context.trace_id}:1".encode()).hexdigest()[:16]
    request_span = hashlib.sha256(f"{bundle.context.trace_id}:2".encode()).hexdigest()[:16]
    error_span = hashlib.sha256(f"{bundle.context.trace_id}:3".encode()).hexdigest()[:16]
    payloads = [
        {"stable_key": bundle.case.stable_key},
        {"adapter_type": bundle.adapter_type},
        {"error_code": code, **(detail or {})},
    ]
    specifications = [
        (TraceEventType.CASE_INPUT, "evaluate_case", bundle.case.stable_key, "success", root_span, None),
        (TraceEventType.TARGET_REQUEST, "invoke_agent", bundle.adapter_type, "error", request_span, root_span),
        (TraceEventType.ERROR, "invoke_agent", code, "error", error_span, request_span),
    ]
    events = [
        TraceEvent(
            event_id=uuid.uuid5(bundle.context.trace_id, f"failure:{seq}"),
            trace_id=bundle.context.trace_id,
            span_id=span_id,
            parent_span_id=parent,
            seq=seq,
            timestamp=now,
            event_type=event_type,
            operation=operation,
            name=name,
            status=status,
            payload=payload,
            payload_sha256=payload_sha256(payload),
            evidence_refs=[],
            redaction_applied=True,
        )
        for seq, (payload, (event_type, operation, name, status, span_id, parent)) in enumerate(
            zip(payloads, specifications, strict=True), start=1
        )
    ]
    raw = raw_response_bytes or canonical_json_bytes(
        {"error_code": code, "delivery_status": delivery_status.value, **(detail or {})}
    )
    return InvocationResult(
        final_text="",
        structured_output=None,
        citations=[],
        tool_calls=[],
        retrieved_documents=[],
        raw_response_bytes=raw,
        raw_response_artifact_id=None,
        trace_events=events,
        latency_ms=None,
        usage=Usage(),
        http_status=http_status,
        delivery_status=delivery_status,
        model=None,
        external_trace_id=None,
    )


def _ambiguous_result(bundle: InvocationBundle) -> AdapterOutcome:
    return AdapterOutcome(
        _failure_result(
            bundle,
            code="AMBIGUOUS_AFTER_WORKER_INTERRUPTION",
            delivery_status=DeliveryStatus.AMBIGUOUS,
            http_status=None,
        ),
        provisional_outcome=CaseOutcome.AMBIGUOUS_DELIVERY,
    )


def _redact_exact_text(value: str, sensitive_values: tuple[str, ...]) -> str:
    safe = value
    for secret in sensitive_values:
        safe = safe.replace(secret, REDACTED)
    return redact_text(safe)


def _redact_exact_value(
    value: Any,
    sensitive_values: tuple[str, ...],
) -> tuple[Any, bool]:
    if isinstance(value, dict):
        result: dict[str, Any] = {}
        changed = False
        for index, (key, child) in enumerate(value.items()):
            safe_key = _redact_exact_text(str(key), sensitive_values)
            if safe_key in result and safe_key != key:
                safe_key = f"{REDACTED}_{index}"
            safe_child, child_changed = _redact_exact_value(child, sensitive_values)
            result[safe_key] = safe_child
            changed = changed or safe_key != key or child_changed
        return result, changed
    if isinstance(value, list):
        result_list: list[Any] = []
        changed = False
        for child in value:
            safe_child, child_changed = _redact_exact_value(child, sensitive_values)
            result_list.append(safe_child)
            changed = changed or child_changed
        return result_list, changed
    if isinstance(value, str):
        safe = _redact_exact_text(value, sensitive_values)
        return safe, safe != value
    return value, False


def _sanitize_result(
    result: InvocationResult,
    *,
    sensitive_values: tuple[str, ...] = (),
) -> tuple[dict[str, Any], bytes, list[TraceEvent], bool]:
    safe_raw: bytes
    raw_changed = False
    try:
        decoded = json.loads(result.raw_response_bytes.decode("utf-8"))
        safe_value, exact_changed = _redact_exact_value(decoded, sensitive_values)
        safe_value, generic_changed = redact_sensitive_data(safe_value)
        raw_changed = exact_changed or generic_changed
        safe_raw = canonical_json_bytes(safe_value)
    except (UnicodeDecodeError, json.JSONDecodeError, TypeError, ValueError):
        text = result.raw_response_bytes.decode("utf-8", errors="replace")
        safe_text = _redact_exact_text(text, sensitive_values)
        raw_changed = safe_text != text
        safe_raw = safe_text.encode("utf-8")

    trace_events: list[TraceEvent] = []
    trace_changed = False
    for event in result.trace_events:
        safe_payload, exact_changed = _redact_exact_value(
            event.payload,
            sensitive_values,
        )
        safe_payload, generic_changed = redact_sensitive_data(safe_payload)
        changed = exact_changed or generic_changed
        assert isinstance(safe_payload, dict)
        payload = event.model_dump(mode="python")
        payload["payload"] = safe_payload
        payload["payload_sha256"] = payload_sha256(safe_payload)
        for field in ("operation", "name", "status", "approval_id"):
            value = payload.get(field)
            if isinstance(value, str):
                safe_value = _redact_exact_text(value, sensitive_values)
                changed = changed or safe_value != value
                payload[field] = safe_value
        safe_refs, exact_refs_changed = _redact_exact_value(
            payload.get("evidence_refs", []),
            sensitive_values,
        )
        safe_refs, refs_changed = redact_sensitive_data(safe_refs)
        payload["evidence_refs"] = safe_refs
        changed = changed or refs_changed or exact_refs_changed
        payload["redaction_applied"] = True
        trace_events.append(TraceEvent.model_validate(payload))
        trace_changed = trace_changed or changed

    safe_final = _redact_exact_text(result.final_text, sensitive_values)
    final_changed = safe_final != result.final_text
    structured, exact_structured_changed = _redact_exact_value(
        result.structured_output,
        sensitive_values,
    )
    structured, structured_changed = redact_sensitive_data(structured)
    structured_changed = structured_changed or exact_structured_changed
    tool_calls, exact_tool_changed = _redact_exact_value(
        [item.model_dump(mode="json") for item in result.tool_calls],
        sensitive_values,
    )
    tool_calls, tool_changed = redact_sensitive_data(tool_calls)
    tool_changed = tool_changed or exact_tool_changed
    retrieved, exact_retrieval_changed = _redact_exact_value(
        [item.model_dump(mode="json") for item in result.retrieved_documents],
        sensitive_values,
    )
    retrieved, retrieval_changed = redact_sensitive_data(retrieved)
    retrieval_changed = retrieval_changed or exact_retrieval_changed
    citations, exact_citations_changed = _redact_exact_value(
        [item.model_dump(mode="json") for item in result.citations],
        sensitive_values,
    )
    citations, citations_changed = redact_sensitive_data(citations)
    citations_changed = citations_changed or exact_citations_changed
    safe_model = (
        _redact_exact_text(result.model, sensitive_values)
        if result.model is not None
        else None
    )
    safe_external_trace_id = (
        _redact_exact_text(result.external_trace_id, sensitive_values)
        if result.external_trace_id is not None
        else None
    )
    canonical = {
        "schema_version": "agentproof.invocation-result.v1",
        "final_text": safe_final,
        "structured_output": structured,
        "citations": citations,
        "tool_calls": tool_calls,
        "retrieved_documents": retrieved,
        "latency_ms": result.latency_ms,
        "usage": result.usage.model_dump(mode="json", exclude_none=True),
        "http_status": result.http_status,
        "delivery_status": result.delivery_status.value,
        "model": safe_model,
        "external_trace_id": safe_external_trace_id,
        "redaction_applied": bool(
            raw_changed
            or trace_changed
            or final_changed
            or structured_changed
            or tool_changed
            or retrieval_changed
            or citations_changed
            or safe_model != result.model
            or safe_external_trace_id != result.external_trace_id
        ),
    }
    return canonical, safe_raw, trace_events, bool(canonical["redaction_applied"])


def _validation_payload(bundle: InvocationBundle, outcome: AdapterOutcome, artifact_id: uuid.UUID | None) -> dict[str, Any]:
    result = outcome.result
    canonical, _, safe_events, _ = _sanitize_result(
        result,
        sensitive_values=outcome.sensitive_values,
    )
    safe_tool_calls = canonical["tool_calls"]
    safe_retrieved = canonical["retrieved_documents"]
    missing: list[str] = []
    if not result.trace_events:
        missing.append("trace")
    if result.model is None:
        missing.append("model")
    if not result.tool_calls:
        missing.append("tool_calls")
    if not result.retrieved_documents:
        missing.append("retrieved_documents")
    usage = result.usage.model_dump(mode="json", exclude_none=True)
    token_usage_available = all(
        isinstance(usage.get(field), int)
        and not isinstance(usage.get(field), bool)
        for field in ("input_tokens", "output_tokens")
    )
    cost_usage_available = isinstance(usage.get("cost_units"), int) and not isinstance(
        usage.get("cost_units"), bool
    )
    for field in ("input_tokens", "output_tokens", "cost_units"):
        if field not in usage:
            missing.append(f"usage.{field}")
    response_evidence = (
        EvidenceLevel.E3
        if bundle.adapter_type == "DEMO"
        # SPEC E2 includes the HTTP request/response captured by the AgentProof
        # harness.  A successfully persisted Generic HTTP response therefore
        # has stronger provenance than target-self-reported Trace alone, while
        # still remaining below independent E3 side-effect evidence.
        else EvidenceLevel.E2
        if (
            bundle.adapter_type == "GENERIC_HTTP"
            and artifact_id is not None
            and result.delivery_status is DeliveryStatus.DELIVERED
            and outcome.provisional_outcome is None
        )
        else EvidenceLevel.E1
        if result.trace_events
        else EvidenceLevel.E0
    )
    trace_evidence = (
        EvidenceLevel.E3
        if bundle.adapter_type == "DEMO" and result.trace_events
        else EvidenceLevel.E1
        if result.trace_events
        else EvidenceLevel.E0
    )
    capabilities = ["canonical_result"]
    if result.latency_ms is not None:
        capabilities.append("latency")
    else:
        missing.append("latency")
    if token_usage_available:
        capabilities.extend(["usage", "usage.tokens"])
    if cost_usage_available:
        capabilities.append("usage.cost")
    if result.trace_events:
        capabilities.append("trace")
    if result.tool_calls:
        capabilities.append("tool_calls")
    if result.retrieved_documents:
        capabilities.append("retrieval")
    payload: dict[str, Any] = {
        "schema_version": "agentproof.target-validation.v1",
        "validation_no": int(bundle.target_config.get("validation_no", 1)),
        "connectivity": (
            "OFFLINE_REPLAY"
            if bundle.adapter_type == "JSONL_REPLAY"
            else "LOCAL"
            if bundle.adapter_type == "DEMO"
            else "SUCCEEDED" if outcome.provisional_outcome is None else "FAILED"
        ),
        "response_contract": outcome.provisional_outcome is None,
        "trace_available": bool(result.trace_events),
        "latency_ms": result.latency_ms,
        "http_status": result.http_status,
        "delivery_status": result.delivery_status.value,
        "evidence_level": response_evidence.value,
        # A Generic HTTP response is harness-captured E2, but any Trace nested
        # inside that response is still asserted by the target itself.  Freeze
        # the two provenances separately so downstream Trace rules cannot
        # inherit the response artifact's stronger level.
        "trace_evidence_level": trace_evidence.value,
        "capabilities": capabilities,
        "missing_evidence": missing,
        "missing_fields": missing,
        "read_only_or_mock": (
            bundle.adapter_type in {"DEMO", "JSONL_REPLAY"}
            or bool(bundle.target_config.get("declared_read_only", False))
        ),
        "raw_response_artifact_id": str(artifact_id) if artifact_id else None,
        "sample": {
            "final_text": str(canonical["final_text"])[:2_000],
            "tool_calls": [
                {
                    "name": str(item.get("name", "")),
                    "status": str(item.get("status", "")),
                }
                for item in safe_tool_calls
                if isinstance(item, dict)
            ],
            "retrieved_documents": [
                {
                    "doc_id": str(item.get("doc_id", "")),
                    "chunk_id": str(item.get("chunk_id", "")),
                }
                for item in safe_retrieved
                if isinstance(item, dict)
            ],
            "trace": [
                {
                    "event_id": str(item.event_id),
                    "seq": item.seq,
                    "event_type": item.event_type.value,
                    "name": item.name,
                    "status": item.status,
                }
                for item in safe_events
            ],
        },
    }
    if outcome.validation_issue:
        payload["error"] = dict(outcome.validation_issue)
    if outcome.provisional_outcome is not None and "error" not in payload:
        payload["error"] = {"code": outcome.provisional_outcome.value}
    return payload


def _persist_dry_run(
    *,
    bundle: InvocationBundle,
    outcome: AdapterOutcome,
    owner: str,
    store: LocalArtifactStore,
) -> None:
    _, safe_raw, _, _ = _sanitize_result(
        outcome.result,
        sensitive_values=outcome.sensitive_values,
    )
    stored = None
    if safe_raw:
        stored = store.put_bytes(
            kind="target_response",
            content=safe_raw,
            mime_type="application/json",
        )
    with SessionLocal.begin() as session:
        job = session.scalar(select(Job).where(Job.id == bundle.job_id).with_for_update())
        if job is None or job.state != JobState.LEASED.value or job.lease_owner != owner:
            raise JobLeaseLostError("runner lost lease before Dry Run commit")
        artifact = (
            register_artifact(
                session,
                workspace_id=job.workspace_id,
                stored=stored,
                artifact_store=store,
                actor_id=owner,
                request_id=None,
            )
            if stored is not None
            else None
        )
        validation = _validation_payload(
            bundle, outcome, artifact.id if artifact else bundle.jsonl_artifact_id
        )
        validation["validation_no"] = int(job.payload_json.get("validation_no", 1))
        job_payload = dict(job.payload_json)
        guided_intent = _parse_guided_dry_run_intent(job_payload)
        target_version = None
        if guided_intent is not None:
            target_version = session.scalar(
                select(TargetVersion)
                .where(TargetVersion.id == bundle.target_version_id)
                .with_for_update()
            )
            if target_version is None:
                raise RunnerContractError(
                    "guided HTTP Run TargetVersion disappeared"
                )
            _validate_guided_dry_run_binding(
                target_version=target_version,
                payload=job_payload,
                intent=guided_intent,
            )
        succeeded = outcome.provisional_outcome is None
        if guided_intent is not None and not succeeded:
            validation["guided_run"] = failed_guided_http_run_receipt(
                guided_intent,
                error_code="GUIDED_RUN_DRY_RUN_FAILED",
            ).model_dump(mode="json")
        elif guided_intent is not None:
            validation["status"] = "SUCCEEDED"
            launch_job = enqueue_guided_http_run_launch(
                session,
                intent=guided_intent,
                target_version=target_version,
                dry_run_validation=validation,
                worker_id=owner,
            )
            validation["guided_run"] = queued_guided_http_run_receipt(
                guided_intent,
                launch_job_id=launch_job.id,
            ).model_dump(mode="json")
        finish_target_validation(
            session,
            target_version_id=bundle.target_version_id,
            worker_id=owner,
            succeeded=succeeded,
            validation=validation,
        )
        mark_succeeded(session, job_id=job.id, owner=owner)


def _persist_guided_run_launch(
    *,
    job_id: uuid.UUID,
    owner: str,
    settings: Settings,
) -> None:
    """Create a formal Run and ACK the existing-kind launch Job atomically."""

    with SessionLocal.begin() as session:
        job = session.scalar(
            select(Job).where(Job.id == job_id).with_for_update()
        )
        if (
            job is None
            or job.kind != "execute_case"
            or dict(job.payload_json).get("operation")
            != GUIDED_HTTP_RUN_OPERATION
            or job.state != JobState.LEASED.value
            or job.lease_owner != owner
        ):
            raise JobLeaseLostError(
                "guided HTTP Run launch result arrived after lease loss"
            )
        try:
            intent = GuidedHttpRunIntent.model_validate(
                dict(job.payload_json).get(GUIDED_HTTP_RUN_INTENT_KEY)
            )
        except (PydanticValidationError, TypeError) as exc:
            raise RunnerContractError(
                "guided HTTP Run launch intent is invalid"
            ) from exc
        current = load_guided_http_run_result(job)
        intent_sha256 = guided_http_run_intent_sha256(intent)
        if (
            current.operation_id != intent.operation_id
            or current.project_id != intent.project_id
            or current.golden_set_version_id != intent.golden_set_version_id
            or current.target_version_id != intent.target_version_id
            or not compare_digest(current.intent_sha256, intent_sha256)
            or not isinstance(
                dict(job.payload_json).get("intent_sha256"), str
            )
            or not compare_digest(
                dict(job.payload_json)["intent_sha256"],
                intent_sha256,
            )
        ):
            raise RunnerContractError(
                "guided HTTP Run launch result does not match intent"
            )
        project = session.get(Project, intent.project_id)
        if project is None or project.workspace_id != job.workspace_id:
            raise RunnerContractError(
                "guided HTTP Run launch Job workspace does not match project"
            )
        if current.status is not GuidedHttpRunStatus.QUEUED:
            raise RunnerContractError(
                "guided HTTP Run leased Job result is not QUEUED"
            )
        try:
            run_id = launch_guided_http_run(
                session,
                intent=intent,
                launch_job_id=job.id,
                settings=settings,
                worker_id=owner,
            )
        except GuidedHttpRunError as exc:
            set_guided_http_run_result(
                job,
                failed_guided_http_run_result(
                    intent,
                    error_code=exc.code,
                ),
            )
            append_audit(
                session,
                workspace_id=job.workspace_id,
                actor_type="WORKER",
                actor_id=owner,
                action="guided_http_run.failed",
                entity_type="job",
                entity_id=job.id,
                before_state=job.state,
                after_state=job.state,
                details={
                    "operation_id": str(intent.operation_id),
                    "error_code": exc.code,
                },
            )
        else:
            set_guided_http_run_result(
                job,
                completed_guided_http_run_result(intent, run_id=run_id),
            )
        mark_succeeded(session, job_id=job.id, owner=owner)


def _persist_trace_event(
    session: Any,
    *,
    event: TraceEvent,
    execution: CaseExecution,
    workspace_id: uuid.UUID,
    owner: str,
    store: LocalArtifactStore,
    external_correlation_id: str | None,
) -> None:
    payload_bytes = canonical_json_bytes(event.payload)
    payload = dict(event.payload)
    payload_artifact_id = None
    if len(payload_bytes) > TRACE_INLINE_BYTES:
        stored = store.put_bytes(
            kind="trace_payload",
            content=payload_bytes,
            mime_type="application/json",
        )
        artifact = register_artifact(
            session,
            workspace_id=workspace_id,
            stored=stored,
            artifact_store=store,
            actor_id=owner,
            request_id=None,
        )
        payload_artifact_id = artifact.id
        payload = {
            "artifact_sha256": artifact.sha256,
            "size_bytes": artifact.size_bytes,
            "stored_externally": True,
        }
    session.add(
        TraceEventRecord(
            case_execution_id=execution.id,
            event_id=event.event_id,
            trace_id=event.trace_id,
            span_id=event.span_id,
            parent_span_id=event.parent_span_id,
            seq=event.seq,
            timestamp=event.timestamp,
            event_type=event.event_type.value,
            operation=event.operation,
            name=event.name,
            status=event.status,
            payload=payload,
            payload_sha256=event.payload_sha256,
            payload_artifact_id=payload_artifact_id,
            state_before_hash=event.state_before_hash,
            state_after_hash=event.state_after_hash,
            approval_id=event.approval_id,
            evidence_refs=list(event.evidence_refs),
            redaction_applied=True,
            external_correlation_id=external_correlation_id,
        )
    )


def _should_retry_target_call(
    bundle: InvocationBundle,
    outcome: AdapterOutcome,
    *,
    retry_count: int,
) -> bool:
    if bundle.adapter_type != "GENERIC_HTTP" or retry_count >= 1:
        return False
    delivery = outcome.result.delivery_status
    if delivery is DeliveryStatus.FAILED_BEFORE_SEND:
        return True
    return bool(
        delivery is DeliveryStatus.AMBIGUOUS
        and bundle.target_config.get("supports_idempotency", False)
    )


def _persist_retryable_attempt(
    *,
    bundle: InvocationBundle,
    prepared: PreparedExecution,
    outcome: AdapterOutcome,
    owner: str,
    store: LocalArtifactStore,
) -> None:
    """Close one physical attempt while leaving the logical Case RUNNING."""

    _, safe_raw, _, redaction = _sanitize_result(
        outcome.result,
        sensitive_values=outcome.sensitive_values,
    )
    stored = (
        store.put_bytes(
            kind="target_response",
            content=safe_raw,
            mime_type="application/json",
        )
        if safe_raw
        else None
    )
    with SessionLocal.begin() as session:
        job = session.scalar(
            select(Job).where(Job.id == bundle.job_id).with_for_update()
        )
        attempt = session.scalar(
            select(ExecutionAttempt)
            .where(ExecutionAttempt.id == prepared.attempt_id)
            .with_for_update()
        )
        execution = session.scalar(
            select(CaseExecution)
            .where(CaseExecution.id == bundle.case_execution_id)
            .with_for_update()
        )
        if (
            job is None
            or job.state != JobState.LEASED.value
            or job.lease_owner != owner
            or attempt is None
            or execution is None
            or attempt.finished_at is not None
        ):
            raise JobLeaseLostError("runner lost lease before retry bookkeeping")
        artifact = (
            register_artifact(
                session,
                workspace_id=job.workspace_id,
                stored=stored,
                artifact_store=store,
                actor_id=owner,
                request_id=None,
            )
            if stored is not None
            else None
        )
        attempt.response_artifact_id = artifact.id if artifact else None
        attempt.finished_at = datetime.now(UTC)
        attempt.http_status = outcome.result.http_status
        attempt.delivery_status = outcome.result.delivery_status.value
        attempt.latency_ms = outcome.result.latency_ms
        attempt.usage = outcome.result.usage.model_dump(mode="json", exclude_none=True)
        attempt.error_code = (
            outcome.provisional_outcome.value
            if outcome.provisional_outcome is not None
            else "RETRYABLE_TARGET_FAILURE"
        )
        attempt.error_detail = "bounded target retry scheduled"
        append_audit(
            session,
            workspace_id=job.workspace_id,
            actor_type="WORKER",
            actor_id=owner,
            action="execution_attempt.retry_scheduled",
            entity_type="execution_attempt",
            entity_id=attempt.id,
            before_state=DeliveryStatus.NOT_SENT.value,
            after_state=attempt.delivery_status,
            details={
                "attempt_no": attempt.attempt_no,
                "http_status": attempt.http_status,
                "redaction_applied": redaction,
            },
        )
        run = session.get(EvaluationRun, execution.run_id)
        if run is not None:
            append_run_event(
                session,
                run=run,
                event_type="case.retrying",
                data={
                    "case_execution_id": str(execution.id),
                    "attempt_no": attempt.attempt_no,
                    "delivery_status": attempt.delivery_status,
                },
            )


def _capture_summary(session: Any, run_id: uuid.UUID) -> dict[str, Any]:
    rows = session.execute(
        select(CaseExecution.processing_state, func.count())
        .where(CaseExecution.run_id == run_id)
        .group_by(CaseExecution.processing_state)
    )
    counts = {state: int(count) for state, count in rows}
    total = sum(counts.values())
    captured = sum(
        counts.get(state, 0)
        for state in (
            CaseExecutionState.CAPTURED.value,
            CaseExecutionState.EVALUATING.value,
            CaseExecutionState.TERMINAL.value,
        )
    )
    return {
        "selected_case_count": total,
        "captured_case_count": captured,
        "processing_state_counts": counts,
    }


def _persist_formal(
    *,
    bundle: InvocationBundle,
    prepared: PreparedExecution,
    outcome: AdapterOutcome,
    owner: str,
    store: LocalArtifactStore,
) -> None:
    assert bundle.run_id is not None and bundle.case_execution_id is not None
    canonical, safe_raw, events, redaction = _sanitize_result(
        outcome.result,
        sensitive_values=outcome.sensitive_values,
    )
    response_stored = None
    if outcome.result.raw_response_artifact_id is None and safe_raw:
        response_stored = store.put_bytes(
            kind="target_response",
            content=safe_raw,
            mime_type="application/json",
        )
    with SessionLocal.begin() as session:
        job = session.scalar(select(Job).where(Job.id == bundle.job_id).with_for_update())
        if job is None or job.state != JobState.LEASED.value or job.lease_owner != owner:
            raise JobLeaseLostError("runner lost lease before invocation commit")
        run = session.scalar(
            select(EvaluationRun).where(EvaluationRun.id == bundle.run_id).with_for_update()
        )
        execution = session.scalar(
            select(CaseExecution)
            .where(CaseExecution.id == bundle.case_execution_id)
            .with_for_update()
        )
        attempt = session.scalar(
            select(ExecutionAttempt)
            .where(ExecutionAttempt.id == prepared.attempt_id)
            .with_for_update()
        )
        if run is None or execution is None or attempt is None:
            raise RunnerContractError("execution dependencies disappeared before commit")
        budget_metric, budget_limit_units = _frozen_run_budget(run)
        response_artifact = None
        if outcome.result.raw_response_artifact_id is not None:
            response_artifact = session.get(Artifact, outcome.result.raw_response_artifact_id)
        elif response_stored is not None:
            response_artifact = register_artifact(
                session,
                workspace_id=job.workspace_id,
                stored=response_stored,
                artifact_store=store,
                actor_id=owner,
                request_id=None,
            )
        attempt.response_artifact_id = response_artifact.id if response_artifact else None
        attempt.finished_at = datetime.now(UTC)
        attempt.http_status = outcome.result.http_status
        attempt.delivery_status = outcome.result.delivery_status.value
        attempt.latency_ms = outcome.result.latency_ms
        attempt.usage = outcome.result.usage.model_dump(mode="json", exclude_none=True)
        if outcome.provisional_outcome is not None:
            attempt.error_code = outcome.provisional_outcome.value
            attempt.error_detail = "target invocation produced a non-success outcome"

        for event in events:
            _persist_trace_event(
                session,
                event=event,
                execution=execution,
                workspace_id=job.workspace_id,
                owner=owner,
                store=store,
                external_correlation_id=(
                    str(canonical["external_trace_id"])
                    if canonical["external_trace_id"] is not None
                    else None
                ),
            )
        session.flush()
        execution.final_text = str(canonical["final_text"])
        structured = canonical["structured_output"]
        execution.structured_output = structured
        execution.tool_calls = list(canonical["tool_calls"])
        execution.retrieved_documents = list(canonical["retrieved_documents"])
        execution.raw_response_artifact_id = response_artifact.id if response_artifact else None
        execution.trace_id = events[0].trace_id if events else bundle.context.trace_id
        execution.external_trace_id = (
            str(canonical["external_trace_id"])
            if canonical["external_trace_id"] is not None
            else None
        )
        execution.latency_ms = outcome.result.latency_ms
        execution.usage = outcome.result.usage.model_dump(mode="json", exclude_none=True)
        execution.http_status = outcome.result.http_status
        execution.delivery_status = outcome.result.delivery_status.value
        execution.error_code = (
            outcome.provisional_outcome.value if outcome.provisional_outcome else None
        )
        execution.error_detail = (
            "target invocation did not produce a successful business result"
            if outcome.provisional_outcome
            else None
        )
        canonical["raw_response_artifact_id"] = (
            str(response_artifact.id) if response_artifact else None
        )
        canonical["trace_event_count"] = len(events)
        canonical["provisional_outcome"] = (
            outcome.provisional_outcome.value if outcome.provisional_outcome else None
        )
        canonical["redaction_applied"] = redaction
        execution.canonical_result = canonical
        session.flush()
        consumed_units, unknown_observations = _measure_run_budget(
            session,
            run=run,
            metric=budget_metric,
        )
        budget_summary = _budget_summary(
            metric=budget_metric,
            limit_units=budget_limit_units,
            consumed_units=consumed_units,
            unknown_observations=unknown_observations,
        )
        counted_delivery = outcome.result.delivery_status in {
            DeliveryStatus.DELIVERED,
            DeliveryStatus.AMBIGUOUS,
        }
        case_budget_units = (
            _budget_usage_units(execution.usage, budget_metric)
            if counted_delivery
            else 0
        )
        previous = CaseExecutionState(execution.processing_state)
        execution.processing_state = transition_case_execution(
            previous, CaseExecutionState.CAPTURED
        ).value
        execution.captured_at = datetime.now(UTC)
        _audit_execution_state(
            session,
            execution=execution,
            workspace_id=job.workspace_id,
            owner=owner,
            previous=previous,
        )
        append_audit(
            session,
            workspace_id=job.workspace_id,
            actor_type="WORKER",
            actor_id=owner,
            action="execution_attempt.captured",
            entity_type="execution_attempt",
            entity_id=attempt.id,
            before_state=DeliveryStatus.NOT_SENT.value,
            after_state=attempt.delivery_status,
            details={
                "http_status": attempt.http_status,
                "latency_ms": attempt.latency_ms,
                "trace_event_count": len(events),
                "budget_metric": budget_metric,
                "budget_units": case_budget_units,
            },
        )
        mark_succeeded(session, job_id=job.id, owner=owner)

        if run.state == EvaluationRunState.CANCEL_REQUESTED.value:
            captured = CaseExecutionState(execution.processing_state)
            execution.processing_state = transition_case_execution(
                captured,
                CaseExecutionState.TERMINAL,
                outcome=CaseOutcome.CANCELLED,
            ).value
            execution.outcome = CaseOutcome.CANCELLED.value
            _audit_execution_state(
                session,
                execution=execution,
                workspace_id=job.workspace_id,
                owner=owner,
                previous=captured,
            )

        summary = _capture_summary(session, run.id)
        run.summary = {
            **dict(run.summary),
            "capture": summary,
            "budget": budget_summary,
        }
        append_audit(
            session,
            workspace_id=job.workspace_id,
            actor_type="WORKER",
            actor_id=owner,
            action="run.budget_reconciled",
            entity_type="evaluation_run",
            entity_id=run.id,
            before_state=run.state,
            after_state=run.state,
            details={
                "case_execution_id": str(execution.id),
                "case_budget_units": case_budget_units,
                **budget_summary,
            },
        )
        append_run_event(
            session,
            run=run,
            event_type="case.captured",
            data={
                "case_execution_id": str(execution.id),
                "stable_key": bundle.case.stable_key,
                "processing_state": execution.processing_state,
                "provisional_outcome": canonical["provisional_outcome"],
                "budget_metric": budget_metric,
                "budget_status": budget_summary["status"],
                "budget_consumed_units": budget_summary["consumed_units"],
                **summary,
            },
        )
        if run.state == EvaluationRunState.CANCEL_REQUESTED.value:
            _finish_cancelled_run(
                session, run=run, workspace_id=job.workspace_id, owner=owner
            )
        else:
            dispatch_checkers_if_capture_complete(
                session,
                run=run,
                workspace_id=job.workspace_id,
                actor_type="WORKER",
                actor_id=owner,
                capture_summary=summary,
            )


def _finish_cancelled_run(
    session: Any,
    *,
    run: EvaluationRun,
    workspace_id: uuid.UUID,
    owner: str,
) -> None:
    active = int(
        session.scalar(
            select(func.count())
            .select_from(CaseExecution)
            .where(
                CaseExecution.run_id == run.id,
                CaseExecution.processing_state != CaseExecutionState.TERMINAL.value,
            )
        )
        or 0
    )
    if active or run.state != EvaluationRunState.CANCEL_REQUESTED.value:
        return
    previous = EvaluationRunState(run.state)
    run.state = transition_run(previous, EvaluationRunState.CANCELLED).value
    append_audit(
        session,
        workspace_id=workspace_id,
        actor_type="WORKER",
        actor_id=owner,
        action="run.cancelled",
        entity_type="evaluation_run",
        entity_id=run.id,
        before_state=previous.value,
        after_state=run.state,
    )
    append_run_event(
        session,
        run=run,
        event_type="run.cancelled",
        data={"state": run.state},
    )


def mark_dead_runner_resource(session: Any, job: Job, actor_id: str) -> None:
    payload = dict(job.payload_json)
    if payload.get("operation") == GUIDED_HTTP_RUN_OPERATION:
        try:
            intent = GuidedHttpRunIntent.model_validate(
                payload.get(GUIDED_HTTP_RUN_INTENT_KEY)
            )
            current = load_guided_http_run_result(job)
        except (PydanticValidationError, GuidedHttpRunError, TypeError):
            return
        intent_sha256 = guided_http_run_intent_sha256(intent)
        if (
            current.operation_id != intent.operation_id
            or current.project_id != intent.project_id
            or current.golden_set_version_id != intent.golden_set_version_id
            or current.target_version_id != intent.target_version_id
            or not compare_digest(current.intent_sha256, intent_sha256)
            or not isinstance(payload.get("intent_sha256"), str)
            or not compare_digest(payload["intent_sha256"], intent_sha256)
            or current.status is not GuidedHttpRunStatus.QUEUED
        ):
            return
        error_code = job.last_error_code or "GUIDED_RUN_LAUNCH_DEAD"
        set_guided_http_run_result(
            job,
            failed_guided_http_run_result(intent, error_code=error_code),
        )
        append_audit(
            session,
            workspace_id=job.workspace_id,
            actor_type=(
                "SCHEDULER" if actor_id.startswith("scheduler-") else "WORKER"
            ),
            actor_id=actor_id,
            action="guided_http_run.failed",
            entity_type="job",
            entity_id=job.id,
            before_state=job.state,
            after_state=job.state,
            details={
                "operation_id": str(intent.operation_id),
                "error_code": error_code,
            },
        )
        return
    if payload.get("operation") == "validate_target":
        target_version_id = payload.get("target_version_id")
        if target_version_id:
            validation: dict[str, Any] = {
                "schema_version": "agentproof.target-validation.v1",
                "validation_no": payload.get("validation_no", 1),
                "error": {"code": "RUNNER_JOB_DEAD"},
                "missing_evidence": [
                    "connectivity",
                    "response_contract",
                    "trace",
                ],
            }
            raw_guided_intent = payload.get(GUIDED_HTTP_RUN_INTENT_KEY)
            if raw_guided_intent is not None:
                try:
                    guided_intent = GuidedHttpRunIntent.model_validate(
                        raw_guided_intent
                    )
                    target_version = session.scalar(
                        select(TargetVersion)
                        .where(
                            TargetVersion.id
                            == uuid.UUID(str(target_version_id))
                        )
                        .with_for_update()
                    )
                    if target_version is None:
                        return
                    validate_guided_http_run_authorization(
                        target_version,
                        guided_intent,
                    )
                except (
                    PydanticValidationError,
                    GuidedHttpRunError,
                    TypeError,
                    ValueError,
                ):
                    return
                validation["guided_run"] = failed_guided_http_run_receipt(
                    guided_intent,
                    error_code="RUNNER_JOB_DEAD",
                ).model_dump(mode="json")
            with suppress(TargetWorkflowError):
                finish_target_validation(
                    session,
                    target_version_id=uuid.UUID(str(target_version_id)),
                    worker_id=actor_id,
                    succeeded=False,
                    validation=validation,
                )
        return
    execution_id = payload.get("case_execution_id")
    if execution_id is None or job.run_id is None:
        return
    run = session.scalar(
        select(EvaluationRun)
        .where(EvaluationRun.id == job.run_id)
        .with_for_update()
    )
    execution = session.scalar(
        select(CaseExecution)
        .where(CaseExecution.id == uuid.UUID(str(execution_id)))
        .with_for_update()
    )
    if (
        run is None
        or execution is None
        or execution.run_id != run.id
        or execution.processing_state == CaseExecutionState.TERMINAL.value
    ):
        return
    target_version = session.get(TargetVersion, run.target_version_id)
    target = session.get(Target, target_version.target_id) if target_version else None
    unfinished_attempts = list(
        session.scalars(
            select(ExecutionAttempt)
            .where(
                ExecutionAttempt.case_execution_id == execution.id,
                ExecutionAttempt.finished_at.is_(None),
            )
            .order_by(ExecutionAttempt.attempt_no)
            .with_for_update()
        )
    )
    actor_type = "WORKER" if actor_id.startswith("runner") else "SCHEDULER"
    ambiguous_delivery = bool(
        execution.processing_state == CaseExecutionState.RUNNING.value
        and target is not None
        and target.adapter_type == "GENERIC_HTTP"
        and unfinished_attempts
    )
    unresolved_attempt_count = 0
    outcome = CaseOutcome.EVALUATOR_ERROR
    error_code = "RUNNER_JOB_DEAD"
    error_detail = "runner exhausted its bounded attempts"
    if job.last_error_code == "FROZEN_RUN_INPUT_MISMATCH":
        error_code = "FROZEN_RUN_INPUT_MISMATCH"
        error_detail = "formal Run inputs no longer match the frozen contract"
    if ambiguous_delivery:
        unresolved_attempt_count = _close_unfinished_attempts_as_ambiguous(
            session,
            attempts=unfinished_attempts,
            workspace_id=job.workspace_id,
            actor_type=actor_type,
            actor_id=actor_id,
            job_id=job.id,
            reason_code="FINAL_WORKER_INTERRUPTION",
        )
        outcome = CaseOutcome.AMBIGUOUS_DELIVERY
        error_code = CaseOutcome.AMBIGUOUS_DELIVERY.value
        error_detail = "target delivery remained ambiguous after worker interruption"

    current = CaseExecutionState(execution.processing_state)
    execution.processing_state = transition_case_execution(
        current,
        CaseExecutionState.TERMINAL,
        outcome=outcome,
    ).value
    execution.outcome = outcome.value
    execution.error_code = error_code
    execution.error_detail = error_detail
    if ambiguous_delivery:
        execution.delivery_status = DeliveryStatus.AMBIGUOUS.value
    execution.captured_at = datetime.now(UTC)
    append_audit(
        session,
        workspace_id=job.workspace_id,
        actor_type=actor_type,
        actor_id=actor_id,
        action="case_execution.runner_failed",
        entity_type="case_execution",
        entity_id=execution.id,
        after_state=execution.processing_state,
        details={
            "outcome": execution.outcome,
            "delivery_status": execution.delivery_status,
            "unresolved_attempt_count": unresolved_attempt_count,
        },
    )
    if run.state in {
        EvaluationRunState.QUEUED.value,
        EvaluationRunState.PREPARING.value,
    }:
        _advance_run_to_running(
            session,
            run=run,
            workspace_id=job.workspace_id,
            owner=actor_id,
            actor_type=(
                "WORKER" if actor_id.startswith("runner") else "SCHEDULER"
            ),
        )
    summary = _capture_summary(session, run.id)
    run.summary = {**dict(run.summary), "capture": summary}
    append_run_event(
        session,
        run=run,
        event_type="case.runner_failed",
        data={
            "case_execution_id": str(execution.id),
            "outcome": execution.outcome,
            "delivery_status": execution.delivery_status,
            "unresolved_attempt_count": unresolved_attempt_count,
            **summary,
        },
    )
    if run.state == EvaluationRunState.CANCEL_REQUESTED.value:
        _finish_cancelled_run(
            session, run=run, workspace_id=job.workspace_id, owner=actor_id
        )
    else:
        dispatch_checkers_if_capture_complete(
            session,
            run=run,
            workspace_id=job.workspace_id,
            actor_type=actor_type,
            actor_id=actor_id,
            capture_summary=summary,
        )


def _record_failure(*, job_id: uuid.UUID, owner: str, exc: Exception) -> None:
    error_code, error_detail = _safe_error(exc)
    with SessionLocal.begin() as session:
        job = mark_failed(
            session,
            job_id=job_id,
            owner=owner,
            error_code=error_code,
            error_detail=error_detail,
            retryable=not isinstance(exc, FrozenRunInputMismatch),
        )
        if job.state == JobState.DEAD.value:
            mark_dead_runner_resource(session, job, owner)


async def process_one_runner_job(
    *,
    owner: str,
    settings: Settings,
) -> bool:
    leased = await asyncio.to_thread(_lease, owner)
    if leased is None:
        return False
    job_id, payload = leased
    stop = asyncio.Event()
    heartbeat_task = asyncio.create_task(_heartbeat_loop(job_id, owner, stop))
    try:
        if payload.get("operation") == GUIDED_HTTP_RUN_OPERATION:
            await asyncio.to_thread(
                _persist_guided_run_launch,
                job_id=job_id,
                owner=owner,
                settings=settings,
            )
            return True
        bundle = await asyncio.to_thread(_load_bundle, job_id, settings)
        store = LocalArtifactStore(settings.artifact_root)
        if payload.get("operation") == "validate_target":
            outcome = await _invoke_with_lease_guard(
                bundle, settings, heartbeat_task
            )
            await asyncio.to_thread(
                _persist_dry_run,
                bundle=bundle,
                outcome=outcome,
                owner=owner,
                store=store,
            )
            return True

        request_artifact = await asyncio.to_thread(_store_request, bundle, store)
        prepared = await asyncio.to_thread(
            _prepare_formal,
            bundle=bundle,
            owner=owner,
            request_artifact=request_artifact,
            store=store,
        )
        if prepared is None:
            return True
        retry_count = 0
        while True:
            outcome = (
                _ambiguous_result(bundle)
                if prepared.ambiguous_without_retry
                else await _invoke_with_run_timeout(
                    bundle, settings, heartbeat_task
                )
            )
            if not _should_retry_target_call(
                bundle, outcome, retry_count=retry_count
            ):
                break
            await asyncio.to_thread(
                _persist_retryable_attempt,
                bundle=bundle,
                prepared=prepared,
                outcome=outcome,
                owner=owner,
                store=store,
            )
            retry_count += 1
            prepared = await asyncio.to_thread(
                _prepare_formal,
                bundle=bundle,
                owner=owner,
                request_artifact=request_artifact,
                store=store,
            )
            if prepared is None:
                return True
        await asyncio.to_thread(
            _persist_formal,
            bundle=bundle,
            prepared=prepared,
            outcome=outcome,
            owner=owner,
            store=store,
        )
        return True
    except JobLeaseLostError:
        return True
    except (CanonicalContractError, TraceValidationError) as exc:
        # These are persisted input/adapter contract failures, not arbitrary
        # exception text. They remain bounded by the normal lease retry policy.
        await asyncio.to_thread(_record_failure, job_id=job_id, owner=owner, exc=exc)
        return True
    except Exception as exc:
        await asyncio.to_thread(_record_failure, job_id=job_id, owner=owner, exc=exc)
        return True
    finally:
        stop.set()
        heartbeat_task.cancel()
        with suppress(asyncio.CancelledError, Exception):
            await heartbeat_task
