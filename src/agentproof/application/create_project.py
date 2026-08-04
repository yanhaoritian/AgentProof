from dataclasses import dataclass

from sqlalchemy.orm import Session

from agentproof.api.schemas.projects import ProjectCreate
from agentproof.application.workspaces import ensure_default_workspace
from agentproof.infrastructure.audit import append_audit
from agentproof.infrastructure.db.models import Project
from agentproof.infrastructure.idempotency import (
    StoredResponse,
    canonical_request_hash,
    find_stored_response,
    save_response,
)


DEFAULT_GATE_POLICY = {
    "critical_case_pass_rate": 1.0,
    "overall_pass_rate": 0.9,
    "max_critical_regressions": 0,
    "max_infra_error_rate": 0.02,
}


@dataclass(frozen=True)
class CreateProjectResult:
    response: dict[str, object]
    replayed: bool


def create_project(
    session: Session,
    *,
    command: ProjectCreate,
    idempotency_key: str,
    actor_id: str,
    request_id: str | None,
) -> CreateProjectResult:
    workspace = ensure_default_workspace(session)
    payload = command.model_dump(mode="json")
    request_hash = canonical_request_hash(payload)
    stored = find_stored_response(
        session,
        workspace_id=workspace.id,
        route_key="POST /v1/projects",
        idempotency_key=idempotency_key,
        request_hash=request_hash,
    )
    if stored is not None:
        return CreateProjectResult(response=stored.body, replayed=True)

    project = Project(
        workspace_id=workspace.id,
        name=command.name,
        description=command.description,
        application_purpose=command.application_purpose,
        target_users=command.target_users,
        core_tasks=command.core_tasks,
        default_gate_policy=DEFAULT_GATE_POLICY,
    )
    session.add(project)
    session.flush()

    append_audit(
        session,
        workspace_id=workspace.id,
        actor_type="USER",
        actor_id=actor_id,
        action="project.created",
        entity_type="project",
        entity_id=project.id,
        request_id=request_id,
        details={"name": project.name},
    )
    session.flush()

    response = {
        "id": str(project.id),
        "workspace_id": str(project.workspace_id),
        "name": project.name,
        "description": project.description,
        "application_purpose": project.application_purpose,
        "target_users": project.target_users,
        "core_tasks": project.core_tasks,
        "default_gate_policy": project.default_gate_policy,
        "created_at": project.created_at.isoformat(),
        "updated_at": project.updated_at.isoformat(),
    }
    save_response(
        session,
        workspace_id=workspace.id,
        route_key="POST /v1/projects",
        idempotency_key=idempotency_key,
        request_hash=request_hash,
        status_code=201,
        body=response,
    )
    return CreateProjectResult(response=response, replayed=False)

