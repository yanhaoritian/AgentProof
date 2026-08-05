from __future__ import annotations

import hashlib
import uuid
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from pydantic import ValidationError
from sqlalchemy import delete, func, select
from sqlalchemy.orm import Session

from agentproof.api.schemas.golden_sets import TestCaseUpdate
from agentproof.domain.checksums import golden_set_checksum
from agentproof.domain.enums import (
    GoldenSetState,
    JobState,
    SpecVersionState,
    TestCaseReviewState,
)
from agentproof.domain.state_machines import transition_case_review, transition_golden_set
from agentproof.infrastructure.audit import append_audit
from agentproof.infrastructure.db.models import (
    Capability,
    GoldenSetVersion,
    Job,
    Project,
    RubricVersion,
    SpecVersion,
    TestCase,
    TestCaseCapability,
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
from agentproof.services.case_generator import DeterministicChecker, Severity


CASE_GENERATION_STAGE_VERSION = "casegen-day2-v1"
MIN_GOLDEN_CASES = 30
MAX_GOLDEN_CASES = 50
MIN_CASE_CATEGORIES = 6
CORE_PRIORITIES = frozenset({"CRITICAL", "HIGH"})


class GoldenWorkflowError(ValueError):
    """A Golden Set command conflicts with the persisted workflow contract."""


@dataclass(frozen=True)
class GoldenWriteResult:
    response: dict[str, Any]
    status_code: int
    replayed: bool


def _project_for_golden(session: Session, golden: GoldenSetVersion) -> Project:
    project = session.scalar(
        select(Project).where(Project.id == golden.project_id).with_for_update()
    )
    if project is None:
        raise GoldenWorkflowError("project not found")
    return project


def _cases_for_golden(
    session: Session,
    golden_set_version_id: uuid.UUID,
    *,
    for_update: bool = False,
) -> list[TestCase]:
    statement = (
        select(TestCase)
        .where(TestCase.golden_set_version_id == golden_set_version_id)
        .order_by(TestCase.stable_key)
    )
    if for_update:
        statement = statement.with_for_update()
    return list(session.scalars(statement))


def _capabilities_for_spec(
    session: Session, spec_version_id: uuid.UUID, *, for_update: bool = False
) -> list[Capability]:
    statement = (
        select(Capability)
        .where(Capability.spec_version_id == spec_version_id)
        .order_by(Capability.stable_id)
    )
    if for_update:
        statement = statement.with_for_update()
    return list(session.scalars(statement))


def _database_mappings(
    session: Session,
    *,
    golden: GoldenSetVersion,
    cases: Sequence[TestCase],
) -> dict[str, list[str]]:
    """Load capability mappings from the normalized join table.

    ``TestCase.requirement_ids`` is retained as a convenient snapshot for API
    consumers, but approval must be bound to real Capability rows.  A mapping
    that points at another Spec is treated as corruption instead of being
    silently omitted.
    """

    by_id = {case.id: case for case in cases}
    mappings = {case.stable_key: [] for case in cases}
    if not by_id:
        return mappings

    rows = session.execute(
        select(
            TestCaseCapability.test_case_id,
            Capability.stable_id,
            Capability.spec_version_id,
        )
        .join(Capability, Capability.id == TestCaseCapability.capability_id)
        .where(TestCaseCapability.test_case_id.in_(tuple(by_id)))
    )
    for test_case_id, stable_id, spec_version_id in rows:
        case = by_id.get(test_case_id)
        if case is None:
            raise GoldenWorkflowError("capability mapping references an unknown case")
        if spec_version_id != golden.spec_version_id:
            raise GoldenWorkflowError(
                f"case {case.stable_key} maps to a capability from another spec"
            )
        mappings[case.stable_key].append(stable_id)

    return {
        stable_key: sorted(set(stable_ids))
        for stable_key, stable_ids in mappings.items()
    }


def compute_capability_coverage(
    capabilities: Iterable[Any], mappings: Mapping[str, Sequence[str]]
) -> dict[str, int]:
    """Return case counts per capability, including uncovered capabilities."""

    coverage = {item.stable_id: 0 for item in capabilities}
    for stable_ids in mappings.values():
        for stable_id in set(stable_ids):
            if stable_id in coverage:
                coverage[stable_id] += 1
    return dict(sorted(coverage.items()))


def _validate_checker_plan(case: Any) -> None:
    if not case.checker_plan:
        raise GoldenWorkflowError(
            f"case {case.stable_key} requires at least one deterministic checker"
        )

    validated: list[DeterministicChecker] = []
    for index, checker in enumerate(case.checker_plan):
        try:
            validated.append(DeterministicChecker.model_validate(checker))
        except ValidationError as exc:
            raise GoldenWorkflowError(
                f"case {case.stable_key} checker {index} is not a legal builtin-v1 checker"
            ) from exc

    if case.severity == "CRITICAL" and not any(
        checker.version == "builtin-v1" and checker.severity is Severity.CRITICAL
        for checker in validated
    ):
        raise GoldenWorkflowError(
            f"Critical case {case.stable_key} requires a Critical builtin-v1 checker"
        )


def validate_suite_for_review(
    cases: Sequence[Any],
    capabilities: Sequence[Any],
    mappings: Mapping[str, Sequence[str]],
) -> dict[str, int]:
    """Apply the deterministic Human Gate preconditions.

    The validator is intentionally provider-independent and operates on the
    persisted suite.  It is reused at submit and approve so a previously valid
    suite cannot bypass the gate after database drift.
    """

    if not MIN_GOLDEN_CASES <= len(cases) <= MAX_GOLDEN_CASES:
        raise GoldenWorkflowError("Golden Set must contain between 30 and 50 cases")

    stable_keys = [case.stable_key for case in cases]
    if len(stable_keys) != len(set(stable_keys)):
        raise GoldenWorkflowError("Golden Set case stable keys must be unique")

    categories = {case.case_type for case in cases}
    if len(categories) < MIN_CASE_CATEGORIES:
        raise GoldenWorkflowError("Golden Set must cover at least six case categories")

    known = {item.stable_id for item in capabilities}
    if not known:
        raise GoldenWorkflowError("Golden Set spec has no capabilities")

    covered: set[str] = set()
    for case in cases:
        mapped = set(mappings.get(case.stable_key, ()))
        if not mapped:
            raise GoldenWorkflowError(
                f"case {case.stable_key} must map to at least one real capability"
            )
        unknown = mapped - known
        if unknown:
            raise GoldenWorkflowError(
                f"case {case.stable_key} maps to unknown capabilities: {sorted(unknown)}"
            )
        snapshot_ids = set(case.requirement_ids)
        if snapshot_ids != mapped:
            raise GoldenWorkflowError(
                f"case {case.stable_key} capability snapshot does not match database mappings"
            )
        covered.update(mapped)
        _validate_checker_plan(case)

    core = {
        item.stable_id
        for item in capabilities
        if str(item.priority).upper() in CORE_PRIORITIES
    }
    if not core:
        core = known
    missing_core = core - covered
    if missing_core:
        raise GoldenWorkflowError(
            f"Golden Set does not cover core capabilities: {sorted(missing_core)}"
        )
    if len(covered) < 6:
        raise GoldenWorkflowError(
            "Golden Set must cover at least six capability or risk categories"
        )

    return compute_capability_coverage(capabilities, mappings)


def _current_checksum(
    session: Session,
    *,
    golden: GoldenSetVersion,
    cases: Sequence[TestCase] | None = None,
) -> tuple[str, list[TestCase], dict[str, list[str]]]:
    spec = session.get(SpecVersion, golden.spec_version_id)
    rubric = session.get(RubricVersion, golden.rubric_version_id)
    if spec is None or rubric is None:
        raise GoldenWorkflowError("Golden Set version dependencies are missing")
    case_items = list(cases) if cases is not None else _cases_for_golden(session, golden.id)
    mappings = _database_mappings(session, golden=golden, cases=case_items)
    checksum = golden_set_checksum(
        case_items,
        spec_checksum=spec.checksum,
        rubric_checksum=rubric.checksum,
        capability_mappings=mappings,
    )
    return checksum, case_items, mappings


def _case_payload(case: TestCase, requirement_ids: Sequence[str]) -> dict[str, Any]:
    return {
        "id": str(case.id),
        "stable_key": case.stable_key,
        "suite_version": case.suite_version,
        "mode": case.mode,
        "case_type": case.case_type,
        "task": case.task,
        "fixtures": case.fixtures,
        "expected": case.expected,
        "checker_plan": case.checker_plan,
        "rubric": case.rubric,
        "severity": case.severity,
        "labels": case.labels,
        "requirement_ids": list(requirement_ids),
        "provenance": case.provenance,
        "review_status": case.review_status,
        "created_at": case.created_at.isoformat(),
        "updated_at": case.updated_at.isoformat(),
    }


def _golden_payload(
    session: Session,
    golden: GoldenSetVersion,
    *,
    cases: Sequence[TestCase] | None = None,
    mappings: Mapping[str, Sequence[str]] | None = None,
) -> dict[str, Any]:
    case_items = list(cases) if cases is not None else _cases_for_golden(session, golden.id)
    mapping_items = (
        {key: list(value) for key, value in mappings.items()}
        if mappings is not None
        else _database_mappings(session, golden=golden, cases=case_items)
    )
    capabilities = _capabilities_for_spec(session, golden.spec_version_id)
    return {
        "id": str(golden.id),
        "project_id": str(golden.project_id),
        "spec_version_id": str(golden.spec_version_id),
        "rubric_version_id": str(golden.rubric_version_id),
        "version_no": golden.version_no,
        "name": golden.name,
        "state": golden.state,
        "checksum": golden.checksum,
        "approved_by": golden.approved_by,
        "approved_at": golden.approved_at.isoformat() if golden.approved_at else None,
        "rejected_reason": golden.rejected_reason,
        "cases": [
            _case_payload(case, mapping_items.get(case.stable_key, ()))
            for case in case_items
        ],
        "coverage": compute_capability_coverage(capabilities, mapping_items),
        "created_at": golden.created_at.isoformat(),
        "updated_at": golden.updated_at.isoformat(),
    }


def load_golden_set_payload(
    session: Session, golden_set_version_id: uuid.UUID
) -> dict[str, Any]:
    golden = session.get(GoldenSetVersion, golden_set_version_id)
    if golden is None:
        raise GoldenWorkflowError("golden set version not found")
    return _golden_payload(session, golden)


def enqueue_case_generation(
    session: Session,
    *,
    spec_version_id: uuid.UUID,
    count: int,
    idempotency_key: str,
    actor_id: str,
    request_id: str | None,
) -> GoldenWriteResult:
    spec = session.scalar(
        select(SpecVersion).where(SpecVersion.id == spec_version_id).with_for_update()
    )
    if spec is None:
        raise GoldenWorkflowError("spec version not found")
    project = session.scalar(
        select(Project).where(Project.id == spec.project_id).with_for_update()
    )
    if project is None:
        raise GoldenWorkflowError("project not found")

    payload = {"count": count}
    request_hash = canonical_request_hash(payload)
    route_key = f"POST /v1/spec-versions/{spec.id}/case-generation"
    stored = find_stored_response(
        session,
        workspace_id=project.workspace_id,
        route_key=route_key,
        idempotency_key=idempotency_key,
        request_hash=request_hash,
    )
    if stored is not None:
        return GoldenWriteResult(stored.body, stored.status_code, True)

    if spec.status != SpecVersionState.CONFIRMED.value:
        raise GoldenWorkflowError("case generation requires a CONFIRMED spec")
    if not MIN_GOLDEN_CASES <= count <= MAX_GOLDEN_CASES:
        raise GoldenWorkflowError("case count must be between 30 and 50")
    if not _capabilities_for_spec(session, spec.id):
        raise GoldenWorkflowError("confirmed spec has no capabilities")

    rubric = session.scalar(
        select(RubricVersion)
        .where(RubricVersion.spec_version_id == spec.id)
        .order_by(RubricVersion.version_no.desc())
        .limit(1)
    )
    if rubric is None:
        raise GoldenWorkflowError("confirmed spec has no rubric version")

    version_no = (
        session.scalar(
            select(func.coalesce(func.max(GoldenSetVersion.version_no), 0)).where(
                GoldenSetVersion.project_id == project.id
            )
        )
        or 0
    ) + 1
    empty_checksum = golden_set_checksum(
        [],
        spec_checksum=spec.checksum,
        rubric_checksum=rubric.checksum,
        capability_mappings={},
    )
    golden = GoldenSetVersion(
        project_id=project.id,
        spec_version_id=spec.id,
        rubric_version_id=rubric.id,
        version_no=version_no,
        name=f"golden-v{version_no}",
        state=GoldenSetState.DRAFT.value,
        checksum=empty_checksum,
    )
    session.add(golden)
    session.flush()
    append_audit(
        session,
        workspace_id=project.workspace_id,
        actor_type="USER",
        actor_id=actor_id,
        action="golden_set.created",
        entity_type="golden_set_version",
        entity_id=golden.id,
        after_state=golden.state,
        request_id=request_id,
        details={
            "version_no": version_no,
            "spec_version_id": str(spec.id),
            "rubric_version_id": str(rubric.id),
        },
    )

    previous = GoldenSetState(golden.state)
    golden.state = transition_golden_set(previous, GoldenSetState.GENERATING).value
    append_audit(
        session,
        workspace_id=project.workspace_id,
        actor_type="USER",
        actor_id=actor_id,
        action="golden_set.generation_requested",
        entity_type="golden_set_version",
        entity_id=golden.id,
        before_state=previous.value,
        after_state=golden.state,
        request_id=request_id,
        details={"requested_case_count": count},
    )

    dedupe_key = hashlib.sha256(
        f"{golden.id}:generate_cases:{CASE_GENERATION_STAGE_VERSION}".encode()
    ).hexdigest()
    job = Job(
        workspace_id=project.workspace_id,
        kind="generate_cases",
        payload_json={
            "spec_version_id": str(spec.id),
            "golden_set_version_id": str(golden.id),
            "count": count,
            "stage_version": CASE_GENERATION_STAGE_VERSION,
        },
        state=JobState.READY.value,
        dedupe_key=dedupe_key,
        priority=30,
        max_attempts=2,
    )
    session.add(job)
    session.flush()
    append_audit(
        session,
        workspace_id=project.workspace_id,
        actor_type="SYSTEM",
        actor_id="casegen-dispatcher",
        action="job.created",
        entity_type="job",
        entity_id=job.id,
        after_state=job.state,
        request_id=request_id,
        details={"kind": job.kind, "golden_set_version_id": str(golden.id)},
    )

    response = {
        "operation_id": str(job.id),
        "job_state": job.state,
        "resource_id": str(golden.id),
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
    return GoldenWriteResult(response, 202, False)


def update_test_case(
    session: Session,
    *,
    golden_set_version_id: uuid.UUID,
    case_id: uuid.UUID,
    command: TestCaseUpdate,
    idempotency_key: str,
    actor_id: str,
    request_id: str | None,
) -> GoldenWriteResult:
    golden = session.scalar(
        select(GoldenSetVersion)
        .where(GoldenSetVersion.id == golden_set_version_id)
        .with_for_update()
    )
    if golden is None:
        raise GoldenWorkflowError("golden set version not found")
    project = _project_for_golden(session, golden)
    payload = command.model_dump(mode="json", exclude_unset=True)
    request_hash = canonical_request_hash(payload)
    route_key = f"PATCH /v1/golden-set-versions/{golden.id}/cases/{case_id}"
    stored = find_stored_response(
        session,
        workspace_id=project.workspace_id,
        route_key=route_key,
        idempotency_key=idempotency_key,
        request_hash=request_hash,
    )
    if stored is not None:
        return GoldenWriteResult(stored.body, stored.status_code, True)
    if golden.state != GoldenSetState.REVIEW_REQUIRED.value:
        raise GoldenWorkflowError("cases are editable only while Golden Set review is required")
    if any(value is None for value in payload.values()):
        raise GoldenWorkflowError("case fields cannot be set to null")

    case = session.scalar(
        select(TestCase)
        .where(
            TestCase.id == case_id,
            TestCase.golden_set_version_id == golden.id,
        )
        .with_for_update()
    )
    if case is None:
        raise GoldenWorkflowError("test case not found")

    if "requirement_ids" in payload:
        requirement_ids = list(payload.pop("requirement_ids"))
        if len(requirement_ids) != len(set(requirement_ids)):
            raise GoldenWorkflowError("case capability mappings must be unique")
        capabilities = list(
            session.scalars(
                select(Capability)
                .where(
                    Capability.spec_version_id == golden.spec_version_id,
                    Capability.stable_id.in_(tuple(requirement_ids)),
                )
                .with_for_update()
            )
        )
        by_stable_id = {item.stable_id: item for item in capabilities}
        unknown = set(requirement_ids) - set(by_stable_id)
        if unknown:
            raise GoldenWorkflowError(
                f"case maps to unknown capabilities: {sorted(unknown)}"
            )
        session.execute(
            delete(TestCaseCapability).where(TestCaseCapability.test_case_id == case.id)
        )
        for stable_id in requirement_ids:
            session.add(
                TestCaseCapability(
                    test_case_id=case.id,
                    capability_id=by_stable_id[stable_id].id,
                )
            )
        case.requirement_ids = requirement_ids

    for field, value in payload.items():
        setattr(case, field, value)

    previous_review = TestCaseReviewState(case.review_status)
    case.review_status = transition_case_review(
        previous_review, TestCaseReviewState.DRAFT
    ).value
    session.flush()
    actual_checksum, cases, mappings = _current_checksum(session, golden=golden)
    previous_checksum = golden.checksum
    previous_golden_state = GoldenSetState(golden.state)
    golden.state = transition_golden_set(
        previous_golden_state, GoldenSetState.REVIEW_REQUIRED
    ).value
    golden.checksum = actual_checksum
    append_audit(
        session,
        workspace_id=project.workspace_id,
        actor_type="USER",
        actor_id=actor_id,
        action="test_case.updated",
        entity_type="test_case",
        entity_id=case.id,
        before_state=previous_review.value,
        after_state=case.review_status,
        request_id=request_id,
        details={
            "changed_fields": sorted(command.model_fields_set),
            "golden_set_version_id": str(golden.id),
            "previous_checksum": previous_checksum,
            "checksum": actual_checksum,
        },
    )
    append_audit(
        session,
        workspace_id=project.workspace_id,
        actor_type="USER",
        actor_id=actor_id,
        action="golden_set.content_changed",
        entity_type="golden_set_version",
        entity_id=golden.id,
        before_state=previous_golden_state.value,
        after_state=golden.state,
        request_id=request_id,
        details={"previous_checksum": previous_checksum, "checksum": actual_checksum},
    )
    session.flush()
    response = _golden_payload(session, golden, cases=cases, mappings=mappings)
    save_response(
        session,
        workspace_id=project.workspace_id,
        route_key=route_key,
        idempotency_key=idempotency_key,
        request_hash=request_hash,
        status_code=200,
        body=response,
    )
    return GoldenWriteResult(response, 200, False)


def set_case_review_status(
    session: Session,
    *,
    golden_set_version_id: uuid.UUID,
    case_id: uuid.UUID,
    target: TestCaseReviewState,
    reason: str | None,
    idempotency_key: str,
    actor_id: str,
    request_id: str | None,
) -> GoldenWriteResult:
    if target not in {TestCaseReviewState.REVIEWED, TestCaseReviewState.REJECTED}:
        raise GoldenWorkflowError("unsupported case review action")
    golden = session.scalar(
        select(GoldenSetVersion)
        .where(GoldenSetVersion.id == golden_set_version_id)
        .with_for_update()
    )
    if golden is None:
        raise GoldenWorkflowError("golden set version not found")
    project = _project_for_golden(session, golden)
    action_name = "review" if target is TestCaseReviewState.REVIEWED else "reject"
    payload = {"reason": reason}
    request_hash = canonical_request_hash(payload)
    route_key = (
        f"POST /v1/golden-set-versions/{golden.id}/cases/{case_id}/{action_name}"
    )
    stored = find_stored_response(
        session,
        workspace_id=project.workspace_id,
        route_key=route_key,
        idempotency_key=idempotency_key,
        request_hash=request_hash,
    )
    if stored is not None:
        return GoldenWriteResult(stored.body, stored.status_code, True)
    if golden.state != GoldenSetState.REVIEW_REQUIRED.value:
        raise GoldenWorkflowError("case review is allowed only while Golden Set review is required")

    case = session.scalar(
        select(TestCase)
        .where(
            TestCase.id == case_id,
            TestCase.golden_set_version_id == golden.id,
        )
        .with_for_update()
    )
    if case is None:
        raise GoldenWorkflowError("test case not found")
    previous = TestCaseReviewState(case.review_status)
    case.review_status = transition_case_review(previous, target).value

    mappings = _database_mappings(session, golden=golden, cases=[case])
    mapped = mappings.get(case.stable_key, [])
    capabilities = _capabilities_for_spec(session, golden.spec_version_id)
    known = {item.stable_id for item in capabilities}
    if not mapped or set(mapped) - known or set(case.requirement_ids) != set(mapped):
        raise GoldenWorkflowError("case must map consistently to real capabilities before review")
    _validate_checker_plan(case)

    append_audit(
        session,
        workspace_id=project.workspace_id,
        actor_type="HUMAN",
        actor_id=actor_id,
        action=f"test_case.{target.value.lower()}",
        entity_type="test_case",
        entity_id=case.id,
        before_state=previous.value,
        after_state=case.review_status,
        request_id=request_id,
        details={
            "golden_set_version_id": str(golden.id),
            "reason": reason,
        },
    )
    session.flush()
    response = _case_payload(case, mapped)
    save_response(
        session,
        workspace_id=project.workspace_id,
        route_key=route_key,
        idempotency_key=idempotency_key,
        request_hash=request_hash,
        status_code=200,
        body=response,
    )
    return GoldenWriteResult(response, 200, False)


def submit_golden_set_review(
    session: Session,
    *,
    golden_set_version_id: uuid.UUID,
    idempotency_key: str,
    actor_id: str,
    request_id: str | None,
) -> GoldenWriteResult:
    golden = session.scalar(
        select(GoldenSetVersion)
        .where(GoldenSetVersion.id == golden_set_version_id)
        .with_for_update()
    )
    if golden is None:
        raise GoldenWorkflowError("golden set version not found")
    project = _project_for_golden(session, golden)
    payload: dict[str, Any] = {}
    request_hash = canonical_request_hash(payload)
    route_key = f"POST /v1/golden-set-versions/{golden.id}/submit-review"
    stored = find_stored_response(
        session,
        workspace_id=project.workspace_id,
        route_key=route_key,
        idempotency_key=idempotency_key,
        request_hash=request_hash,
    )
    if stored is not None:
        return GoldenWriteResult(stored.body, stored.status_code, True)
    if golden.state != GoldenSetState.REVIEW_REQUIRED.value:
        raise GoldenWorkflowError("only REVIEW_REQUIRED Golden Sets can be submitted")

    cases = _cases_for_golden(session, golden.id, for_update=True)
    mappings = _database_mappings(session, golden=golden, cases=cases)
    capabilities = _capabilities_for_spec(session, golden.spec_version_id)
    coverage = validate_suite_for_review(cases, capabilities, mappings)
    actual_checksum, _, _ = _current_checksum(session, golden=golden, cases=cases)
    previous_checksum = golden.checksum
    previous = GoldenSetState(golden.state)
    golden.state = transition_golden_set(
        previous, GoldenSetState.REVIEW_REQUIRED
    ).value
    golden.checksum = actual_checksum
    append_audit(
        session,
        workspace_id=project.workspace_id,
        actor_type="HUMAN",
        actor_id=actor_id,
        action="golden_set.review_submitted",
        entity_type="golden_set_version",
        entity_id=golden.id,
        before_state=previous.value,
        after_state=golden.state,
        request_id=request_id,
        details={
            "case_count": len(cases),
            "category_count": len({case.case_type for case in cases}),
            "covered_capability_count": sum(1 for count in coverage.values() if count > 0),
            "previous_checksum": previous_checksum,
            "checksum": actual_checksum,
        },
    )
    session.flush()
    response = _golden_payload(session, golden, cases=cases, mappings=mappings)
    save_response(
        session,
        workspace_id=project.workspace_id,
        route_key=route_key,
        idempotency_key=idempotency_key,
        request_hash=request_hash,
        status_code=200,
        body=response,
    )
    return GoldenWriteResult(response, 200, False)


def approve_golden_set_version(
    session: Session,
    *,
    golden_set_version_id: uuid.UUID,
    submitted_checksum: str,
    idempotency_key: str,
    actor_id: str,
    request_id: str | None,
) -> GoldenWriteResult:
    try:
        actor_id = validate_opaque_identifier(actor_id, label="actor ID")
    except OpaqueIdentifierError as exc:
        raise GoldenWorkflowError(str(exc)) from exc

    golden = session.scalar(
        select(GoldenSetVersion)
        .where(GoldenSetVersion.id == golden_set_version_id)
        .with_for_update()
    )
    if golden is None:
        raise GoldenWorkflowError("golden set version not found")
    project = _project_for_golden(session, golden)
    payload = {"checksum": submitted_checksum}
    request_hash = canonical_request_hash(payload)
    route_key = f"POST /v1/golden-set-versions/{golden.id}/approve"
    stored = find_stored_response(
        session,
        workspace_id=project.workspace_id,
        route_key=route_key,
        idempotency_key=idempotency_key,
        request_hash=request_hash,
    )
    if stored is not None:
        return GoldenWriteResult(stored.body, stored.status_code, True)
    if golden.state != GoldenSetState.REVIEW_REQUIRED.value:
        raise GoldenWorkflowError("only REVIEW_REQUIRED Golden Sets can be approved")

    cases = _cases_for_golden(session, golden.id, for_update=True)
    mappings = _database_mappings(session, golden=golden, cases=cases)
    capabilities = _capabilities_for_spec(session, golden.spec_version_id)
    validate_suite_for_review(cases, capabilities, mappings)
    if any(case.review_status != TestCaseReviewState.REVIEWED.value for case in cases):
        raise GoldenWorkflowError("every case must be REVIEWED before approval")

    actual_checksum, _, _ = _current_checksum(session, golden=golden, cases=cases)
    if actual_checksum != golden.checksum:
        raise GoldenWorkflowError("Golden Set checksum drift detected; submit review again")

    previous = GoldenSetState(golden.state)
    next_state = transition_golden_set(
        previous,
        GoldenSetState.APPROVED,
        current_checksum=actual_checksum,
        submitted_checksum=submitted_checksum,
    )

    previously_approved = list(
        session.scalars(
            select(GoldenSetVersion)
            .where(
                GoldenSetVersion.project_id == golden.project_id,
                GoldenSetVersion.id != golden.id,
                GoldenSetVersion.state == GoldenSetState.APPROVED.value,
            )
            .with_for_update()
        )
    )
    for old in previously_approved:
        old_previous = GoldenSetState(old.state)
        old.state = transition_golden_set(
            old_previous, GoldenSetState.SUPERSEDED
        ).value
        append_audit(
            session,
            workspace_id=project.workspace_id,
            actor_type="SYSTEM",
            actor_id="golden-version-manager",
            action="golden_set.superseded",
            entity_type="golden_set_version",
            entity_id=old.id,
            before_state=old_previous.value,
            after_state=old.state,
            request_id=request_id,
            details={"superseded_by": str(golden.id)},
        )

    golden.state = next_state.value
    golden.approved_by = actor_id
    golden.approved_at = datetime.now(UTC)
    golden.rejected_reason = None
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
        details={
            "checksum": actual_checksum,
            "reviewed_case_count": len(cases),
            "superseded_version_ids": [str(item.id) for item in previously_approved],
        },
    )
    session.flush()
    response = _golden_payload(session, golden, cases=cases, mappings=mappings)
    save_response(
        session,
        workspace_id=project.workspace_id,
        route_key=route_key,
        idempotency_key=idempotency_key,
        request_hash=request_hash,
        status_code=200,
        body=response,
    )
    return GoldenWriteResult(response, 200, False)


def reject_golden_set_version(
    session: Session,
    *,
    golden_set_version_id: uuid.UUID,
    reason: str,
    idempotency_key: str,
    actor_id: str,
    request_id: str | None,
) -> GoldenWriteResult:
    golden = session.scalar(
        select(GoldenSetVersion)
        .where(GoldenSetVersion.id == golden_set_version_id)
        .with_for_update()
    )
    if golden is None:
        raise GoldenWorkflowError("golden set version not found")
    project = _project_for_golden(session, golden)
    payload = {"reason": reason}
    request_hash = canonical_request_hash(payload)
    route_key = f"POST /v1/golden-set-versions/{golden.id}/reject"
    stored = find_stored_response(
        session,
        workspace_id=project.workspace_id,
        route_key=route_key,
        idempotency_key=idempotency_key,
        request_hash=request_hash,
    )
    if stored is not None:
        return GoldenWriteResult(stored.body, stored.status_code, True)
    if golden.state != GoldenSetState.REVIEW_REQUIRED.value:
        raise GoldenWorkflowError("only REVIEW_REQUIRED Golden Sets can be rejected")

    previous = GoldenSetState(golden.state)
    golden.state = transition_golden_set(previous, GoldenSetState.DRAFT).value
    golden.rejected_reason = reason
    append_audit(
        session,
        workspace_id=project.workspace_id,
        actor_type="HUMAN",
        actor_id=actor_id,
        action="golden_set.rejected",
        entity_type="golden_set_version",
        entity_id=golden.id,
        before_state=previous.value,
        after_state=golden.state,
        request_id=request_id,
        details={"reason": reason},
    )
    session.flush()
    response = _golden_payload(session, golden)
    save_response(
        session,
        workspace_id=project.workspace_id,
        route_key=route_key,
        idempotency_key=idempotency_key,
        request_hash=request_hash,
        status_code=200,
        body=response,
    )
    return GoldenWriteResult(response, 200, False)
