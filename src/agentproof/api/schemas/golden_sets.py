from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, model_validator


class TestCaseResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    stable_key: str
    suite_version: str
    mode: str
    case_type: str
    task: dict[str, Any]
    fixtures: dict[str, Any]
    expected: dict[str, Any]
    checker_plan: list[Any]
    rubric: list[Any]
    severity: str
    labels: list[Any]
    requirement_ids: list[Any]
    provenance: dict[str, Any]
    review_status: str
    created_at: datetime
    updated_at: datetime


class TestCaseUpdate(BaseModel):
    case_type: str | None = Field(
        default=None, pattern="^(rag|tool|security|state|trace|budget|format)$"
    )
    task: dict[str, Any] | None = None
    fixtures: dict[str, Any] | None = None
    expected: dict[str, Any] | None = None
    checker_plan: list[Any] | None = None
    rubric: list[Any] | None = None
    severity: str | None = Field(default=None, pattern="^(CRITICAL|HIGH|MEDIUM|LOW)$")
    labels: list[str] | None = None
    requirement_ids: list[str] | None = Field(default=None, min_length=1)

    @model_validator(mode="after")
    def require_change(self) -> "TestCaseUpdate":
        if not self.model_fields_set:
            raise ValueError("at least one case field is required")
        return self


class GoldenSetResponse(BaseModel):
    id: uuid.UUID
    project_id: uuid.UUID
    spec_version_id: uuid.UUID
    rubric_version_id: uuid.UUID
    version_no: int
    name: str
    state: str
    checksum: str
    approved_by: str | None
    approved_at: datetime | None
    rejected_reason: str | None
    cases: list[TestCaseResponse]
    coverage: dict[str, int]
    created_at: datetime
    updated_at: datetime


class RejectGoldenSetRequest(BaseModel):
    reason: str = Field(min_length=1, max_length=2_000)


class ReviewCaseRequest(BaseModel):
    reason: str | None = Field(default=None, max_length=2_000)
