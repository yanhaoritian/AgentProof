import itertools

import pytest

from agentproof.domain.enums import TestCaseReviewState as CaseReviewState
from agentproof.domain.errors import InvalidStateTransition
from agentproof.domain.state_machines import transition_case_review


LEGAL = {
    (CaseReviewState.DRAFT, CaseReviewState.DRAFT),
    (CaseReviewState.DRAFT, CaseReviewState.REVIEWED),
    (CaseReviewState.DRAFT, CaseReviewState.REJECTED),
    (CaseReviewState.REVIEWED, CaseReviewState.REVIEWED),
    (CaseReviewState.REVIEWED, CaseReviewState.DRAFT),
    (CaseReviewState.REJECTED, CaseReviewState.REJECTED),
    (CaseReviewState.REJECTED, CaseReviewState.DRAFT),
}


@pytest.mark.parametrize("current,target", itertools.product(CaseReviewState, repeat=2))
def test_case_review_edges(current: CaseReviewState, target: CaseReviewState) -> None:
    if (current, target) in LEGAL:
        assert transition_case_review(current, target) is target
    else:
        with pytest.raises(InvalidStateTransition):
            transition_case_review(current, target)
