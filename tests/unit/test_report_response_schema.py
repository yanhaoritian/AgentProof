from __future__ import annotations

import uuid
from datetime import UTC, datetime

import pytest
from pydantic import ValidationError

from agentproof.api.schemas.reports import ReportResponse
from agentproof.services.reporting import (
    ReportDistribution,
    ReportPopulationStatistics,
    ReportResourceStatistics,
    ReportRunStatistics,
    ReportVersionSnapshot,
)


def _version_snapshot() -> ReportVersionSnapshot:
    return ReportVersionSnapshot(
        snapshot_schema_version="agentproof.run-snapshot.v1",
        frozen_snapshot_sha256="1" * 64,
        golden_set_version_id="golden-id",
        golden_set_version_name="golden-v1",
        golden_set_checksum="2" * 64,
        target_version_id="target-id",
        target_version_name="candidate-v2",
        target_config_sha256="3" * 64,
        target_evidence_level="E3",
        rule_engine_version="builtin-v1",
        judge_enabled=False,
        agentproof_code_sha="4" * 40,
        agentproof_image_digest="sha256:" + "5" * 64,
        limits={"max_concurrency": 1},
        run_created_at=datetime(2026, 8, 5, tzinfo=UTC),
    )


def _resource_statistics() -> ReportResourceStatistics:
    def distribution(unit: str) -> ReportDistribution:
        return ReportDistribution(
            status="NOT_MEASURED",
            unit=unit,
            sample_count=0,
        )

    population = ReportPopulationStatistics(
        case_count=0,
        latency_ms=distribution("milliseconds"),
        total_tokens=distribution("tokens"),
        cost_units=distribution("cost_units"),
    )
    return ReportResourceStatistics(
        candidate=ReportRunStatistics(
            all_cases=population,
            successful_cases=population,
        )
    )


def _response_values(report_version: str) -> dict[str, object]:
    return {
        "id": uuid.uuid4(),
        "workspace_id": uuid.uuid4(),
        "run_id": uuid.uuid4(),
        "comparison_id": None,
        "decision": "NEEDS_REVIEW",
        "confidence": "LOW",
        "gate_reasons": ["JUDGE_RELIABILITY_INSUFFICIENT"],
        "scope": {},
        "metrics": {},
        "risk_summary": {},
        "paired_changes": {},
        "judge_calibration": {},
        "methodology": {},
        "limitations": [],
        "artifact_hashes": {},
        "available_formats": ["json", "html"],
        "checksum": "a" * 64,
        "report_version": report_version,
        "created_at": datetime(2026, 8, 5, tzinfo=UTC),
    }


def test_v01_report_response_materializes_v02_extensions_as_null() -> None:
    response = ReportResponse.model_validate(_response_values("0.1"))

    payload = response.model_dump(mode="json")
    assert payload["version_snapshot"] is None
    assert payload["baseline_version_snapshot"] is None
    assert payload["resource_statistics"] is None


def test_v01_report_response_rejects_v02_extensions() -> None:
    values = _response_values("0.1")
    values["version_snapshot"] = _version_snapshot()

    with pytest.raises(ValidationError):
        ReportResponse.model_validate(values)


def test_v02_report_response_requires_candidate_snapshot_and_resources() -> None:
    with pytest.raises(ValidationError):
        ReportResponse.model_validate(_response_values("0.2"))


def test_v02_report_response_allows_optional_baseline_snapshot() -> None:
    values = _response_values("0.2")
    values.update(
        version_snapshot=_version_snapshot(),
        baseline_version_snapshot=None,
        resource_statistics=_resource_statistics(),
    )
    without_baseline = ReportResponse.model_validate(values)
    assert without_baseline.baseline_version_snapshot is None

    values["baseline_version_snapshot"] = _version_snapshot()
    with_baseline = ReportResponse.model_validate(values)
    assert with_baseline.baseline_version_snapshot is not None

