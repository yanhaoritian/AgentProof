"""Helpers for RubricVersion.config dimensions used by Day 5 reports."""

from __future__ import annotations

from typing import Any, Mapping


def _as_criteria(raw: Any) -> list[dict[str, Any]]:
    if not isinstance(raw, list):
        return []
    return [item for item in raw if isinstance(item, Mapping)]


def _dimension_id_for_criterion(item: Mapping[str, Any]) -> str | None:
    explicit = item.get("dimension_id")
    if isinstance(explicit, str) and explicit.strip():
        return explicit.strip()
    criterion_id = item.get("criterion_id")
    if isinstance(criterion_id, str) and criterion_id.strip():
        return criterion_id.strip()
    return None


def _dimension_entry(item: Mapping[str, Any], dimension_id: str) -> dict[str, Any]:
    name = item.get("name")
    threshold = item.get("threshold")
    return {
        "dimension_id": dimension_id,
        "name": name.strip() if isinstance(name, str) and name.strip() else dimension_id,
        "weight": 1,
        "threshold": threshold if isinstance(threshold, int) and 0 <= threshold <= 4 else 4,
        "scale": "0-4",
    }


def dimensions_from_criteria(criteria: list[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """Derive unique report dimensions from rubric criteria."""

    dimensions: list[dict[str, Any]] = []
    seen: set[str] = set()
    for item in criteria:
        dimension_id = _dimension_id_for_criterion(item)
        if dimension_id is None or dimension_id in seen:
            continue
        seen.add(dimension_id)
        dimensions.append(_dimension_entry(item, dimension_id))
    return dimensions


def annotate_criteria_dimensions(
    criteria: list[Mapping[str, Any]],
) -> list[dict[str, Any]]:
    """Copy criteria and fill missing dimension_id from criterion_id."""

    annotated: list[dict[str, Any]] = []
    for item in criteria:
        row = dict(item)
        dimension_id = _dimension_id_for_criterion(row)
        if dimension_id is not None:
            row["dimension_id"] = dimension_id
        annotated.append(row)
    return annotated


def build_rubric_config(criteria: list[Mapping[str, Any]]) -> dict[str, Any]:
    """Build a RubricVersion.config payload with report-ready dimensions."""

    annotated = annotate_criteria_dimensions(criteria)
    return {
        "schema_version": "agentproof.rubric.v1",
        "criteria": annotated,
        "dimensions": dimensions_from_criteria(annotated),
    }


def resolve_rubric_dimensions(config: Mapping[str, Any]) -> dict[str, str]:
    """Resolve dimension_id → name for report breakdowns.

    Prefer an explicit ``dimensions`` list. When older frozen Rubrics only
    stored ``criteria``, derive dimensions so render_report does not fail closed.
    """

    raw_dimensions = config.get("dimensions")
    source: list[Mapping[str, Any]]
    if isinstance(raw_dimensions, list):
        if not raw_dimensions:
            raise ValueError("report RubricVersion dimensions are invalid")
        source = [item for item in raw_dimensions if isinstance(item, Mapping)]
        if len(source) != len(raw_dimensions):
            raise ValueError("report Rubric dimension must be an object")
    else:
        source = dimensions_from_criteria(_as_criteria(config.get("criteria")))
        if not source:
            raise ValueError("report RubricVersion dimensions are invalid")

    dimensions: dict[str, str] = {}
    for raw_dimension in source:
        dimension_id = raw_dimension.get("dimension_id")
        dimension_name = raw_dimension.get("name")
        if (
            not isinstance(dimension_id, str)
            or not dimension_id.strip()
            or dimension_id.strip() in dimensions
        ):
            raise ValueError("report Rubric dimension IDs are invalid")
        dimensions[dimension_id.strip()] = (
            dimension_name.strip()
            if isinstance(dimension_name, str) and dimension_name.strip()
            else dimension_id.strip()
        )
    return dimensions


__all__ = [
    "annotate_criteria_dimensions",
    "build_rubric_config",
    "dimensions_from_criteria",
    "resolve_rubric_dimensions",
]
