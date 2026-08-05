import uuid

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from agentproof.infrastructure.db.models import Workspace


DEFAULT_WORKSPACE_ID = uuid.UUID("00000000-0000-0000-0000-000000000001")
DEFAULT_WORKSPACE_NAME = "AgentProof Local Workspace"
_DEFAULT_WORKSPACE_LOCK_ID = 0x41504757534B5030  # "APGWSKP0"


def ensure_default_workspace(session: Session) -> Workspace:
    workspace = session.get(Workspace, DEFAULT_WORKSPACE_ID)
    if workspace is not None:
        return workspace

    # The first two API writes may arrive concurrently before this fixed P0
    # workspace exists. Serialize that one-time absent-row creation; otherwise
    # one request would surface a uniqueness error instead of an idempotent replay.
    if session.get_bind().dialect.name == "postgresql":
        session.execute(select(func.pg_advisory_xact_lock(_DEFAULT_WORKSPACE_LOCK_ID)))
    workspace = session.get(Workspace, DEFAULT_WORKSPACE_ID)
    if workspace is None:
        workspace = Workspace(id=DEFAULT_WORKSPACE_ID, name=DEFAULT_WORKSPACE_NAME)
        session.add(workspace)
        session.flush()
    return workspace
