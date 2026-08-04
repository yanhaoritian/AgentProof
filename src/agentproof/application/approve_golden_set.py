from __future__ import annotations

import uuid
from datetime import UTC, datetime

from sqlalchemy import select
from sqlalchemy.orm import Session

from agentproof.domain.enums import GoldenSetState
from agentproof.domain.state_machines import transition_golden_set
from agentproof.infrastructure.audit import append_audit
from agentproof.infrastructure.db.models import GoldenSetVersion, Project, TestCase


class GoldenSetApprovalError(ValueError):
    pass


def approve_golden_set(
    session: Session,
    *,
    golden_set_version_id: uuid.UUID,
    submitted_checksum: str,
    actor_id: str,
    request_id: str | None = None,
) -> GoldenSetVersion:
    golden = session.scalar(
        select(GoldenSetVersion)
        .where(GoldenSetVersion.id == golden_set_version_id)
        .with_for_update()
    )
    if golden is None:
        raise GoldenSetApprovalError("golden set version not found")
    if golden.state != GoldenSetState.REVIEW_REQUIRED.value:
        raise GoldenSetApprovalError("only REVIEW_REQUIRED Golden Sets can be approved")

    cases = list(
        session.scalars(
            select(TestCase).where(TestCase.golden_set_version_id == golden.id)
        )
    )
    if not cases:
        raise GoldenSetApprovalError("empty Golden Set cannot be approved")
    if any(case.review_status != "REVIEWED" for case in cases):
        raise GoldenSetApprovalError("every case must be reviewed before approval")
    if any(not case.requirement_ids for case in cases):
        raise GoldenSetApprovalError("every case must map to at least one capability")
    if any(case.severity == "CRITICAL" and not case.checker_plan for case in cases):
        raise GoldenSetApprovalError("Critical cases require deterministic checker plans")

    project = session.get(Project, golden.project_id)
    previous = GoldenSetState(golden.state)
    golden.state = transition_golden_set(
        previous,
        GoldenSetState.APPROVED,
        current_checksum=golden.checksum,
        submitted_checksum=submitted_checksum,
    ).value
    golden.approved_by = actor_id
    golden.approved_at = datetime.now(UTC)
    append_audit(
        session,
        workspace_id=project.workspace_id,
        actor_type="HUMAN",
        actor_id=actor_id,
        action="golden_set.approved",
        entity_type="golden_set_version",
        entity_id=golden.id,
        before_state=previous.value,
        after_state=golden.state,
        request_id=request_id,
        details={"checksum": golden.checksum, "reviewed_case_count": len(cases)},
    )
    session.flush()
    return golden

