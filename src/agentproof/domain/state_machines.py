"""Explicit, side-effect-free state transitions for Day 1 entities.

Application and persistence code must call these functions before issuing a
conditional database update. The functions return the validated target state;
they never mutate an entity themselves.
"""

from collections.abc import Mapping
from enum import StrEnum
from hmac import compare_digest
from typing import TypeVar

from agentproof.domain.enums import (
    ArtifactContentState,
    CaseExecutionState,
    CaseOutcome,
    EvaluationRunState,
    GoldenSetState,
    GuidedHttpRunStatus,
    JobState,
    ReportShareState,
    RunFailureKind,
    SourceAuditState,
    SpecVersionState,
    TargetVersionState,
    TestCaseReviewState,
)
from agentproof.domain.errors import InvalidStateTransition

StateT = TypeVar("StateT", bound=StrEnum)


_SOURCE_AUDIT_TRANSITIONS = {
    SourceAuditState.QUEUED: frozenset({SourceAuditState.READING, SourceAuditState.REPORTING, SourceAuditState.CANCELLED, SourceAuditState.FAILED}),
    SourceAuditState.READING: frozenset({SourceAuditState.REVIEWING, SourceAuditState.REPORTING, SourceAuditState.CANCELLED, SourceAuditState.FAILED}),
    SourceAuditState.REVIEWING: frozenset({SourceAuditState.REPORTING, SourceAuditState.CANCELLED, SourceAuditState.FAILED}),
    SourceAuditState.REPORTING: frozenset({SourceAuditState.COMPLETED, SourceAuditState.CANCELLED, SourceAuditState.FAILED}),
    SourceAuditState.COMPLETED: frozenset(),
    SourceAuditState.CANCELLED: frozenset(),
    SourceAuditState.FAILED: frozenset(),
}


def transition_source_audit(
    current_state: SourceAuditState | str,
    target_state: SourceAuditState | str,
    *,
    report_artifact_persisted: bool = False,
) -> SourceAuditState:
    current = _coerce_state(current_state, SourceAuditState, machine="source_audit", other_state=target_state, is_current=True)
    target = _coerce_state(target_state, SourceAuditState, machine="source_audit", other_state=current, is_current=False)
    _validated_edge("source_audit", current, target, _SOURCE_AUDIT_TRANSITIONS)
    if target is SourceAuditState.COMPLETED and not report_artifact_persisted:
        raise InvalidStateTransition("source_audit", current, target, reason="report artifact and SHA-256 must be persisted before completion")
    return target


_GOLDEN_SET_TRANSITIONS: Mapping[GoldenSetState, frozenset[GoldenSetState]] = {
    GoldenSetState.DRAFT: frozenset({GoldenSetState.GENERATING}),
    GoldenSetState.GENERATING: frozenset(
        {GoldenSetState.REVIEW_REQUIRED, GoldenSetState.GENERATION_FAILED}
    ),
    GoldenSetState.GENERATION_FAILED: frozenset({GoldenSetState.DRAFT}),
    GoldenSetState.REVIEW_REQUIRED: frozenset(
        {
            GoldenSetState.REVIEW_REQUIRED,
            GoldenSetState.DRAFT,
            GoldenSetState.APPROVED,
        }
    ),
    GoldenSetState.APPROVED: frozenset({GoldenSetState.SUPERSEDED}),
    GoldenSetState.SUPERSEDED: frozenset(),
}

_SPEC_VERSION_TRANSITIONS: Mapping[SpecVersionState, frozenset[SpecVersionState]] = {
    SpecVersionState.DRAFT: frozenset({SpecVersionState.NORMALIZING}),
    SpecVersionState.NORMALIZING: frozenset(
        {SpecVersionState.REVIEW_REQUIRED, SpecVersionState.NORMALIZATION_FAILED}
    ),
    SpecVersionState.NORMALIZATION_FAILED: frozenset({SpecVersionState.DRAFT}),
    SpecVersionState.REVIEW_REQUIRED: frozenset(
        {SpecVersionState.REVIEW_REQUIRED, SpecVersionState.CONFIRMED}
    ),
    SpecVersionState.CONFIRMED: frozenset({SpecVersionState.SUPERSEDED}),
    SpecVersionState.SUPERSEDED: frozenset(),
}

_CASE_REVIEW_TRANSITIONS: Mapping[TestCaseReviewState, frozenset[TestCaseReviewState]] = {
    TestCaseReviewState.DRAFT: frozenset(
        {TestCaseReviewState.DRAFT, TestCaseReviewState.REVIEWED, TestCaseReviewState.REJECTED}
    ),
    TestCaseReviewState.REVIEWED: frozenset(
        {TestCaseReviewState.REVIEWED, TestCaseReviewState.DRAFT}
    ),
    TestCaseReviewState.REJECTED: frozenset(
        {TestCaseReviewState.REJECTED, TestCaseReviewState.DRAFT}
    ),
}

_TARGET_VERSION_TRANSITIONS: Mapping[TargetVersionState, frozenset[TargetVersionState]] = {
    TargetVersionState.DRAFT: frozenset({TargetVersionState.VALIDATING}),
    TargetVersionState.VALIDATING: frozenset(
        {TargetVersionState.READY, TargetVersionState.VALIDATION_FAILED}
    ),
    TargetVersionState.VALIDATION_FAILED: frozenset({TargetVersionState.DRAFT}),
    TargetVersionState.READY: frozenset(),
}

_GUIDED_HTTP_RUN_TRANSITIONS: Mapping[
    GuidedHttpRunStatus, frozenset[GuidedHttpRunStatus]
] = {
    GuidedHttpRunStatus.VALIDATING: frozenset(
        {GuidedHttpRunStatus.QUEUED, GuidedHttpRunStatus.FAILED}
    ),
    GuidedHttpRunStatus.QUEUED: frozenset(
        {GuidedHttpRunStatus.RUN_CREATED, GuidedHttpRunStatus.FAILED}
    ),
    GuidedHttpRunStatus.RUN_CREATED: frozenset(),
    GuidedHttpRunStatus.FAILED: frozenset(),
}

_CASE_EXECUTION_TRANSITIONS: Mapping[CaseExecutionState, frozenset[CaseExecutionState]] = {
    CaseExecutionState.PENDING: frozenset(
        {CaseExecutionState.DISPATCHING, CaseExecutionState.TERMINAL}
    ),
    CaseExecutionState.DISPATCHING: frozenset(
        {CaseExecutionState.RUNNING, CaseExecutionState.TERMINAL}
    ),
    CaseExecutionState.RUNNING: frozenset(
        {CaseExecutionState.CAPTURED, CaseExecutionState.TERMINAL}
    ),
    CaseExecutionState.CAPTURED: frozenset(
        {CaseExecutionState.EVALUATING, CaseExecutionState.TERMINAL}
    ),
    CaseExecutionState.EVALUATING: frozenset({CaseExecutionState.TERMINAL}),
    CaseExecutionState.TERMINAL: frozenset(),
}

_RUN_FORWARD_TRANSITIONS: Mapping[EvaluationRunState, frozenset[EvaluationRunState]] = {
    EvaluationRunState.CREATED: frozenset(
        {EvaluationRunState.QUEUED, EvaluationRunState.CANCELLED}
    ),
    EvaluationRunState.QUEUED: frozenset(
        {EvaluationRunState.PREPARING, EvaluationRunState.CANCEL_REQUESTED}
    ),
    EvaluationRunState.PREPARING: frozenset(
        {EvaluationRunState.RUNNING, EvaluationRunState.CANCEL_REQUESTED}
    ),
    EvaluationRunState.RUNNING: frozenset(
        {EvaluationRunState.CHECKING, EvaluationRunState.CANCEL_REQUESTED}
    ),
    EvaluationRunState.CHECKING: frozenset(
        {EvaluationRunState.JUDGING, EvaluationRunState.CANCEL_REQUESTED}
    ),
    EvaluationRunState.JUDGING: frozenset(
        {EvaluationRunState.DIAGNOSING, EvaluationRunState.CANCEL_REQUESTED}
    ),
    EvaluationRunState.DIAGNOSING: frozenset(
        {EvaluationRunState.COMPARING, EvaluationRunState.REPORTING}
    ),
    EvaluationRunState.COMPARING: frozenset({EvaluationRunState.REPORTING}),
    EvaluationRunState.REPORTING: frozenset({EvaluationRunState.COMPLETED}),
    EvaluationRunState.CANCEL_REQUESTED: frozenset({EvaluationRunState.CANCELLED}),
    EvaluationRunState.COMPLETED: frozenset(),
    EvaluationRunState.CANCELLED: frozenset(),
    EvaluationRunState.FAILED: frozenset(),
}

_RUN_FAILURE_SOURCE_STATES = frozenset(
    {
        EvaluationRunState.QUEUED,
        EvaluationRunState.PREPARING,
        EvaluationRunState.RUNNING,
        EvaluationRunState.CHECKING,
        EvaluationRunState.JUDGING,
        EvaluationRunState.DIAGNOSING,
        EvaluationRunState.COMPARING,
        EvaluationRunState.REPORTING,
    }
)

_JOB_TRANSITIONS: Mapping[JobState, frozenset[JobState]] = {
    JobState.READY: frozenset({JobState.LEASED}),
    JobState.LEASED: frozenset(
        {JobState.SUCCEEDED, JobState.RETRY_WAIT, JobState.DEAD}
    ),
    JobState.RETRY_WAIT: frozenset({JobState.READY}),
    JobState.SUCCEEDED: frozenset(),
    JobState.DEAD: frozenset(),
}

_ARTIFACT_CONTENT_TRANSITIONS: Mapping[
    ArtifactContentState, frozenset[ArtifactContentState]
] = {
    ArtifactContentState.LIVE: frozenset({ArtifactContentState.DELETED}),
    ArtifactContentState.DELETED: frozenset(),
}

_REPORT_SHARE_TRANSITIONS: Mapping[
    ReportShareState, frozenset[ReportShareState]
] = {
    ReportShareState.ACTIVE: frozenset({ReportShareState.REVOKED}),
    ReportShareState.REVOKED: frozenset(),
}


def _coerce_state(
    state: StateT | str,
    enum_type: type[StateT],
    *,
    machine: str,
    other_state: object,
    is_current: bool,
) -> StateT:
    try:
        return state if isinstance(state, enum_type) else enum_type(state)
    except (TypeError, ValueError) as exc:
        current = state if is_current else other_state
        target = other_state if is_current else state
        raise InvalidStateTransition(
            machine,
            current,
            target,
            reason="unknown state value",
        ) from exc


def _validated_edge(
    machine: str,
    current: StateT,
    target: StateT,
    transitions: Mapping[StateT, frozenset[StateT]],
) -> StateT:
    if target not in transitions[current]:
        raise InvalidStateTransition(machine, current, target)
    return target


def transition_golden_set(
    current_state: GoldenSetState | str,
    target_state: GoldenSetState | str,
    *,
    current_checksum: str | None = None,
    submitted_checksum: str | None = None,
) -> GoldenSetState:
    """Validate a Golden Set transition, including checksum-bound approval.

    Approval is deliberately impossible without both checksums. This prevents a
    stale review from approving content that changed after it was displayed.
    """

    current = _coerce_state(
        current_state,
        GoldenSetState,
        machine="golden_set",
        other_state=target_state,
        is_current=True,
    )
    target = _coerce_state(
        target_state,
        GoldenSetState,
        machine="golden_set",
        other_state=current,
        is_current=False,
    )
    _validated_edge("golden_set", current, target, _GOLDEN_SET_TRANSITIONS)

    if target is GoldenSetState.APPROVED:
        if not current_checksum or not submitted_checksum:
            raise InvalidStateTransition(
                "golden_set",
                current,
                target,
                reason="approval requires current and submitted checksums",
            )
        if not compare_digest(current_checksum, submitted_checksum):
            raise InvalidStateTransition(
                "golden_set",
                current,
                target,
                reason="approval checksum does not match current content",
            )

    return target


def transition_spec_version(
    current_state: SpecVersionState | str,
    target_state: SpecVersionState | str,
    *,
    current_checksum: str | None = None,
    submitted_checksum: str | None = None,
) -> SpecVersionState:
    """Validate Spec normalization, review and checksum-bound confirmation."""

    current = _coerce_state(
        current_state,
        SpecVersionState,
        machine="spec_version",
        other_state=target_state,
        is_current=True,
    )
    target = _coerce_state(
        target_state,
        SpecVersionState,
        machine="spec_version",
        other_state=current,
        is_current=False,
    )
    _validated_edge("spec_version", current, target, _SPEC_VERSION_TRANSITIONS)
    if target is SpecVersionState.CONFIRMED:
        if not current_checksum or not submitted_checksum:
            raise InvalidStateTransition(
                "spec_version",
                current,
                target,
                reason="confirmation requires current and submitted checksums",
            )
        if not compare_digest(current_checksum, submitted_checksum):
            raise InvalidStateTransition(
                "spec_version",
                current,
                target,
                reason="confirmation checksum does not match current content",
            )
    return target


def transition_case_review(
    current_state: TestCaseReviewState | str,
    target_state: TestCaseReviewState | str,
) -> TestCaseReviewState:
    current = _coerce_state(
        current_state,
        TestCaseReviewState,
        machine="test_case_review",
        other_state=target_state,
        is_current=True,
    )
    target = _coerce_state(
        target_state,
        TestCaseReviewState,
        machine="test_case_review",
        other_state=current,
        is_current=False,
    )
    return _validated_edge("test_case_review", current, target, _CASE_REVIEW_TRANSITIONS)


def transition_target_version(
    current_state: TargetVersionState | str,
    target_state: TargetVersionState | str,
) -> TargetVersionState:
    current = _coerce_state(
        current_state,
        TargetVersionState,
        machine="target_version",
        other_state=target_state,
        is_current=True,
    )
    target = _coerce_state(
        target_state,
        TargetVersionState,
        machine="target_version",
        other_state=current,
        is_current=False,
    )
    return _validated_edge("target_version", current, target, _TARGET_VERSION_TRANSITIONS)


def transition_guided_http_run(
    current_state: GuidedHttpRunStatus | str,
    target_state: GuidedHttpRunStatus | str,
) -> GuidedHttpRunStatus:
    """Validate the persistent guided HTTP Run orchestration receipt."""

    current = _coerce_state(
        current_state,
        GuidedHttpRunStatus,
        machine="guided_http_run",
        other_state=target_state,
        is_current=True,
    )
    target = _coerce_state(
        target_state,
        GuidedHttpRunStatus,
        machine="guided_http_run",
        other_state=current,
        is_current=False,
    )
    return _validated_edge(
        "guided_http_run",
        current,
        target,
        _GUIDED_HTTP_RUN_TRANSITIONS,
    )


def transition_case_execution(
    current_state: CaseExecutionState | str,
    target_state: CaseExecutionState | str,
    *,
    outcome: CaseOutcome | str | None = None,
) -> CaseExecutionState:
    current = _coerce_state(
        current_state,
        CaseExecutionState,
        machine="case_execution",
        other_state=target_state,
        is_current=True,
    )
    target = _coerce_state(
        target_state,
        CaseExecutionState,
        machine="case_execution",
        other_state=current,
        is_current=False,
    )
    _validated_edge("case_execution", current, target, _CASE_EXECUTION_TRANSITIONS)
    if target is CaseExecutionState.TERMINAL:
        if outcome is None:
            raise InvalidStateTransition(
                "case_execution", current, target, reason="TERMINAL requires a business outcome"
            )
        try:
            CaseOutcome(outcome)
        except (TypeError, ValueError) as exc:
            raise InvalidStateTransition(
                "case_execution", current, target, reason="unknown business outcome"
            ) from exc
    elif outcome is not None:
        raise InvalidStateTransition(
            "case_execution", current, target, reason="outcome is only assigned at TERMINAL"
        )
    return target


def transition_run(
    current_state: EvaluationRunState | str,
    target_state: EvaluationRunState | str,
    *,
    has_baseline: bool | None = None,
    report_artifact_persisted: bool = False,
    failure_kind: RunFailureKind | str | None = None,
) -> EvaluationRunState:
    """Validate an Evaluation Run transition and its contract guards.

    Active orchestration states may enter ``FAILED`` only with an explicit
    unrecoverable orchestration/data-contract category. Ordinary Case outcomes,
    a merely created Run, and cooperative cancellation must never use that edge.
    """

    current = _coerce_state(
        current_state,
        EvaluationRunState,
        machine="evaluation_run",
        other_state=target_state,
        is_current=True,
    )
    target = _coerce_state(
        target_state,
        EvaluationRunState,
        machine="evaluation_run",
        other_state=current,
        is_current=False,
    )

    if target is EvaluationRunState.FAILED:
        if current not in _RUN_FAILURE_SOURCE_STATES:
            raise InvalidStateTransition(
                "evaluation_run",
                current,
                target,
                reason="FAILED is only available from active orchestration states",
            )
        if failure_kind is None:
            raise InvalidStateTransition(
                "evaluation_run",
                current,
                target,
                reason="FAILED requires an unrecoverable failure_kind",
            )
        try:
            RunFailureKind(failure_kind)
        except (TypeError, ValueError) as exc:
            raise InvalidStateTransition(
                "evaluation_run",
                current,
                target,
                reason="failure_kind must be ORCHESTRATION or DATA_CONTRACT",
            ) from exc
        return target

    if failure_kind is not None:
        raise InvalidStateTransition(
            "evaluation_run",
            current,
            target,
            reason="failure_kind is only valid when entering FAILED",
        )

    _validated_edge("evaluation_run", current, target, _RUN_FORWARD_TRANSITIONS)

    if current is EvaluationRunState.DIAGNOSING:
        if has_baseline is None:
            raise InvalidStateTransition(
                "evaluation_run",
                current,
                target,
                reason="diagnosis exit requires the frozen baseline presence",
            )
        expected_target = (
            EvaluationRunState.COMPARING if has_baseline else EvaluationRunState.REPORTING
        )
        if target is not expected_target:
            raise InvalidStateTransition(
                "evaluation_run",
                current,
                target,
                reason="target conflicts with the frozen baseline presence",
            )

    if (
        current is EvaluationRunState.REPORTING
        and target is EvaluationRunState.COMPLETED
        and not report_artifact_persisted
    ):
        raise InvalidStateTransition(
            "evaluation_run",
            current,
            target,
            reason="report artifact and SHA-256 must be persisted before completion",
        )

    return target


def transition_job(
    current_state: JobState | str,
    target_state: JobState | str,
) -> JobState:
    """Validate a PostgreSQL lease-queue Job transition."""

    current = _coerce_state(
        current_state,
        JobState,
        machine="job",
        other_state=target_state,
        is_current=True,
    )
    target = _coerce_state(
        target_state,
        JobState,
        machine="job",
        other_state=current,
        is_current=False,
    )
    return _validated_edge("job", current, target, _JOB_TRANSITIONS)


def transition_artifact_content(
    current_state: ArtifactContentState | str,
    target_state: ArtifactContentState | str,
) -> ArtifactContentState:
    """Validate the one-way lifecycle of immutable Artifact content."""

    current = _coerce_state(
        current_state,
        ArtifactContentState,
        machine="artifact_content",
        other_state=target_state,
        is_current=True,
    )
    target = _coerce_state(
        target_state,
        ArtifactContentState,
        machine="artifact_content",
        other_state=current,
        is_current=False,
    )
    return _validated_edge(
        "artifact_content",
        current,
        target,
        _ARTIFACT_CONTENT_TRANSITIONS,
    )


def transition_report_share(
    current_state: ReportShareState | str,
    target_state: ReportShareState | str,
) -> ReportShareState:
    """Validate the only mutable ReportShare lifecycle edge."""

    current = _coerce_state(
        current_state,
        ReportShareState,
        machine="report_share",
        other_state=target_state,
        is_current=True,
    )
    target = _coerce_state(
        target_state,
        ReportShareState,
        machine="report_share",
        other_state=current,
        is_current=False,
    )
    return _validated_edge("report_share", current, target, _REPORT_SHARE_TRANSITIONS)
