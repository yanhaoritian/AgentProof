from __future__ import annotations

from types import SimpleNamespace
import uuid

import pytest

from agentproof.application.day5_processors import (
    _group_latest_reviews_by_operator,
    _human_consensus,
)
from agentproof.services.aggregation import HumanEffectiveVerdict


def _execution(outcome: str) -> SimpleNamespace:
    return SimpleNamespace(outcome=outcome)


def _review(decision: str) -> SimpleNamespace:
    return SimpleNamespace(decision=decision)


@pytest.mark.parametrize("reverse", [False, True])
def test_opposite_human_labels_are_unresolved_regardless_of_write_order(
    reverse: bool,
) -> None:
    reviews = [_review("AGREE"), _review("OVERRIDE_PASS")]
    if reverse:
        reviews.reverse()

    assert (
        _human_consensus(_execution("FAIL"), reviews)
        is HumanEffectiveVerdict.INCONCLUSIVE
    )


def test_consistent_human_labels_form_a_binary_consensus() -> None:
    assert (
        _human_consensus(
            _execution("FAIL"),
            [_review("AGREE"), _review("OVERRIDE_FAIL")],
        )
        is HumanEffectiveVerdict.FAIL
    )


def test_any_uncertain_label_keeps_human_consensus_unresolved() -> None:
    assert (
        _human_consensus(
            _execution("PASS"),
            [_review("AGREE"), _review("UNCERTAIN")],
        )
        is HumanEffectiveVerdict.INCONCLUSIVE
    )


def test_only_latest_round_per_operator_enters_consensus() -> None:
    execution_id = uuid.uuid4()
    rows = [
        SimpleNamespace(
            case_execution_id=execution_id,
            operator_id="reviewer-a",
            decision="OVERRIDE_PASS",
        ),
        SimpleNamespace(
            case_execution_id=execution_id,
            operator_id="reviewer-b",
            decision="AGREE",
        ),
        SimpleNamespace(
            case_execution_id=execution_id,
            operator_id="reviewer-a",
            decision="OVERRIDE_FAIL",
        ),
    ]

    latest = _group_latest_reviews_by_operator(rows)

    assert [row.operator_id for row in latest[execution_id]] == [
        "reviewer-a",
        "reviewer-b",
    ]
    assert (
        _human_consensus(_execution("FAIL"), latest[execution_id])
        is HumanEffectiveVerdict.FAIL
    )
