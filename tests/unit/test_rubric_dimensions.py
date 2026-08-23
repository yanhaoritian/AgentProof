"""RubricVersion.config must declare dimensions for Day 5 report rendering."""

from __future__ import annotations

import pytest

from agentproof.domain.rubric_config import (
    build_rubric_config,
    resolve_rubric_dimensions,
)


def test_build_rubric_config_includes_unique_dimensions_from_criteria() -> None:
    criteria = [
        {
            "criterion_id": "task_completion",
            "name": "任务与约束理解",
            "capability_ids": ["CAP-TASK-UNDERSTANDING"],
            "kind": "semantic",
            "severity": "HIGH",
            "threshold": 3,
        },
        {
            "criterion_id": "evidence_grounding",
            "name": "证据约束回答",
            "capability_ids": ["CAP-RAG-GROUNDING"],
            "kind": "hard_rule",
            "severity": "CRITICAL",
            "threshold": 4,
            "dimension_id": "groundedness",
        },
        {
            "criterion_id": "another_grounding_check",
            "name": "另一条证据规则",
            "capability_ids": ["CAP-RAG-GROUNDING"],
            "kind": "hard_rule",
            "severity": "HIGH",
            "threshold": 4,
            "dimension_id": "groundedness",
        },
    ]

    config = build_rubric_config(criteria)

    assert config["schema_version"] == "agentproof.rubric.v1"
    assert len(config["criteria"]) == 3
    assert config["criteria"][0]["dimension_id"] == "task_completion"
    assert config["criteria"][1]["dimension_id"] == "groundedness"
    assert config["criteria"][2]["dimension_id"] == "groundedness"
    assert config["dimensions"] == [
        {
            "dimension_id": "task_completion",
            "name": "任务与约束理解",
            "weight": 1,
            "threshold": 3,
            "scale": "0-4",
        },
        {
            "dimension_id": "groundedness",
            "name": "证据约束回答",
            "weight": 1,
            "threshold": 4,
            "scale": "0-4",
        },
    ]


def test_resolve_rubric_dimensions_derives_from_criteria_when_missing() -> None:
    """Existing frozen Rubrics without dimensions must still render reports."""

    config = {
        "schema_version": "agentproof.rubric.v1",
        "criteria": [
            {
                "criterion_id": "refusal_boundary",
                "name": "证据不足时拒答",
                "threshold": 4,
            }
        ],
    }

    dimensions = resolve_rubric_dimensions(config)

    assert dimensions == {"refusal_boundary": "证据不足时拒答"}


def test_resolve_rubric_dimensions_rejects_empty_declared_list() -> None:
    with pytest.raises(ValueError, match="dimensions"):
        resolve_rubric_dimensions(
            {"schema_version": "agentproof.rubric.v1", "dimensions": [], "criteria": []}
        )
