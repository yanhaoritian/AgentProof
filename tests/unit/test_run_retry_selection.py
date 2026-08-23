from __future__ import annotations

import uuid
from types import SimpleNamespace

import pytest

from agentproof.application import day5_processors
from agentproof.application.create_run import (
    RunNotFoundError,
    load_retryable_case_stable_keys,
    retry_failed_run,
)
from agentproof.services.aggregation import (
    AutomaticFailureBasis,
    GateCaseFact,
    HumanEffectiveVerdict,
)
from agentproof.services.comparison import EvaluationOutcome


def test_retry_missing_source_uses_dedicated_not_found_error() -> None:
    session = SimpleNamespace(scalar=lambda _statement: None)

    with pytest.raises(RunNotFoundError, match="^run not found$"):
        retry_failed_run(
            session,
            run_id=uuid.uuid4(),
            idempotency_key="missing-source-run",
            actor_id="unit-test",
            request_id=None,
        )


def test_retry_selection_uses_frozen_human_effective_verdicts(monkeypatch) -> None:
    facts = (
        GateCaseFact(
            stable_key="auto-fail-human-pass",
            severity="HIGH",
            automatic_outcome=EvaluationOutcome.FAIL,
            automatic_failure_basis=AutomaticFailureBasis.RULE,
            human_effective_verdict=HumanEffectiveVerdict.PASS,
        ),
        GateCaseFact(
            stable_key="auto-pass-human-fail",
            severity="HIGH",
            automatic_outcome=EvaluationOutcome.PASS,
            human_effective_verdict=HumanEffectiveVerdict.FAIL,
        ),
        GateCaseFact(
            stable_key="human-uncertain",
            severity="MEDIUM",
            automatic_outcome=EvaluationOutcome.PASS,
            human_effective_verdict=HumanEffectiveVerdict.INCONCLUSIVE,
        ),
        GateCaseFact(
            stable_key="target-error",
            severity="LOW",
            automatic_outcome=EvaluationOutcome.TARGET_ERROR,
        ),
    )
    monkeypatch.setattr(
        day5_processors,
        "load_frozen_gate_case_facts",
        lambda _session, _source: facts,
    )
    monkeypatch.setattr(
        day5_processors,
        "load_frozen_gate_judge_reliability",
        lambda _source: True,
    )

    selected = load_retryable_case_stable_keys(
        SimpleNamespace(),
        SimpleNamespace(id="source-run"),
    )

    assert selected == {
        "auto-pass-human-fail",
        "human-uncertain",
        "target-error",
    }
    assert "auto-fail-human-pass" not in selected
