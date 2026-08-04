import itertools

import pytest

from agentproof.domain.enums import SpecVersionState
from agentproof.domain.errors import InvalidStateTransition
from agentproof.domain.state_machines import transition_spec_version


LEGAL = {
    (SpecVersionState.DRAFT, SpecVersionState.NORMALIZING),
    (SpecVersionState.NORMALIZING, SpecVersionState.REVIEW_REQUIRED),
    (SpecVersionState.NORMALIZING, SpecVersionState.NORMALIZATION_FAILED),
    (SpecVersionState.NORMALIZATION_FAILED, SpecVersionState.DRAFT),
    (SpecVersionState.REVIEW_REQUIRED, SpecVersionState.REVIEW_REQUIRED),
    (SpecVersionState.REVIEW_REQUIRED, SpecVersionState.CONFIRMED),
    (SpecVersionState.CONFIRMED, SpecVersionState.SUPERSEDED),
}


@pytest.mark.parametrize("current,target", itertools.product(SpecVersionState, repeat=2))
def test_spec_state_edges(current: SpecVersionState, target: SpecVersionState) -> None:
    kwargs = {}
    if target is SpecVersionState.CONFIRMED:
        kwargs = {"current_checksum": "abc", "submitted_checksum": "abc"}
    if (current, target) in LEGAL:
        assert transition_spec_version(current, target, **kwargs) is target
    else:
        with pytest.raises(InvalidStateTransition):
            transition_spec_version(current, target, **kwargs)


def test_spec_confirmation_rejects_stale_checksum() -> None:
    with pytest.raises(InvalidStateTransition, match="checksum"):
        transition_spec_version(
            SpecVersionState.REVIEW_REQUIRED,
            SpecVersionState.CONFIRMED,
            current_checksum="new",
            submitted_checksum="old",
        )
