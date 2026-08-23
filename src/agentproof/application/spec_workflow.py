from __future__ import annotations

import hashlib
import copy
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from agentproof.api.schemas.specs import (
    CapabilityCreate,
    CapabilityUpdate,
    SpecVersionCreate,
)
from agentproof.application.artifacts import register_artifact
from agentproof.domain.checksums import canonical_sha256, spec_content_checksum
from agentproof.domain.enums import JobState, SpecVersionState
from agentproof.domain.state_machines import transition_spec_version
from agentproof.infrastructure.artifacts import LocalArtifactStore
from agentproof.infrastructure.audit import append_audit
from agentproof.infrastructure.db.models import (
    Artifact,
    Capability,
    Job,
    Project,
    RubricVersion,
    SpecVersion,
)
from agentproof.infrastructure.idempotency import (
    canonical_request_hash,
    find_stored_response,
    save_response,
)
from agentproof.security.identifiers import (
    OpaqueIdentifierError,
    validate_opaque_identifier,
)


class SpecWorkflowError(ValueError):
    pass


@dataclass(frozen=True)
class WriteResult:
    response: dict[str, Any]
    status_code: int
    replayed: bool


def _project_for_spec(session: Session, spec: SpecVersion) -> Project:
    project = session.get(Project, spec.project_id)
    if project is None:
        raise SpecWorkflowError("project not found")
    return project


def _spec_payload(spec: SpecVersion, capabilities: list[Capability]) -> dict[str, Any]:
    return {
        "id": str(spec.id),
        "project_id": str(spec.project_id),
        "version_no": spec.version_no,
        "status": spec.status,
        "structured_spec": spec.structured_spec,
        "input_metadata": spec.input_metadata,
        "checksum": spec.checksum,
        "raw_artifact_id": str(spec.raw_artifact_id) if spec.raw_artifact_id else None,
        "confirmed_by": spec.confirmed_by,
        "confirmed_at": spec.confirmed_at.isoformat() if spec.confirmed_at else None,
        "capabilities": [
            {
                "id": str(item.id),
                "stable_id": item.stable_id,
                "name": item.name,
                "description": item.description,
                "risk": item.risk,
                "priority": item.priority,
                "source_ref": item.source_ref,
            }
            for item in sorted(capabilities, key=lambda value: value.stable_id)
        ],
        "created_at": spec.created_at.isoformat(),
        "updated_at": spec.updated_at.isoformat(),
    }


def load_spec_payload(session: Session, spec_version_id: uuid.UUID) -> dict[str, Any]:
    spec = session.get(SpecVersion, spec_version_id)
    if spec is None:
        raise SpecWorkflowError("spec version not found")
    capabilities = list(
        session.scalars(
            select(Capability)
            .where(Capability.spec_version_id == spec.id)
            .order_by(Capability.stable_id)
        )
    )
    return _spec_payload(spec, capabilities)


def _current_spec_checksum(
    session: Session, spec: SpecVersion, capabilities: list[Capability] | None = None
) -> str:
    artifact = session.get(Artifact, spec.raw_artifact_id) if spec.raw_artifact_id else None
    rubric = session.scalar(
        select(RubricVersion)
        .where(RubricVersion.spec_version_id == spec.id)
        .order_by(RubricVersion.version_no.desc())
        .limit(1)
    )
    items = capabilities
    if items is None:
        items = list(
            session.scalars(
                select(Capability).where(Capability.spec_version_id == spec.id)
            )
        )
    return spec_content_checksum(
        spec.structured_spec,
        items,
        raw_artifact_sha256=artifact.sha256 if artifact else None,
        rubric_checksum=rubric.checksum if rubric else None,
        input_metadata=spec.input_metadata,
    )


def create_spec_version(
    session: Session,
    *,
    project_id: uuid.UUID,
    command: SpecVersionCreate,
    artifact_store: LocalArtifactStore,
    idempotency_key: str,
    actor_id: str,
    request_id: str | None,
) -> WriteResult:
    project = session.scalar(
        select(Project).where(Project.id == project_id).with_for_update()
    )
    if project is None:
        raise SpecWorkflowError("project not found")
    payload = command.model_dump(mode="json")
    request_hash = canonical_request_hash(payload)
    route_key = f"POST /v1/projects/{project_id}/spec-versions"
    stored = find_stored_response(
        session,
        workspace_id=project.workspace_id,
        route_key=route_key,
        idempotency_key=idempotency_key,
        request_hash=request_hash,
    )
    if stored is not None:
        return WriteResult(stored.body, stored.status_code, True)

    stored_file = artifact_store.put_text(kind="prd", text=command.content)
    artifact = register_artifact(
        session,
        workspace_id=project.workspace_id,
        stored=stored_file,
        artifact_store=artifact_store,
        actor_id=actor_id,
        request_id=request_id,
    )
    version_no = (
        session.scalar(
            select(func.coalesce(func.max(SpecVersion.version_no), 0)).where(
                SpecVersion.project_id == project.id
            )
        )
        or 0
    ) + 1
    structured_spec = {"source_name": command.source_name}
    input_metadata = command.input_metadata.model_dump(mode="json")
    checksum = spec_content_checksum(
        structured_spec,
        [],
        raw_artifact_sha256=artifact.sha256,
        input_metadata=input_metadata,
    )
    spec = SpecVersion(
        project_id=project.id,
        raw_artifact_id=artifact.id,
        version_no=version_no,
        status=SpecVersionState.DRAFT.value,
        structured_spec=structured_spec,
        input_metadata=input_metadata,
        checksum=checksum,
    )
    session.add(spec)
    session.flush()
    append_audit(
        session,
        workspace_id=project.workspace_id,
        actor_type="USER",
        actor_id=actor_id,
        action="spec_version.created",
        entity_type="spec_version",
        entity_id=spec.id,
        after_state=spec.status,
        request_id=request_id,
        details={
            "artifact_id": str(artifact.id),
            "artifact_sha256": artifact.sha256,
            "version_no": version_no,
            "input_metadata": input_metadata,
            "checksum": checksum,
        },
    )
    session.flush()
    response = _spec_payload(spec, [])
    save_response(
        session,
        workspace_id=project.workspace_id,
        route_key=route_key,
        idempotency_key=idempotency_key,
        request_hash=request_hash,
        status_code=201,
        body=response,
    )
    return WriteResult(response, 201, False)


def enqueue_normalization(
    session: Session,
    *,
    spec_version_id: uuid.UUID,
    idempotency_key: str,
    actor_id: str,
    request_id: str | None,
) -> WriteResult:
    spec = session.scalar(
        select(SpecVersion).where(SpecVersion.id == spec_version_id).with_for_update()
    )
    if spec is None:
        raise SpecWorkflowError("spec version not found")
    project = _project_for_spec(session, spec)
    payload: dict[str, Any] = {}
    request_hash = canonical_request_hash(payload)
    route_key = f"POST /v1/spec-versions/{spec.id}/normalize"
    stored = find_stored_response(
        session,
        workspace_id=project.workspace_id,
        route_key=route_key,
        idempotency_key=idempotency_key,
        request_hash=request_hash,
    )
    if stored is not None:
        return WriteResult(stored.body, stored.status_code, True)

    if spec.raw_artifact_id is None:
        raise SpecWorkflowError("spec version has no PRD artifact")
    if spec.status == SpecVersionState.NORMALIZATION_FAILED.value:
        previous = SpecVersionState(spec.status)
        spec.status = transition_spec_version(previous, SpecVersionState.DRAFT).value
        append_audit(
            session,
            workspace_id=project.workspace_id,
            actor_type="USER",
            actor_id=actor_id,
            action="spec_version.revision_requested",
            entity_type="spec_version",
            entity_id=spec.id,
            before_state=previous.value,
            after_state=spec.status,
            request_id=request_id,
        )
    if spec.status != SpecVersionState.DRAFT.value:
        raise SpecWorkflowError("only DRAFT or NORMALIZATION_FAILED specs can be normalized")

    previous = SpecVersionState(spec.status)
    spec.status = transition_spec_version(previous, SpecVersionState.NORMALIZING).value
    append_audit(
        session,
        workspace_id=project.workspace_id,
        actor_type="USER",
        actor_id=actor_id,
        action="spec_version.normalization_requested",
        entity_type="spec_version",
        entity_id=spec.id,
        before_state=previous.value,
        after_state=spec.status,
        request_id=request_id,
    )

    prior_count = session.scalar(
        select(func.count(Job.id)).where(
            Job.kind == "normalize_spec",
            Job.payload_json["spec_version_id"].astext == str(spec.id),
        )
    ) or 0
    stage_attempt = prior_count + 1
    stage_version = "normalize-spec-day2-v1"
    dedupe_key = hashlib.sha256(
        f"{spec.id}:normalize_spec:{stage_version}:{stage_attempt}".encode()
    ).hexdigest()
    job = Job(
        workspace_id=project.workspace_id,
        kind="normalize_spec",
        payload_json={
            "spec_version_id": str(spec.id),
            "stage_version": stage_version,
            "stage_attempt": stage_attempt,
        },
        state=JobState.READY.value,
        dedupe_key=dedupe_key,
        priority=20,
        max_attempts=2,
    )
    session.add(job)
    session.flush()
    append_audit(
        session,
        workspace_id=project.workspace_id,
        actor_type="SYSTEM",
        actor_id="spec-dispatcher",
        action="job.created",
        entity_type="job",
        entity_id=job.id,
        after_state=job.state,
        request_id=request_id,
        details={"kind": job.kind, "spec_version_id": str(spec.id)},
    )
    response = {
        "operation_id": str(job.id),
        "job_state": job.state,
        "resource_id": str(spec.id),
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
    return WriteResult(response, 202, False)


def confirm_spec_version(
    session: Session,
    *,
    spec_version_id: uuid.UUID,
    submitted_checksum: str,
    idempotency_key: str,
    actor_id: str,
    request_id: str | None,
) -> WriteResult:
    try:
        actor_id = validate_opaque_identifier(actor_id, label="actor ID")
    except OpaqueIdentifierError as exc:
        raise SpecWorkflowError(str(exc)) from exc

    spec = session.scalar(
        select(SpecVersion).where(SpecVersion.id == spec_version_id).with_for_update()
    )
    if spec is None:
        raise SpecWorkflowError("spec version not found")
    project = _project_for_spec(session, spec)
    payload = {"checksum": submitted_checksum}
    request_hash = canonical_request_hash(payload)
    route_key = f"POST /v1/spec-versions/{spec.id}/confirm"
    stored = find_stored_response(
        session,
        workspace_id=project.workspace_id,
        route_key=route_key,
        idempotency_key=idempotency_key,
        request_hash=request_hash,
    )
    if stored is not None:
        return WriteResult(stored.body, stored.status_code, True)
    if spec.status != SpecVersionState.REVIEW_REQUIRED.value:
        raise SpecWorkflowError("only REVIEW_REQUIRED specs can be confirmed")

    capabilities = list(
        session.scalars(
            select(Capability)
            .where(Capability.spec_version_id == spec.id)
            .with_for_update()
        )
    )
    if not capabilities:
        raise SpecWorkflowError("spec requires at least one capability")
    actual_checksum = _current_spec_checksum(session, spec, capabilities)
    if actual_checksum != spec.checksum:
        raise SpecWorkflowError("spec checksum drift detected; refresh before confirming")
    previous = SpecVersionState(spec.status)
    spec.status = transition_spec_version(
        previous,
        SpecVersionState.CONFIRMED,
        current_checksum=actual_checksum,
        submitted_checksum=submitted_checksum,
    ).value
    spec.confirmed_by = actor_id
    spec.confirmed_at = datetime.now(UTC)
    append_audit(
        session,
        workspace_id=project.workspace_id,
        actor_type="HUMAN",
        actor_id=actor_id,
        action="spec_version.confirmed",
        entity_type="spec_version",
        entity_id=spec.id,
        before_state=previous.value,
        after_state=spec.status,
        request_id=request_id,
        details={"checksum": actual_checksum},
    )
    session.flush()
    response = _spec_payload(spec, capabilities)
    save_response(
        session,
        workspace_id=project.workspace_id,
        route_key=route_key,
        idempotency_key=idempotency_key,
        request_hash=request_hash,
        status_code=200,
        body=response,
    )
    return WriteResult(response, 200, False)


def create_capability(
    session: Session,
    *,
    spec_version_id: uuid.UUID,
    command: CapabilityCreate,
    idempotency_key: str,
    actor_id: str,
    request_id: str | None,
) -> WriteResult:
    spec, project, request_hash, route_key, stored = _prepare_capability_write(
        session,
        spec_version_id=spec_version_id,
        route_suffix="capabilities",
        method="POST",
        payload=command.model_dump(mode="json"),
        idempotency_key=idempotency_key,
    )
    if stored is not None:
        return WriteResult(stored.body, stored.status_code, True)
    capability = Capability(spec_version_id=spec.id, **command.model_dump())
    session.add(capability)
    session.flush()
    _version_rubric_for_capability_change(
        session,
        spec=spec,
        project=project,
        capability=capability,
        change="create",
        actor_id=actor_id,
        request_id=request_id,
    )
    _finish_capability_edit(
        session, spec=spec, project=project, actor_id=actor_id, request_id=request_id,
        action="capability.created", capability=capability,
    )
    response = _spec_payload(spec, _capabilities(session, spec.id))
    save_response(
        session, workspace_id=project.workspace_id, route_key=route_key,
        idempotency_key=idempotency_key, request_hash=request_hash, status_code=201, body=response,
    )
    return WriteResult(response, 201, False)


def update_capability(
    session: Session,
    *,
    spec_version_id: uuid.UUID,
    capability_id: uuid.UUID,
    command: CapabilityUpdate,
    idempotency_key: str,
    actor_id: str,
    request_id: str | None,
) -> WriteResult:
    spec, project, request_hash, route_key, stored = _prepare_capability_write(
        session,
        spec_version_id=spec_version_id,
        route_suffix=f"capabilities/{capability_id}",
        method="PATCH",
        payload=command.model_dump(mode="json", exclude_unset=True),
        idempotency_key=idempotency_key,
    )
    if stored is not None:
        return WriteResult(stored.body, stored.status_code, True)
    capability = session.scalar(
        select(Capability)
        .where(Capability.id == capability_id, Capability.spec_version_id == spec.id)
        .with_for_update()
    )
    if capability is None:
        raise SpecWorkflowError("capability not found")
    for field, value in command.model_dump(exclude_unset=True).items():
        setattr(capability, field, value)
    session.flush()
    _version_rubric_for_capability_change(
        session,
        spec=spec,
        project=project,
        capability=capability,
        change="update",
        actor_id=actor_id,
        request_id=request_id,
    )
    _finish_capability_edit(
        session, spec=spec, project=project, actor_id=actor_id, request_id=request_id,
        action="capability.updated", capability=capability,
    )
    response = _spec_payload(spec, _capabilities(session, spec.id))
    save_response(
        session, workspace_id=project.workspace_id, route_key=route_key,
        idempotency_key=idempotency_key, request_hash=request_hash, status_code=200, body=response,
    )
    return WriteResult(response, 200, False)


def delete_capability(
    session: Session,
    *,
    spec_version_id: uuid.UUID,
    capability_id: uuid.UUID,
    idempotency_key: str,
    actor_id: str,
    request_id: str | None,
) -> WriteResult:
    spec, project, request_hash, route_key, stored = _prepare_capability_write(
        session,
        spec_version_id=spec_version_id,
        route_suffix=f"capabilities/{capability_id}",
        method="DELETE",
        payload={},
        idempotency_key=idempotency_key,
    )
    if stored is not None:
        return WriteResult(stored.body, stored.status_code, True)
    capability = session.scalar(
        select(Capability)
        .where(Capability.id == capability_id, Capability.spec_version_id == spec.id)
        .with_for_update()
    )
    if capability is None:
        raise SpecWorkflowError("capability not found")
    stable_id = capability.stable_id
    _version_rubric_for_capability_change(
        session,
        spec=spec,
        project=project,
        capability=capability,
        change="delete",
        actor_id=actor_id,
        request_id=request_id,
    )
    session.delete(capability)
    session.flush()
    previous = SpecVersionState(spec.status)
    spec.status = transition_spec_version(previous, SpecVersionState.REVIEW_REQUIRED).value
    spec.checksum = _current_spec_checksum(session, spec, _capabilities(session, spec.id))
    append_audit(
        session,
        workspace_id=project.workspace_id,
        actor_type="USER",
        actor_id=actor_id,
        action="capability.deleted",
        entity_type="capability",
        entity_id=capability_id,
        request_id=request_id,
        details={"stable_id": stable_id, "spec_checksum": spec.checksum},
    )
    session.flush()
    response = {"id": str(capability_id), "deleted": True, "spec_checksum": spec.checksum}
    save_response(
        session, workspace_id=project.workspace_id, route_key=route_key,
        idempotency_key=idempotency_key, request_hash=request_hash, status_code=200, body=response,
    )
    return WriteResult(response, 200, False)


def _prepare_capability_write(
    session: Session,
    *,
    spec_version_id: uuid.UUID,
    route_suffix: str,
    method: str,
    payload: dict[str, Any],
    idempotency_key: str,
) -> tuple[SpecVersion, Project, str, str, Any]:
    spec = session.scalar(
        select(SpecVersion).where(SpecVersion.id == spec_version_id).with_for_update()
    )
    if spec is None:
        raise SpecWorkflowError("spec version not found")
    project = _project_for_spec(session, spec)
    request_hash = canonical_request_hash(payload)
    route_key = f"{method} /v1/spec-versions/{spec.id}/{route_suffix}"
    stored = find_stored_response(
        session, workspace_id=project.workspace_id, route_key=route_key,
        idempotency_key=idempotency_key, request_hash=request_hash,
    )
    if stored is None and spec.status != SpecVersionState.REVIEW_REQUIRED.value:
        raise SpecWorkflowError("capabilities are editable only while spec review is required")
    return spec, project, request_hash, route_key, stored


def _capabilities(session: Session, spec_id: uuid.UUID) -> list[Capability]:
    return list(
        session.scalars(
            select(Capability)
            .where(Capability.spec_version_id == spec_id)
            .order_by(Capability.stable_id)
        )
    )


def _finish_capability_edit(
    session: Session,
    *,
    spec: SpecVersion,
    project: Project,
    actor_id: str,
    request_id: str | None,
    action: str,
    capability: Capability,
) -> None:
    previous = SpecVersionState(spec.status)
    spec.status = transition_spec_version(previous, SpecVersionState.REVIEW_REQUIRED).value
    spec.checksum = _current_spec_checksum(session, spec, _capabilities(session, spec.id))
    append_audit(
        session,
        workspace_id=project.workspace_id,
        actor_type="USER",
        actor_id=actor_id,
        action=action,
        entity_type="capability",
        entity_id=capability.id,
        before_state=previous.value,
        after_state=spec.status,
        request_id=request_id,
        details={"stable_id": capability.stable_id, "spec_checksum": spec.checksum},
    )
    session.flush()


def _version_rubric_for_capability_change(
    session: Session,
    *,
    spec: SpecVersion,
    project: Project,
    capability: Capability,
    change: str,
    actor_id: str,
    request_id: str | None,
) -> RubricVersion:
    """Create a new RubricVersion instead of mutating normalized rubric data."""

    current = session.scalar(
        select(RubricVersion)
        .where(RubricVersion.spec_version_id == spec.id)
        .order_by(RubricVersion.version_no.desc())
        .limit(1)
    )
    if current is None:
        config: dict[str, Any] = {
            "schema_version": "agentproof.rubric.v1",
            "criteria": [],
        }
        version_no = 1
    else:
        config = copy.deepcopy(current.config)
        version_no = current.version_no + 1
    criteria = [item for item in config.get("criteria", []) if isinstance(item, dict)]
    matching = [item for item in criteria if capability.stable_id in item.get("capability_ids", [])]
    if change == "delete":
        revised: list[dict[str, Any]] = []
        for item in criteria:
            item = copy.deepcopy(item)
            refs = [ref for ref in item.get("capability_ids", []) if ref != capability.stable_id]
            if refs:
                item["capability_ids"] = refs
                revised.append(item)
        criteria = revised
    elif matching:
        for item in matching:
            item["name"] = capability.name
            item["severity"] = capability.priority
    else:
        slug = "".join(
            character.lower() if character.isalnum() else "_"
            for character in capability.stable_id
        ).strip("_")[:48]
        hard_rule = capability.priority == "CRITICAL"
        criteria.append(
            {
                "criterion_id": f"{slug}_{'hard' if hard_rule else 'quality'}",
                "capability_ids": [capability.stable_id],
                "name": capability.name,
                "description": "由人工新增能力派生，需在生成用例后复核检查条件。",
                "kind": "hard_rule" if hard_rule else "semantic",
                "severity": capability.priority,
                "threshold": 4 if hard_rule else 3,
                "levels": (
                    []
                    if hard_rule
                    else [
                        {"score": score, "definition": label}
                        for score, label in enumerate(
                            ["未满足", "少量满足", "部分满足", "基本满足", "完全满足"]
                        )
                    ]
                ),
                "deterministic_condition": (
                    {
                        "checker_type": "required_facts",
                        "rule": "必须由内置声明式检查器返回 PASS。",
                    }
                    if hard_rule
                    else None
                ),
            }
        )
    from agentproof.domain.rubric_config import build_rubric_config

    # Rebuild dimensions whenever criteria change; never mutate the prior version.
    config = build_rubric_config(criteria)
    version = RubricVersion(
        spec_version_id=spec.id,
        version_no=version_no,
        config=config,
        checksum=canonical_sha256(config),
    )
    session.add(version)
    session.flush()
    append_audit(
        session,
        workspace_id=project.workspace_id,
        actor_type="USER",
        actor_id=actor_id,
        action="rubric_version.created",
        entity_type="rubric_version",
        entity_id=version.id,
        request_id=request_id,
        details={
            "version_no": version.version_no,
            "capability_stable_id": capability.stable_id,
            "change": change,
            "checksum": version.checksum,
        },
    )
    return version
