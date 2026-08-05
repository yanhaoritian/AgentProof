from __future__ import annotations

import uuid
from datetime import UTC, datetime

from sqlalchemy import select
from sqlalchemy.orm import Session

from agentproof.domain.checksums import golden_set_checksum
from agentproof.domain.enums import GoldenSetState
from agentproof.domain.state_machines import transition_golden_set
from agentproof.infrastructure.audit import append_audit
from agentproof.infrastructure.db.models import (
    Capability,
    GoldenSetVersion,
    Project,
    RubricVersion,
    SpecVersion,
    TestCase,
    TestCaseCapability,
)
from agentproof.security.identifiers import (
    OpaqueIdentifierError,
    validate_opaque_identifier,
)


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
    try:
        actor_id = validate_opaque_identifier(actor_id, label="actor ID")
    except OpaqueIdentifierError as exc:
        raise GoldenSetApprovalError(str(exc)) from exc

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

    capabilities = list(
        session.scalars(
            select(Capability).where(Capability.spec_version_id == golden.spec_version_id)
        )
    )
    known_by_id = {item.id: item for item in capabilities}
    by_case_id = {case.id: case for case in cases}
    mappings = {case.stable_key: [] for case in cases}
    for case_id, capability_id in session.execute(
        select(TestCaseCapability.test_case_id, TestCaseCapability.capability_id).where(
            TestCaseCapability.test_case_id.in_(tuple(by_case_id))
        )
    ):
        capability = known_by_id.get(capability_id)
        if capability is None:
            raise GoldenSetApprovalError(
                "case capability mapping does not belong to the Golden Set spec"
            )
        mappings[by_case_id[case_id].stable_key].append(capability.stable_id)

    for case in cases:
        actual_mapping = sorted(set(mappings[case.stable_key]))
        if not actual_mapping:
            raise GoldenSetApprovalError("every case must map to at least one real capability")
        if set(actual_mapping) != set(case.requirement_ids):
            raise GoldenSetApprovalError(
                "case capability snapshot does not match database mappings"
            )
        if case.severity == "CRITICAL":
            if not any(
                isinstance(checker, dict)
                and checker.get("version") == "builtin-v1"
                and isinstance(checker.get("checker_type"), str)
                and checker.get("checker_type")
                for checker in case.checker_plan
            ):
                raise GoldenSetApprovalError(
                    "Critical cases require builtin deterministic checker plans"
                )

    covered = {stable_id for stable_ids in mappings.values() for stable_id in stable_ids}
    core = {
        item.stable_id
        for item in capabilities
        if str(item.priority).upper() in {"CRITICAL", "HIGH"}
    } or {item.stable_id for item in capabilities}
    if core - covered:
        raise GoldenSetApprovalError("every core capability must be covered")

    spec = session.get(SpecVersion, golden.spec_version_id)
    rubric = session.get(RubricVersion, golden.rubric_version_id)
    if spec is None or rubric is None:
        raise GoldenSetApprovalError("Golden Set dependencies are missing")
    current_checksum = golden_set_checksum(
        cases,
        spec_checksum=spec.checksum,
        rubric_checksum=rubric.checksum,
        capability_mappings=mappings,
    )
    if current_checksum != golden.checksum:
        raise GoldenSetApprovalError("Golden Set checksum drift detected")

    project = session.get(Project, golden.project_id)
    previous = GoldenSetState(golden.state)
    golden.state = transition_golden_set(
        previous,
        GoldenSetState.APPROVED,
        current_checksum=current_checksum,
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
        details={"checksum": current_checksum, "reviewed_case_count": len(cases)},
    )
    session.flush()
    return golden
