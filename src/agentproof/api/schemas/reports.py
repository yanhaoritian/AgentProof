from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field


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
    methodology: dict[str, Any]
    limitations: list[str]
    artifact_hashes: dict[str, str]
    available_formats: list[Literal["json", "html", "csv"]]
    checksum: str
    report_version: str
    created_at: datetime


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
    "ComparisonResponse",
    "ReportDownloadFormat",
    "ReportResponse",
    "ReportShareCreate",
    "ReportShareCreateResponse",
    "ReportShareRevoke",
    "ReportShareRevokeResponse",
]
