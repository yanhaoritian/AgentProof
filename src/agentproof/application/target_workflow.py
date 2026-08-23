from __future__ import annotations

import hashlib
import json
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from hmac import compare_digest
from typing import Any, Mapping

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from agentproof.api.schemas.targets import (
    DryRunRequest,
    GenericHTTPTargetConfig,
    JSONLReplayTargetConfig,
    TargetCreate,
    TargetVersionCreate,
)
from agentproof.application.artifacts import register_artifact
from agentproof.application.guided_http_run import (
    GUIDED_HTTP_RUN_INTENT_KEY,
    GuidedHttpRunIntent,
    validate_guided_http_run_intent,
    validating_guided_http_run_receipt,
)
from agentproof.domain.checksums import canonical_sha256
from agentproof.domain.enums import JobState, TargetVersionState
from agentproof.domain.state_machines import transition_target_version
from agentproof.infrastructure.artifacts import LocalArtifactStore
from agentproof.infrastructure.audit import append_audit
from agentproof.infrastructure.db.models import (
    GoldenSetVersion,
    Job,
    Project,
    Target,
    TargetVersion,
    TestCase,
)
from agentproof.infrastructure.idempotency import (
    canonical_request_hash,
    find_stored_response,
    save_response,
)
from agentproof.services.traces import (
    TraceValidationError,
    redact_sensitive_data,
    redact_text,
    validate_and_normalize_trace_event,
)


TARGET_VALIDATION_STAGE_VERSION = "target-dry-run-day3-v1"


class TargetWorkflowError(ValueError):
    """A Target command conflicts with the versioned workflow contract."""


@dataclass(frozen=True)
class TargetWriteResult:
    response: dict[str, Any]
    status_code: int
    replayed: bool


def _sanitize_jsonl_for_storage(content: str) -> tuple[bytes, bool]:
    """Redact every line before it can enter the Artifact Store.

    Invalid JSON is deliberately retained (in redacted form) so Dry Run can
    report its original line number and parsing failure without ever storing
    the untrusted plaintext verbatim.
    """

    sanitized: list[str] = []
    changed = False
    for line_no, raw_line in enumerate(content.splitlines(keepends=True), start=1):
        body = raw_line.rstrip("\r\n")
        ending = raw_line[len(body) :]
        try:
            decoded = json.loads(body)
        except (json.JSONDecodeError, TypeError, ValueError):
            safe_body = redact_text(body)
            changed = changed or safe_body != body
        else:
            normalized_event: object = decoded
            if isinstance(decoded, dict):
                try:
                    normalized_event = validate_and_normalize_trace_event(
                        decoded, line=line_no
                    ).model_dump(mode="json")
                except TraceValidationError:
                    # Persist a safely redacted invalid line so the asynchronous
                    # validator can return the precise line/field contract error.
                    normalized_event = decoded
            safe_value, line_changed = redact_sensitive_data(normalized_event)
            safe_body = json.dumps(
                safe_value,
                ensure_ascii=False,
                sort_keys=True,
                separators=(",", ":"),
            )
            changed = changed or line_changed or safe_body != body
        sanitized.append(safe_body + ending)
    if content and not content.endswith(("\n", "\r")) and not sanitized:
        safe_content = redact_text(content)
        return safe_content.encode("utf-8"), safe_content != content
    return "".join(sanitized).encode("utf-8"), changed


def _target_payload(target: Target) -> dict[str, Any]:
    return {
        "id": str(target.id),
        "project_id": str(target.project_id),
        "name": target.name,
        "adapter_type": target.adapter_type,
        "created_at": target.created_at.isoformat(),
        "updated_at": target.updated_at.isoformat(),
    }


def _version_payload(version: TargetVersion) -> dict[str, Any]:
    return {
        "id": str(version.id),
        "target_id": str(version.target_id),
        "version_no": version.version_no,
        "name": version.name,
        "state": version.state,
        "config": dict(version.config),
        "build_sha": version.build_sha,
        "secret_configured": version.secret_ref is not None,
        "endpoint_fingerprint": version.endpoint_fingerprint,
        "last_validation": dict(version.last_validation),
        "validated_at": version.validated_at.isoformat() if version.validated_at else None,
        "created_at": version.created_at.isoformat(),
        "updated_at": version.updated_at.isoformat(),
    }


def create_target(
    session: Session,
    *,
    project_id: uuid.UUID,
    command: TargetCreate,
    idempotency_key: str,
    actor_id: str,
    request_id: str | None,
) -> TargetWriteResult:
    project = session.scalar(
        select(Project).where(Project.id == project_id).with_for_update()
    )
    if project is None:
        raise TargetWorkflowError("project not found")
    payload = command.model_dump(mode="json")
    request_hash = canonical_request_hash(payload)
    route_key = f"POST /v1/projects/{project_id}/targets"
    stored = find_stored_response(
        session,
        workspace_id=project.workspace_id,
        route_key=route_key,
        idempotency_key=idempotency_key,
        request_hash=request_hash,
    )
    if stored is not None:
        return TargetWriteResult(stored.body, stored.status_code, True)
    duplicate = session.scalar(
        select(Target.id).where(
            Target.project_id == project.id,
            Target.name == command.name,
        )
    )
    if duplicate is not None:
        raise TargetWorkflowError("target name already exists in project")

    target = Target(
        project_id=project.id,
        name=command.name,
        adapter_type=command.adapter_type,
    )
    session.add(target)
    session.flush()
    append_audit(
        session,
        workspace_id=project.workspace_id,
        actor_type="USER",
        actor_id=actor_id,
        action="target.created",
        entity_type="target",
        entity_id=target.id,
        request_id=request_id,
        details={"adapter_type": target.adapter_type},
    )
    response = _target_payload(target)
    save_response(
        session,
        workspace_id=project.workspace_id,
        route_key=route_key,
        idempotency_key=idempotency_key,
        request_hash=request_hash,
        status_code=201,
        body=response,
    )
    return TargetWriteResult(response, 201, False)


def create_target_version(
    session: Session,
    *,
    target_id: uuid.UUID,
    command: TargetVersionCreate,
    artifact_store: LocalArtifactStore,
    validated_http: Mapping[str, Any] | None,
    idempotency_key: str,
    actor_id: str,
    request_id: str | None,
) -> TargetWriteResult:
    target = session.scalar(
        select(Target).where(Target.id == target_id).with_for_update()
    )
    if target is None:
        raise TargetWorkflowError("target not found")
    project = session.get(Project, target.project_id)
    if project is None:
        raise TargetWorkflowError("target project not found")

    request_payload = command.model_dump(mode="json")
    request_hash = canonical_request_hash(request_payload)
    route_key = f"POST /v1/targets/{target.id}/versions"
    stored = find_stored_response(
        session,
        workspace_id=project.workspace_id,
        route_key=route_key,
        idempotency_key=idempotency_key,
        request_hash=request_hash,
    )
    if stored is not None:
        return TargetWriteResult(stored.body, stored.status_code, True)
    if command.config.adapter_type != target.adapter_type:
        raise TargetWorkflowError("version config adapter_type does not match target")

    config = command.config.model_dump(mode="json")
    if isinstance(command.config, GenericHTTPTargetConfig):
        if validated_http is None:
            raise TargetWorkflowError("HTTP target URL must pass SSRF validation before save")
        config["url"] = str(validated_http["normalized_url"])
        config["validated_host"] = str(validated_http["host"])
        config["validated_port"] = int(validated_http["port"])
        config["resolved_addresses_at_save"] = list(validated_http["resolved_addresses"])
    elif isinstance(command.config, JSONLReplayTargetConfig):
        content = command.config.jsonl_content.encode("utf-8")
        actual_sha256 = hashlib.sha256(content).hexdigest()
        if not compare_digest(actual_sha256, command.config.expected_sha256):
            raise TargetWorkflowError("JSONL checksum does not match supplied content")
        safe_content, redaction_applied = _sanitize_jsonl_for_storage(
            command.config.jsonl_content
        )
        stored_artifact = artifact_store.put_bytes(
            kind="trace_jsonl",
            content=safe_content,
            mime_type="application/x-ndjson; charset=utf-8",
        )
        artifact = register_artifact(
            session,
            workspace_id=project.workspace_id,
            stored=stored_artifact,
            artifact_store=artifact_store,
            actor_id=actor_id,
            request_id=request_id,
        )
        config = {
            "adapter_type": "JSONL_REPLAY",
            "artifact_id": str(artifact.id),
            "artifact_sha256": artifact.sha256,
            "source_sha256": actual_sha256,
            "redaction_applied": redaction_applied,
            "data_classification": command.config.data_classification,
        }

    config.update(
        {
            "description": command.description,
            "model_name": command.model_name,
            "prompt_version": command.prompt_version,
            "data_version": command.data_version,
            "release_notes": command.release_notes,
        }
    )
    version_no = int(
        session.scalar(
            select(func.coalesce(func.max(TargetVersion.version_no), 0)).where(
                TargetVersion.target_id == target.id
            )
        )
        or 0
    ) + 1
    fingerprint = canonical_sha256(
        {
            "schema_version": "agentproof.target-version.v1",
            "target_id": str(target.id),
            "version_no": version_no,
            "adapter_type": target.adapter_type,
            "name": command.name,
            "build_sha": command.build_sha,
            "config": config,
        }
    )
    version = TargetVersion(
        target_id=target.id,
        version_no=version_no,
        name=command.name,
        state=TargetVersionState.DRAFT.value,
        config=config,
        build_sha=command.build_sha,
        secret_ref=command.secret_ref,
        endpoint_fingerprint=fingerprint,
        last_validation={},
    )
    session.add(version)
    session.flush()
    append_audit(
        session,
        workspace_id=project.workspace_id,
        actor_type="USER",
        actor_id=actor_id,
        action="target_version.created",
        entity_type="target_version",
        entity_id=version.id,
        after_state=version.state,
        request_id=request_id,
        details={
            "adapter_type": target.adapter_type,
            "version_no": version_no,
            "endpoint_fingerprint": fingerprint,
            "secret_configured": command.secret_ref is not None,
        },
    )
    response = _version_payload(version)
    save_response(
        session,
        workspace_id=project.workspace_id,
        route_key=route_key,
        idempotency_key=idempotency_key,
        request_hash=request_hash,
        status_code=201,
        body=response,
    )
    return TargetWriteResult(response, 201, False)


def enqueue_target_validation(
    session: Session,
    *,
    target_version_id: uuid.UUID,
    command: DryRunRequest,
    idempotency_key: str,
    actor_id: str,
    request_id: str | None,
    guided_run_intent: GuidedHttpRunIntent | None = None,
) -> TargetWriteResult:
    version = session.scalar(
        select(TargetVersion)
        .where(TargetVersion.id == target_version_id)
        .with_for_update()
    )
    if version is None:
        raise TargetWorkflowError("target version not found")
    target = session.get(Target, version.target_id)
    project = session.get(Project, target.project_id) if target else None
    if target is None or project is None:
        raise TargetWorkflowError("target dependencies are missing")

    request_payload = command.model_dump(mode="json")
    if guided_run_intent is not None:
        request_payload[GUIDED_HTTP_RUN_INTENT_KEY] = (
            guided_run_intent.model_dump(mode="json")
        )
    request_hash = canonical_request_hash(request_payload)
    route_key = f"POST /v1/target-versions/{version.id}/validate"
    stored = find_stored_response(
        session,
        workspace_id=project.workspace_id,
        route_key=route_key,
        idempotency_key=idempotency_key,
        request_hash=request_hash,
    )
    if stored is not None:
        return TargetWriteResult(stored.body, stored.status_code, True)
    if version.state == TargetVersionState.READY.value:
        raise TargetWorkflowError("READY TargetVersion is immutable and already validated")
    if version.state == TargetVersionState.VALIDATING.value:
        raise TargetWorkflowError("target validation is already in progress")

    if guided_run_intent is not None:
        validate_guided_http_run_intent(
            session,
            intent=guided_run_intent,
            target_version=version,
            allowed_target_states=frozenset(
                {
                    TargetVersionState.DRAFT.value,
                    TargetVersionState.VALIDATION_FAILED.value,
                }
            ),
        )

    test_case = session.get(TestCase, command.test_case_id)
    golden = (
        session.get(GoldenSetVersion, test_case.golden_set_version_id)
        if test_case is not None
        else None
    )
    if golden is None or golden.project_id != project.id:
        raise TargetWorkflowError("Dry Run case does not belong to target project")
    if (
        guided_run_intent is not None
        and golden.id != guided_run_intent.golden_set_version_id
    ):
        raise TargetWorkflowError(
            "guided HTTP Dry Run case does not belong to the frozen Golden Set"
        )
    if (
        guided_run_intent is not None
        and test_case.id not in guided_run_intent.selected_case_ids
    ):
        raise TargetWorkflowError(
            "guided HTTP Dry Run case is not in the frozen evaluation scope"
        )

    if version.state == TargetVersionState.VALIDATION_FAILED.value:
        failed = TargetVersionState(version.state)
        version.state = transition_target_version(
            failed, TargetVersionState.DRAFT
        ).value
        append_audit(
            session,
            workspace_id=project.workspace_id,
            actor_type="USER",
            actor_id=actor_id,
            action="target_version.validation_retried",
            entity_type="target_version",
            entity_id=version.id,
            before_state=failed.value,
            after_state=version.state,
            request_id=request_id,
        )
    if version.state != TargetVersionState.DRAFT.value:
        raise TargetWorkflowError("only DRAFT TargetVersions can start Dry Run")

    previous = TargetVersionState(version.state)
    version.state = transition_target_version(
        previous, TargetVersionState.VALIDATING
    ).value
    validation_no = int(version.last_validation.get("validation_no", 0)) + 1
    version.last_validation = {
        "schema_version": "agentproof.target-validation.v1",
        "validation_no": validation_no,
        "status": "RUNNING",
        "test_case_id": str(test_case.id),
    }
    if guided_run_intent is not None:
        version.last_validation["guided_run"] = (
            validating_guided_http_run_receipt(
                guided_run_intent
            ).model_dump(mode="json")
        )
    dedupe_key = hashlib.sha256(
        (
            f"{version.id}:{test_case.id}:execute_case:dry_run:"
            f"{TARGET_VALIDATION_STAGE_VERSION}:{validation_no}"
        ).encode("utf-8")
    ).hexdigest()
    job_payload: dict[str, Any] = {
        "operation": "validate_target",
        "target_version_id": str(version.id),
        "test_case_id": str(test_case.id),
        "stage_version": TARGET_VALIDATION_STAGE_VERSION,
        "validation_no": validation_no,
    }
    if guided_run_intent is not None:
        job_payload[GUIDED_HTTP_RUN_INTENT_KEY] = (
            guided_run_intent.model_dump(mode="json")
        )
    job = Job(
        workspace_id=project.workspace_id,
        run_id=None,
        kind="execute_case",
        payload_json=job_payload,
        state=JobState.READY.value,
        dedupe_key=dedupe_key,
        priority=50,
        attempt_count=0,
        max_attempts=2,
    )
    session.add(job)
    session.flush()
    append_audit(
        session,
        workspace_id=project.workspace_id,
        actor_type="USER",
        actor_id=actor_id,
        action="target_version.validation_started",
        entity_type="target_version",
        entity_id=version.id,
        before_state=previous.value,
        after_state=version.state,
        request_id=request_id,
        details={
            "job_id": str(job.id),
            "test_case_id": str(test_case.id),
            **(
                {"guided_run_operation_id": str(guided_run_intent.operation_id)}
                if guided_run_intent is not None
                else {}
            ),
        },
    )
    append_audit(
        session,
        workspace_id=project.workspace_id,
        actor_type="SYSTEM",
        actor_id="target-validator",
        action="job.created",
        entity_type="job",
        entity_id=job.id,
        after_state=job.state,
        request_id=request_id,
        details={"kind": job.kind, "operation": "validate_target"},
    )
    response = {
        "operation_id": str(job.id),
        "resource_id": str(version.id),
        "job_state": job.state,
    }
    save_response(
        session,
        workspace_id=project.workspace_id,
        route_key=route_key,
        idempotency_key=idempotency_key,
        request_hash=request_hash,
        status_code=202,
        body=response,
    )
    return TargetWriteResult(response, 202, False)


def load_target_version(session: Session, target_version_id: uuid.UUID) -> dict[str, Any]:
    version = session.get(TargetVersion, target_version_id)
    if version is None:
        raise TargetWorkflowError("target version not found")
    return _version_payload(version)


def load_target_capabilities(
    session: Session, target_version_id: uuid.UUID
) -> dict[str, Any]:
    version = session.get(TargetVersion, target_version_id)
    target = session.get(Target, version.target_id) if version else None
    if version is None or target is None:
        raise TargetWorkflowError("target version not found")
    defaults = {
        "DEMO": ["final_text", "citations", "tool_calls", "retrieval", "trace", "usage"],
        "JSONL_REPLAY": ["trace", "offline_replay"],
        "GENERIC_HTTP": ["final_text"],
    }
    validation = dict(version.last_validation)
    return {
        "target_version_id": str(version.id),
        "adapter_type": target.adapter_type,
        "state": version.state,
        "capabilities": list(validation.get("capabilities", defaults[target.adapter_type])),
        "missing_evidence": list(validation.get("missing_evidence", [])),
        "evidence_level": validation.get("evidence_level"),
        "last_validation": validation,
    }


def finish_target_validation(
    session: Session,
    *,
    target_version_id: uuid.UUID,
    worker_id: str,
    succeeded: bool,
    validation: Mapping[str, Any],
) -> TargetVersion:
    version = session.scalar(
        select(TargetVersion)
        .where(TargetVersion.id == target_version_id)
        .with_for_update()
    )
    if version is None or version.state != TargetVersionState.VALIDATING.value:
        raise TargetWorkflowError("target version is not awaiting validation")
    target = session.get(Target, version.target_id)
    project = session.get(Project, target.project_id) if target else None
    if project is None:
        raise TargetWorkflowError("target project is missing")
    previous = TargetVersionState(version.state)
    target_state = (
        TargetVersionState.READY
        if succeeded
        else TargetVersionState.VALIDATION_FAILED
    )
    version.state = transition_target_version(previous, target_state).value
    safe_validation = dict(validation)
    safe_validation.setdefault("schema_version", "agentproof.target-validation.v1")
    safe_validation["status"] = "SUCCEEDED" if succeeded else "FAILED"
    version.last_validation = safe_validation
    version.validated_at = datetime.now(UTC)
    guided_receipt = safe_validation.get("guided_run")
    guided_details = (
        {
            "guided_run_operation_id": guided_receipt.get("operation_id"),
            "guided_run_status": guided_receipt.get("status"),
            "guided_run_error_code": guided_receipt.get("error_code"),
        }
        if isinstance(guided_receipt, dict)
        else {}
    )
    append_audit(
        session,
        workspace_id=project.workspace_id,
        actor_type="WORKER",
        actor_id=worker_id,
        action=(
            "target_version.validation_succeeded"
            if succeeded
            else "target_version.validation_failed"
        ),
        entity_type="target_version",
        entity_id=version.id,
        before_state=previous.value,
        after_state=version.state,
        details={
            "evidence_level": safe_validation.get("evidence_level"),
            "missing_evidence": safe_validation.get("missing_evidence", []),
            **guided_details,
        },
    )
    session.flush()
    return version
