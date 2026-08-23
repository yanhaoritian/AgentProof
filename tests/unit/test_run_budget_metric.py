from __future__ import annotations

from types import SimpleNamespace

import pytest
from pydantic import ValidationError

from agentproof.api.schemas.runs import RunLimits
from agentproof.application.guided_http_run import GuidedRunLimits
from agentproof.application.runner_processor import (
    RunnerContractError,
    _budget_summary,
    _budget_usage_units,
    _frozen_run_budget,
)


def test_general_api_and_legacy_runs_default_to_cost_units() -> None:
    assert RunLimits().budget_metric == "cost_units"
    assert _frozen_run_budget(
        SimpleNamespace(limits={"budget_units": 25})
    ) == ("cost_units", 25)


def test_guided_runs_default_to_canonical_total_tokens() -> None:
    guided = GuidedRunLimits(budget_units=25)

    assert guided.budget_metric == "total_tokens"
    assert RunLimits.model_validate(guided.model_dump()).budget_metric == (
        "total_tokens"
    )


def test_budget_metric_is_allowlisted_and_frozen() -> None:
    assert RunLimits(budget_metric="total_tokens").budget_metric == "total_tokens"
    with pytest.raises(ValidationError):
        RunLimits(budget_metric="requests")
    with pytest.raises(RunnerContractError, match="budget metric"):
        _frozen_run_budget(
            SimpleNamespace(
                limits={"budget_units": 25, "budget_metric": "requests"}
            )
        )


def test_budget_usage_requires_complete_selected_telemetry() -> None:
    usage = {"input_tokens": 7, "output_tokens": 3}

    assert _budget_usage_units(usage, "total_tokens") == 10
    assert _budget_usage_units(usage, "cost_units") is None
    assert _budget_usage_units({**usage, "cost_units": 2}, "cost_units") == 2
    assert _budget_usage_units(
        {"input_tokens": 7, "output_tokens": None},
        "total_tokens",
    ) is None


def test_budget_summary_discloses_metric_and_fails_closed_on_unknowns() -> None:
    measured = _budget_summary(
        metric="total_tokens",
        limit_units=10,
        consumed_units=10,
        unknown_observations=0,
    )
    assert measured == {
        "metric": "total_tokens",
        "status": "MEASURED",
        "limit_units": 10,
        "consumed_units": 10,
        "known_consumed_units": 10,
        "remaining_units": 0,
        "unknown_observations": 0,
        "exhausted": True,
    }

    unknown = _budget_summary(
        metric="cost_units",
        limit_units=10,
        consumed_units=2,
        unknown_observations=1,
    )
    assert unknown["metric"] == "cost_units"
    assert unknown["status"] == "NOT_MEASURED"
    assert unknown["consumed_units"] is None
    assert unknown["remaining_units"] is None
    assert unknown["exhausted"] is None
