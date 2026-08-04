import uuid

from sqlalchemy.orm import Session

from agentproof.infrastructure.db.models import Workspace


DEFAULT_WORKSPACE_ID = uuid.UUID("00000000-0000-0000-0000-000000000001")
DEFAULT_WORKSPACE_NAME = "AgentProof Local Workspace"


def ensure_default_workspace(session: Session) -> Workspace:
    workspace = session.get(Workspace, DEFAULT_WORKSPACE_ID)
    if workspace is None:
        workspace = Workspace(id=DEFAULT_WORKSPACE_ID, name=DEFAULT_WORKSPACE_NAME)
        session.add(workspace)
        session.flush()
    return workspace

