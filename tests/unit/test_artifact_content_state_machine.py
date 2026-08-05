import pytest

from agentproof.domain.enums import ArtifactContentState
from agentproof.domain.errors import InvalidStateTransition
from agentproof.domain.state_machines import transition_artifact_content


def test_artifact_content_has_one_legal_deletion_edge() -> None:
    assert (
        transition_artifact_content(
            ArtifactContentState.LIVE,
            ArtifactContentState.DELETED,
        )
        is ArtifactContentState.DELETED
    )


@pytest.mark.parametrize(
    ("current", "target"),
    [
        (current, target)
        for current in ArtifactContentState
        for target in ArtifactContentState
        if (current, target)
        != (ArtifactContentState.LIVE, ArtifactContentState.DELETED)
    ],
)
def test_artifact_content_rejects_self_transitions_and_resurrection(
    current: ArtifactContentState,
    target: ArtifactContentState,
) -> None:
    with pytest.raises(InvalidStateTransition):
        transition_artifact_content(current, target)


def test_artifact_content_transition_accepts_persisted_string_values() -> None:
    assert transition_artifact_content("LIVE", "DELETED") is ArtifactContentState.DELETED


@pytest.mark.parametrize(
    ("current", "target"),
    [
        ("UNKNOWN", ArtifactContentState.DELETED),
        (ArtifactContentState.LIVE, "UNKNOWN"),
    ],
)
def test_artifact_content_rejects_unknown_state_values(
    current: ArtifactContentState | str,
    target: ArtifactContentState | str,
) -> None:
    with pytest.raises(InvalidStateTransition, match="unknown state value"):
        transition_artifact_content(current, target)
