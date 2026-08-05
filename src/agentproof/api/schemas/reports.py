from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from agentproof.services.reporting import (
    ReportResourceStatistics,
    ReportVersionSnapshot,
)


class _StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, str_strip_whitespace=True)


class ComparisonResponse(BaseModel):
    id: uuid.UUID
    workspace_id: uuid.UUID
    project_id: uuid.UUID
    baseline_run_id: uuid.UUID
    candidate_run_id: uuid.UUID
    comparison_version: str
    strictly_comparable: bool
    baseline_frozen_hashes: dict[str, Any]
    candidate_frozen_hashes: dict[str, Any]
    comparability_reasons: list[Any]
    paired_case_count: int
    baseline_only_case_count: int
    candidate_only_case_count: int
    raw_pair_counts: dict[str, Any]
    categories: dict[str, Any]
    statistics: dict[str, Any]
    created_at: datetime


class ComparisonEnsure(BaseModel):
    model_config = ConfigDict(extra="forbid")

    baseline_run_id: uuid.UUID
    candidate_run_id: uuid.UUID

    @model_validator(mode="after")
    def runs_are_distinct(self) -> "ComparisonEnsure":
        if self.baseline_run_id == self.candidate_run_id:
            raise ValueError("baseline and candidate Runs must be distinct")
        return self


class ComparisonOperationResponse(BaseModel):
    operation_id: uuid.UUID
    operation_status: Literal["PENDING", "SUCCEEDED"]
    job_id: uuid.UUID
    job_state: Literal["READY", "LEASED", "RETRY_WAIT", "SUCCEEDED"]
    comparison_id: uuid.UUID | None
    baseline_run_id: uuid.UUID
    candidate_run_id: uuid.UUID

    @model_validator(mode="after")
    def operation_fields_are_consistent(self) -> "ComparisonOperationResponse":
        if self.operation_id != self.job_id:
            raise ValueError("operation_id must identify the compare Job")
        if self.baseline_run_id == self.candidate_run_id:
            raise ValueError("baseline and candidate Runs must be distinct")
        if self.operation_status == "PENDING":
            if self.job_state == "SUCCEEDED" or self.comparison_id is not None:
                raise ValueError("pending comparison operation has terminal data")
        elif self.job_state != "SUCCEEDED" or self.comparison_id is None:
            raise ValueError("succeeded comparison operation requires its Comparison")
        return self


class ReportResponse(BaseModel):
    id: uuid.UUID
    workspace_id: uuid.UUID
    run_id: uuid.UUID
    comparison_id: uuid.UUID | None
    decision: Literal["GO", "NO_GO", "NEEDS_REVIEW"]
    confidence: Literal["HIGH", "MEDIUM", "LOW"]
    gate_reasons: list[str]
    scope: dict[str, Any]
    metrics: dict[str, Any]
    risk_summary: dict[str, Any]
    paired_changes: dict[str, Any]
    judge_calibration: dict[str, Any]
    version_snapshot: ReportVersionSnapshot | None = None
    baseline_version_snapshot: ReportVersionSnapshot | None = None
    resource_statistics: ReportResourceStatistics | None = None
    methodology: dict[str, Any]
    limitations: list[str]
    artifact_hashes: dict[str, str]
    available_formats: list[Literal["json", "html", "csv"]]
    checksum: str
    report_version: Literal["0.1", "0.2"]
    created_at: datetime

    @model_validator(mode="after")
    def versioned_extensions_match_report_version(self) -> "ReportResponse":
        extensions = (
            self.version_snapshot,
            self.baseline_version_snapshot,
            self.resource_statistics,
        )
        if self.report_version == "0.1":
            if any(value is not None for value in extensions):
                raise ValueError("v0.1 report responses cannot contain v0.2 extensions")
            return self
        if self.version_snapshot is None or self.resource_statistics is None:
            raise ValueError(
                "v0.2 report responses require version_snapshot and resource_statistics"
            )
        return self


class ReportShareCreate(_StrictModel):
    ttl_hours: int | None = Field(default=None, ge=1, le=8_760)


class ReportShareCreateResponse(BaseModel):
    id: uuid.UUID
    report_id: uuid.UUID
    expires_at: datetime
    share_token: str = Field(pattern=r"^[A-Za-z0-9_-]{64}$")
    share_url: str = Field(min_length=1, max_length=2_200)
    token_returned: Literal[True]


class ReportShareRevoke(_StrictModel):
    action: Literal["revoke"]
    reason: str = Field(min_length=3, max_length=1_000)


class ReportShareRevokeResponse(BaseModel):
    id: uuid.UUID
    report_id: uuid.UUID
    state: Literal["REVOKED"]
    revoked_at: datetime


ReportDownloadFormat = Literal["json", "html", "csv"]


__all__ = [
    "ComparisonEnsure",
    "ComparisonOperationResponse",
    "ComparisonResponse",
    "ReportDownloadFormat",
    "ReportResponse",
    "ReportShareCreate",
    "ReportShareCreateResponse",
    "ReportShareRevoke",
    "ReportShareRevokeResponse",
]
