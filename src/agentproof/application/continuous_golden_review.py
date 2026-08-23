from __future__ import annotations

import base64
import re
import uuid
from dataclasses import dataclass, field
from hmac import compare_digest
from typing import Any, Self

from pydantic import BaseModel, ConfigDict, ValidationError, field_validator, model_validator
from sqlalchemy import select
from sqlalchemy.orm import Session

from agentproof.application.golden_workflow import (
    GoldenWorkflowError,
    approve_golden_set_version,
    load_golden_set_payload,
    set_case_review_status,
    submit_golden_set_review,
)
from agentproof.domain.checksums import canonical_sha256
from agentproof.domain.enums import GoldenSetState, TestCaseReviewState
from agentproof.domain.errors import InvalidStateTransition
from agentproof.infrastructure.db.models import GoldenSetVersion, Project, TestCase
from agentproof.security.identifiers import OpaqueIdentifierError, validate_opaque_identifier


_SHA256 = re.compile(r"^[0-9a-f]{64}$")
_REVIEW_REASON = "checksum-bound continuous Human Gate review"


class ContinuousGoldenReviewError(ValueError):
    """A browser Human Gate command conflicts with the frozen Golden Set."""


class _BulkReviewCommand(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    golden_set_version_id: uuid.UUID
    displayed_checksum: str
    reviewer_id: str
    acknowledged_all_cases: bool

    @field_validator("displayed_checksum")
    @classmethod
    def validate_checksum(cls, value: str) -> str:
        if not _SHA256.fullmatch(value):
            raise ValueError("displayed checksum must be the exact lowercase SHA-256")
        return value

    @field_validator("reviewer_id")
    @classmethod
    def validate_reviewer_id(cls, value: str) -> str:
        try:
            return validate_opaque_identifier(value, label="reviewer ID")
        except OpaqueIdentifierError as exc:
            raise ValueError(str(exc)) from exc

    @model_validator(mode="after")
    def require_case_attestation(self) -> Self:
        if not self.acknowledged_all_cases:
            raise ValueError(
                "explicit confirmation that every displayed case was reviewed is required"
            )
        return self


class _ApprovalCommand(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    golden_set_version_id: uuid.UUID
    displayed_checksum: str
    reviewer_id: str
    confirmed_immutable: bool

    @field_validator("displayed_checksum")
    @classmethod
    def validate_checksum(cls, value: str) -> str:
        if not _SHA256.fullmatch(value):
            raise ValueError("displayed checksum must be the exact lowercase SHA-256")
        return value

    @field_validator("reviewer_id")
    @classmethod
    def validate_reviewer_id(cls, value: str) -> str:
        try:
            return validate_opaque_identifier(value, label="reviewer ID")
        except OpaqueIdentifierError as exc:
            raise ValueError(str(exc)) from exc

    @model_validator(mode="after")
    def require_immutable_attestation(self) -> Self:
        if not self.confirmed_immutable:
            raise ValueError(
                "explicit confirmation of immutable checksum-bound approval is required"
            )
        return self


@dataclass(frozen=True, slots=True)
class ContinuousReviewCase:
    id: uuid.UUID
    stable_key: str
    case_type: str
    severity: str
    source: str
    source_refs: tuple[str, ...]
    task: dict[str, Any]
    expected: dict[str, Any]
    checker_plan: tuple[Any, ...]
    rubric: tuple[Any, ...]
    review_status: str
    suite_version: str = ""
    mode: str = ""
    fixtures: dict[str, Any] = field(default_factory=dict)
    labels: tuple[str, ...] = ()
    requirement_ids: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class ContinuousGoldenReviewView:
    golden_set_version_id: uuid.UUID
    project_id: uuid.UUID
    project_name: str
    name: str
    version_no: int
    state: str
    checksum: str
    cases: tuple[ContinuousReviewCase, ...]
    all_cases_reviewed: bool


@dataclass(frozen=True, slots=True)
class BulkReviewResult:
    golden_set_version_id: uuid.UUID
    project_id: uuid.UUID
    checksum: str
    reviewed_case_count: int


@dataclass(frozen=True, slots=True)
class ContinuousApprovalResult:
    golden_set_version_id: uuid.UUID
    project_id: uuid.UUID
    checksum: str


@dataclass(frozen=True, slots=True)
class _LockedReviewCase:
    id: uuid.UUID
    stable_key: str


@dataclass(frozen=True, slots=True)
class _LockedReviewSnapshot:
    golden_set_version_id: uuid.UUID
    project_id: uuid.UUID
    checksum: str
    cases: tuple[_LockedReviewCase, ...]


def _validation_error(exc: ValidationError) -> ContinuousGoldenReviewError:
    messages = []
    for item in exc.errors(include_url=False, include_context=False, include_input=False):
        message = str(item["msg"])
        if message.startswith("Value error, "):
            message = message.removeprefix("Value error, ")
        messages.append(message)
    return ContinuousGoldenReviewError("; ".join(messages))


def _source_projection(provenance: object) -> tuple[str, tuple[str, ...]]:
    if not isinstance(provenance, dict):
        return "NOT_RECORDED", ()
    raw_source = provenance.get("source")
    source = raw_source if isinstance(raw_source, str) and raw_source else "NOT_RECORDED"
    raw_refs = provenance.get("source_refs", ())
    refs = (
        tuple(str(item) for item in raw_refs)
        if isinstance(raw_refs, (list, tuple))
        else ()
    )
    return source, refs


def load_continuous_golden_review_view(
    session: Session,
    golden_set_version_id: uuid.UUID,
) -> ContinuousGoldenReviewView:
    try:
        payload = load_golden_set_payload(session, golden_set_version_id)
    except GoldenWorkflowError as exc:
        raise ContinuousGoldenReviewError(str(exc)) from exc

    project_id = uuid.UUID(str(payload["project_id"]))
    project = session.get(Project, project_id)
    if project is None:
        raise ContinuousGoldenReviewError("project not found")

    case_views: list[ContinuousReviewCase] = []
    for item in sorted(payload["cases"], key=lambda value: str(value["stable_key"])):
        source, source_refs = _source_projection(item.get("provenance"))
        case_views.append(
            ContinuousReviewCase(
                id=uuid.UUID(str(item["id"])),
                stable_key=str(item["stable_key"]),
                case_type=str(item["case_type"]),
                severity=str(item["severity"]),
                source=source,
                source_refs=source_refs,
                task=dict(item.get("task") or {}),
                expected=dict(item.get("expected") or {}),
                checker_plan=tuple(item.get("checker_plan") or ()),
                rubric=tuple(item.get("rubric") or ()),
                review_status=str(item["review_status"]),
                suite_version=str(item.get("suite_version") or ""),
                mode=str(item.get("mode") or ""),
                fixtures=dict(item.get("fixtures") or {}),
                labels=tuple(str(value) for value in item.get("labels") or ()),
                requirement_ids=tuple(
                    str(value) for value in item.get("requirement_ids") or ()
                ),
            )
        )

    cases = tuple(case_views)
    return ContinuousGoldenReviewView(
        golden_set_version_id=uuid.UUID(str(payload["id"])),
        project_id=project_id,
        project_name=project.name,
        name=str(payload["name"]),
        version_no=int(payload["version_no"]),
        state=str(payload["state"]),
        checksum=str(payload["checksum"]),
        cases=cases,
        all_cases_reviewed=bool(cases)
        and all(case.review_status == TestCaseReviewState.REVIEWED.value for case in cases),
    )


def _derived_idempotency_key(
    action: str,
    *,
    golden_set_version_id: uuid.UUID,
    checksum: str,
    reviewer_id: str,
    stable_key: str | None = None,
) -> str:
    digest = canonical_sha256(
        {
            "action": action,
            "golden_set_version_id": str(golden_set_version_id),
            "checksum": checksum,
            "reviewer_id": reviewer_id,
            "stable_key": stable_key,
        }
    )
    # Internal keys must still pass the same no-PII validator as browser input.
    # Hex/UUID text can randomly contain an 11-digit run beginning with 13-19,
    # which the conservative redactor correctly treats as a Chinese phone
    # number.  RFC 4648 base32 uses A-Z and 2-7 only, so a deterministic key can
    # never be mistaken for a phone number while retaining the full entropy.
    encoded_golden_id = base64.b32encode(golden_set_version_id.bytes).decode(
        "ascii"
    ).rstrip("=")
    encoded_digest = base64.b32encode(bytes.fromhex(digest)).decode("ascii").rstrip(
        "="
    )
    return f"continuous-golden-{action}-{encoded_golden_id}-{encoded_digest}"


def _lock_review_snapshot(
    session: Session,
    command: _BulkReviewCommand,
) -> _LockedReviewSnapshot:
    golden = session.scalar(
        select(GoldenSetVersion)
        .where(GoldenSetVersion.id == command.golden_set_version_id)
        .with_for_update()
    )
    if golden is None:
        raise ContinuousGoldenReviewError("golden set version not found")
    if golden.state != GoldenSetState.REVIEW_REQUIRED.value:
        raise ContinuousGoldenReviewError(
            "bulk review requires a REVIEW_REQUIRED Golden Set"
        )
    if not compare_digest(golden.checksum, command.displayed_checksum):
        raise ContinuousGoldenReviewError(
            "displayed checksum is stale; reload and review the current Golden Set"
        )

    cases = tuple(
        _LockedReviewCase(id=case.id, stable_key=case.stable_key)
        for case in session.scalars(
            select(TestCase)
            .where(TestCase.golden_set_version_id == golden.id)
            .order_by(TestCase.stable_key)
            .with_for_update()
        )
    )
    if not cases:
        raise ContinuousGoldenReviewError("Golden Set has no cases to review")
    return _LockedReviewSnapshot(
        golden_set_version_id=golden.id,
        project_id=golden.project_id,
        checksum=golden.checksum,
        cases=cases,
    )


def bulk_review_golden_set(
    session: Session,
    *,
    golden_set_version_id: uuid.UUID,
    displayed_checksum: str,
    reviewer_id: str,
    acknowledged_all_cases: bool,
    request_id: str | None,
) -> BulkReviewResult:
    """Attest every displayed case and submit review in one caller transaction.

    The caller owns the transaction.  A stale checksum, an illegal case transition,
    or a submit validation failure therefore rolls back every case transition,
    audit row, and idempotency record created by this command.
    """

    try:
        command = _BulkReviewCommand(
            golden_set_version_id=golden_set_version_id,
            displayed_checksum=displayed_checksum,
            reviewer_id=reviewer_id,
            acknowledged_all_cases=acknowledged_all_cases,
        )
    except ValidationError as exc:
        raise _validation_error(exc) from exc

    snapshot = _lock_review_snapshot(session, command)
    try:
        for case in sorted(snapshot.cases, key=lambda item: item.stable_key):
            set_case_review_status(
                session,
                golden_set_version_id=snapshot.golden_set_version_id,
                case_id=case.id,
                target=TestCaseReviewState.REVIEWED,
                reason=_REVIEW_REASON,
                idempotency_key=_derived_idempotency_key(
                    "case-review",
                    golden_set_version_id=snapshot.golden_set_version_id,
                    checksum=snapshot.checksum,
                    reviewer_id=command.reviewer_id,
                    stable_key=case.stable_key,
                ),
                actor_id=command.reviewer_id,
                request_id=request_id,
            )

        submitted = submit_golden_set_review(
            session,
            golden_set_version_id=snapshot.golden_set_version_id,
            idempotency_key=_derived_idempotency_key(
                "submit-review",
                golden_set_version_id=snapshot.golden_set_version_id,
                checksum=snapshot.checksum,
                reviewer_id=command.reviewer_id,
            ),
            actor_id=command.reviewer_id,
            request_id=request_id,
        )
    except (GoldenWorkflowError, InvalidStateTransition) as exc:
        raise ContinuousGoldenReviewError(str(exc)) from exc

    submitted_checksum = submitted.response.get("checksum")
    if not isinstance(submitted_checksum, str) or not compare_digest(
        submitted_checksum, snapshot.checksum
    ):
        raise ContinuousGoldenReviewError(
            "Golden Set checksum changed while review was submitted; reload and review again"
        )
    return BulkReviewResult(
        golden_set_version_id=snapshot.golden_set_version_id,
        project_id=snapshot.project_id,
        checksum=snapshot.checksum,
        reviewed_case_count=len(snapshot.cases),
    )


def approve_continuously_reviewed_golden_set(
    session: Session,
    *,
    golden_set_version_id: uuid.UUID,
    displayed_checksum: str,
    reviewer_id: str,
    confirmed_immutable: bool,
    request_id: str | None,
) -> ContinuousApprovalResult:
    try:
        command = _ApprovalCommand(
            golden_set_version_id=golden_set_version_id,
            displayed_checksum=displayed_checksum,
            reviewer_id=reviewer_id,
            confirmed_immutable=confirmed_immutable,
        )
    except ValidationError as exc:
        raise _validation_error(exc) from exc

    try:
        result = approve_golden_set_version(
            session,
            golden_set_version_id=command.golden_set_version_id,
            submitted_checksum=command.displayed_checksum,
            idempotency_key=_derived_idempotency_key(
                "approve",
                golden_set_version_id=command.golden_set_version_id,
                checksum=command.displayed_checksum,
                reviewer_id=command.reviewer_id,
            ),
            actor_id=command.reviewer_id,
            request_id=request_id,
        )
    except (GoldenWorkflowError, InvalidStateTransition) as exc:
        raise ContinuousGoldenReviewError(str(exc)) from exc

    response = result.response
    return ContinuousApprovalResult(
        golden_set_version_id=uuid.UUID(str(response["id"])),
        project_id=uuid.UUID(str(response["project_id"])),
        checksum=str(response["checksum"]),
    )


__all__ = [
    "BulkReviewResult",
    "ContinuousApprovalResult",
    "ContinuousGoldenReviewError",
    "ContinuousGoldenReviewView",
    "ContinuousReviewCase",
    "approve_continuously_reviewed_golden_set",
    "bulk_review_golden_set",
    "load_continuous_golden_review_view",
]
