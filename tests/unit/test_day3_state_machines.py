import pytest

from agentproof.domain.enums import (
    CaseExecutionState as ExecutionState,
    CaseOutcome,
    TargetVersionState as VersionState,
)
from agentproof.domain.errors import InvalidStateTransition
from agentproof.domain.state_machines import (
    transition_case_execution,
    transition_target_version,
)


def test_target_version_requires_validation_before_ready() -> None:
    assert transition_target_version(VersionState.DRAFT, VersionState.VALIDATING) is VersionState.VALIDATING
    assert transition_target_version(VersionState.VALIDATING, VersionState.READY) is VersionState.READY
    with pytest.raises(InvalidStateTransition):
        transition_target_version(VersionState.DRAFT, VersionState.READY)
    with pytest.raises(InvalidStateTransition):
        transition_target_version(VersionState.READY, VersionState.DRAFT)


def test_target_validation_failure_must_return_to_draft() -> None:
    assert (
        transition_target_version(VersionState.VALIDATING, VersionState.VALIDATION_FAILED)
        is VersionState.VALIDATION_FAILED
    )
    assert (
        transition_target_version(VersionState.VALIDATION_FAILED, VersionState.DRAFT)
        is VersionState.DRAFT
    )


def test_case_execution_linear_capture_path() -> None:
    state = ExecutionState.PENDING
    for target in (
        ExecutionState.DISPATCHING,
        ExecutionState.RUNNING,
        ExecutionState.CAPTURED,
        ExecutionState.EVALUATING,
    ):
        state = transition_case_execution(state, target)
    assert (
        transition_case_execution(state, ExecutionState.TERMINAL, outcome=CaseOutcome.PASS)
        is ExecutionState.TERMINAL
    )


def test_case_terminal_requires_outcome_and_nonterminal_rejects_it() -> None:
    with pytest.raises(InvalidStateTransition):
        transition_case_execution(ExecutionState.PENDING, ExecutionState.TERMINAL)
    with pytest.raises(InvalidStateTransition):
        transition_case_execution(
            ExecutionState.PENDING,
            ExecutionState.DISPATCHING,
            outcome=CaseOutcome.CANCELLED,
        )


def test_case_execution_rejects_skipped_edges() -> None:
    with pytest.raises(InvalidStateTransition):
        transition_case_execution(ExecutionState.PENDING, ExecutionState.CAPTURED)
    with pytest.raises(InvalidStateTransition):
        transition_case_execution(ExecutionState.TERMINAL, ExecutionState.RUNNING)
