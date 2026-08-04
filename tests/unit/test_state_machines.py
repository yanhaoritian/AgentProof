from collections.abc import Callable
from enum import StrEnum

import pytest

from agentproof.domain.enums import (
    EvaluationRunState,
    GoldenSetState,
    JobState,
    ReportShareState,
    RunFailureKind,
)
from agentproof.domain.errors import InvalidStateTransition
from agentproof.domain.state_machines import (
    transition_golden_set,
    transition_job,
    transition_report_share,
    transition_run,
)


GOLDEN_SET_EDGES = {
    (GoldenSetState.DRAFT, GoldenSetState.GENERATING),
    (GoldenSetState.GENERATING, GoldenSetState.REVIEW_REQUIRED),
    (GoldenSetState.GENERATING, GoldenSetState.GENERATION_FAILED),
    (GoldenSetState.GENERATION_FAILED, GoldenSetState.DRAFT),
    (GoldenSetState.REVIEW_REQUIRED, GoldenSetState.REVIEW_REQUIRED),
    (GoldenSetState.REVIEW_REQUIRED, GoldenSetState.DRAFT),
    (GoldenSetState.REVIEW_REQUIRED, GoldenSetState.APPROVED),
    (GoldenSetState.APPROVED, GoldenSetState.SUPERSEDED),
}

RUN_FORWARD_EDGES = {
    (EvaluationRunState.CREATED, EvaluationRunState.QUEUED),
    (EvaluationRunState.QUEUED, EvaluationRunState.PREPARING),
    (EvaluationRunState.PREPARING, EvaluationRunState.RUNNING),
    (EvaluationRunState.RUNNING, EvaluationRunState.CHECKING),
    (EvaluationRunState.CHECKING, EvaluationRunState.JUDGING),
    (EvaluationRunState.JUDGING, EvaluationRunState.DIAGNOSING),
    (EvaluationRunState.DIAGNOSING, EvaluationRunState.COMPARING),
    (EvaluationRunState.DIAGNOSING, EvaluationRunState.REPORTING),
    (EvaluationRunState.COMPARING, EvaluationRunState.REPORTING),
    (EvaluationRunState.REPORTING, EvaluationRunState.COMPLETED),
    (EvaluationRunState.CREATED, EvaluationRunState.CANCELLED),
    (EvaluationRunState.QUEUED, EvaluationRunState.CANCEL_REQUESTED),
    (EvaluationRunState.PREPARING, EvaluationRunState.CANCEL_REQUESTED),
    (EvaluationRunState.RUNNING, EvaluationRunState.CANCEL_REQUESTED),
    (EvaluationRunState.CHECKING, EvaluationRunState.CANCEL_REQUESTED),
    (EvaluationRunState.JUDGING, EvaluationRunState.CANCEL_REQUESTED),
    (EvaluationRunState.CANCEL_REQUESTED, EvaluationRunState.CANCELLED),
}
RUN_FAILURE_SOURCE_STATES = {
    EvaluationRunState.QUEUED,
    EvaluationRunState.PREPARING,
    EvaluationRunState.RUNNING,
    EvaluationRunState.CHECKING,
    EvaluationRunState.JUDGING,
    EvaluationRunState.DIAGNOSING,
    EvaluationRunState.COMPARING,
    EvaluationRunState.REPORTING,
}
RUN_FAILURE_EDGES = {
    (state, EvaluationRunState.FAILED)
    for state in RUN_FAILURE_SOURCE_STATES
}
RUN_EDGES = RUN_FORWARD_EDGES | RUN_FAILURE_EDGES

JOB_EDGES = {
    (JobState.READY, JobState.LEASED),
    (JobState.LEASED, JobState.SUCCEEDED),
    (JobState.LEASED, JobState.RETRY_WAIT),
    (JobState.LEASED, JobState.DEAD),
    (JobState.RETRY_WAIT, JobState.READY),
}


def _golden_kwargs(current: GoldenSetState, target: GoldenSetState) -> dict[str, str]:
    if (current, target) == (GoldenSetState.REVIEW_REQUIRED, GoldenSetState.APPROVED):
        return {"current_checksum": "sha256:current", "submitted_checksum": "sha256:current"}
    return {}


def _run_kwargs(
    current: EvaluationRunState,
    target: EvaluationRunState,
) -> dict[str, bool]:
    if current is EvaluationRunState.DIAGNOSING:
        if target is EvaluationRunState.FAILED:
            return {"failure_kind": RunFailureKind.ORCHESTRATION}
        return {"has_baseline": target is EvaluationRunState.COMPARING}
    if (current, target) == (EvaluationRunState.REPORTING, EvaluationRunState.COMPLETED):
        return {"report_artifact_persisted": True}
    if target is EvaluationRunState.FAILED:
        return {"failure_kind": RunFailureKind.ORCHESTRATION}
    return {}


@pytest.mark.parametrize(("current", "target"), sorted(GOLDEN_SET_EDGES, key=str))
def test_every_legal_golden_set_transition(
    current: GoldenSetState,
    target: GoldenSetState,
) -> None:
    assert transition_golden_set(current, target, **_golden_kwargs(current, target)) is target


@pytest.mark.parametrize(
    ("current", "target"),
    [
        (current, target)
        for current in GoldenSetState
        for target in GoldenSetState
        if (current, target) not in GOLDEN_SET_EDGES
    ],
)
def test_every_illegal_golden_set_transition_is_rejected(
    current: GoldenSetState,
    target: GoldenSetState,
) -> None:
    with pytest.raises(InvalidStateTransition):
        transition_golden_set(current, target)


def test_golden_set_approval_requires_matching_checksum() -> None:
    with pytest.raises(InvalidStateTransition, match="requires current and submitted"):
        transition_golden_set(GoldenSetState.REVIEW_REQUIRED, GoldenSetState.APPROVED)

    with pytest.raises(InvalidStateTransition, match="does not match"):
        transition_golden_set(
            GoldenSetState.REVIEW_REQUIRED,
            GoldenSetState.APPROVED,
            current_checksum="sha256:new",
            submitted_checksum="sha256:stale",
        )


@pytest.mark.parametrize(("current", "target"), sorted(RUN_EDGES, key=str))
def test_every_legal_run_transition(
    current: EvaluationRunState,
    target: EvaluationRunState,
) -> None:
    assert transition_run(current, target, **_run_kwargs(current, target)) is target


@pytest.mark.parametrize(
    ("current", "target"),
    [
        (current, target)
        for current in EvaluationRunState
        for target in EvaluationRunState
        if (current, target) not in RUN_EDGES
    ],
)
def test_every_illegal_run_transition_is_rejected(
    current: EvaluationRunState,
    target: EvaluationRunState,
) -> None:
    with pytest.raises(InvalidStateTransition):
        transition_run(current, target, **_run_kwargs(current, target))


@pytest.mark.parametrize(
    ("target", "has_baseline"),
    [
        (EvaluationRunState.COMPARING, False),
        (EvaluationRunState.REPORTING, True),
    ],
)
def test_run_diagnosis_branch_must_match_frozen_baseline(
    target: EvaluationRunState,
    has_baseline: bool,
) -> None:
    with pytest.raises(InvalidStateTransition, match="frozen baseline"):
        transition_run(
            EvaluationRunState.DIAGNOSING,
            target,
            has_baseline=has_baseline,
        )


def test_run_cannot_complete_before_report_artifact_is_persisted() -> None:
    with pytest.raises(InvalidStateTransition, match="report artifact"):
        transition_run(EvaluationRunState.REPORTING, EvaluationRunState.COMPLETED)


@pytest.mark.parametrize("current", sorted(RUN_FAILURE_SOURCE_STATES, key=str))
@pytest.mark.parametrize("failure_kind", list(RunFailureKind))
def test_run_failed_accepts_only_explicit_unrecoverable_failure_kinds(
    current: EvaluationRunState,
    failure_kind: RunFailureKind,
) -> None:
    assert (
        transition_run(current, EvaluationRunState.FAILED, failure_kind=failure_kind)
        is EvaluationRunState.FAILED
    )


@pytest.mark.parametrize("current", sorted(RUN_FAILURE_SOURCE_STATES, key=str))
def test_run_failed_rejects_missing_or_case_level_failure_kind(
    current: EvaluationRunState,
) -> None:
    with pytest.raises(InvalidStateTransition, match="requires an unrecoverable"):
        transition_run(current, EvaluationRunState.FAILED)

    with pytest.raises(InvalidStateTransition, match="ORCHESTRATION or DATA_CONTRACT"):
        transition_run(
            current,
            EvaluationRunState.FAILED,
            failure_kind="TARGET_ERROR",
        )


@pytest.mark.parametrize(
    "current",
    [
        EvaluationRunState.CREATED,
        EvaluationRunState.CANCEL_REQUESTED,
        EvaluationRunState.COMPLETED,
        EvaluationRunState.CANCELLED,
        EvaluationRunState.FAILED,
    ],
)
def test_run_failed_is_not_available_outside_active_orchestration(
    current: EvaluationRunState,
) -> None:
    with pytest.raises(InvalidStateTransition, match="active orchestration"):
        transition_run(
            current,
            EvaluationRunState.FAILED,
            failure_kind=RunFailureKind.ORCHESTRATION,
        )


def test_failure_kind_is_rejected_on_non_failed_transition() -> None:
    with pytest.raises(InvalidStateTransition, match="only valid when entering FAILED"):
        transition_run(
            EvaluationRunState.CREATED,
            EvaluationRunState.QUEUED,
            failure_kind=RunFailureKind.DATA_CONTRACT,
        )


@pytest.mark.parametrize(("current", "target"), sorted(JOB_EDGES, key=str))
def test_every_legal_job_transition(current: JobState, target: JobState) -> None:
    assert transition_job(current, target) is target


@pytest.mark.parametrize(
    ("current", "target"),
    [
        (current, target)
        for current in JobState
        for target in JobState
        if (current, target) not in JOB_EDGES
    ],
)
def test_every_illegal_job_transition_is_rejected(
    current: JobState,
    target: JobState,
) -> None:
    with pytest.raises(InvalidStateTransition):
        transition_job(current, target)


@pytest.mark.parametrize(
    ("transition", "current", "target"),
    [
        (transition_golden_set, "UNKNOWN", GoldenSetState.DRAFT),
        (transition_run, EvaluationRunState.CREATED, "UNKNOWN"),
        (transition_job, "UNKNOWN", JobState.READY),
    ],
)
def test_unknown_state_values_are_reported_as_invalid_transitions(
    transition: Callable[..., StrEnum],
    current: StrEnum | str,
    target: StrEnum | str,
) -> None:
    with pytest.raises(InvalidStateTransition, match="unknown state value"):
        transition(current, target)


def test_transition_functions_accept_persisted_string_values() -> None:
    assert transition_golden_set("DRAFT", "GENERATING") is GoldenSetState.GENERATING
    assert transition_run("CREATED", "QUEUED") is EvaluationRunState.QUEUED
    assert transition_job("READY", "LEASED") is JobState.LEASED


def test_report_share_revocation_uses_one_way_explicit_state_machine() -> None:
    assert (
        transition_report_share(ReportShareState.ACTIVE, ReportShareState.REVOKED)
        is ReportShareState.REVOKED
    )
    with pytest.raises(InvalidStateTransition):
        transition_report_share(ReportShareState.REVOKED, ReportShareState.ACTIVE)
    with pytest.raises(InvalidStateTransition):
        transition_report_share(ReportShareState.REVOKED, ReportShareState.REVOKED)
