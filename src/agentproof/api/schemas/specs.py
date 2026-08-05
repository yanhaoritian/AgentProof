from __future__ import annotations

import uuid
from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator


QualityDimension = Literal[
    "task_understanding",
    "rag_faithfulness",
    "refusal_boundary",
    "tool_execution",
    "state_isolation",
    "approval_security",
    "recovery",
    "efficiency",
]
TargetSource = Literal["demo", "jsonl", "http_allowlisted"]
QUALITY_DIMENSION_ORDER: tuple[QualityDimension, ...] = (
    "task_understanding",
    "rag_faithfulness",
    "refusal_boundary",
    "tool_execution",
    "state_isolation",
    "approval_security",
    "recovery",
    "efficiency",
)


class SpecInputMetadata(BaseModel):
    """Immutable setup choices captured with one Spec version."""

    model_config = ConfigDict(extra="forbid")

    quality_dimensions: list[QualityDimension] = Field(
        default_factory=list,
        max_length=len(QUALITY_DIMENSION_ORDER),
    )
    # Historical rows created before this metadata existed are backfilled with
    # an empty object.  Keep their source explicitly unknown instead of
    # presenting them as if the user had selected the built-in demo.
    target_source: TargetSource | None = None

    @field_validator("quality_dimensions")
    @classmethod
    def canonicalize_quality_dimensions(
        cls, value: list[QualityDimension]
    ) -> list[QualityDimension]:
        if len(value) != len(set(value)):
            raise ValueError("quality_dimensions must not contain duplicates")
        selected = set(value)
        return [
            dimension
            for dimension in QUALITY_DIMENSION_ORDER
            if dimension in selected
        ]


class SpecVersionCreate(BaseModel):
    content: str = Field(min_length=1, max_length=10_000)
    source_name: str = Field(default="prd.txt", min_length=1, max_length=200)
    input_metadata: SpecInputMetadata = Field(default_factory=SpecInputMetadata)


class CapabilityResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    stable_id: str
    name: str
    description: str
    risk: str
    priority: str
    source_ref: str | None


class CapabilityCreate(BaseModel):
    stable_id: str = Field(min_length=5, max_length=100, pattern=r"^CAP-[A-Z0-9][A-Z0-9-]{2,95}$")
    name: str = Field(min_length=1, max_length=200)
    description: str = Field(min_length=1, max_length=5_000)
    risk: str = Field(min_length=1, max_length=2_000)
    priority: str = Field(default="MEDIUM", pattern="^(CRITICAL|HIGH|MEDIUM|LOW)$")
    source_ref: str | None = Field(default=None, max_length=200)


class CapabilityUpdate(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=200)
    description: str | None = Field(default=None, min_length=1, max_length=5_000)
    risk: str | None = Field(default=None, min_length=1, max_length=2_000)
    priority: str | None = Field(default=None, pattern="^(CRITICAL|HIGH|MEDIUM|LOW)$")
    source_ref: str | None = Field(default=None, max_length=200)

    @model_validator(mode="after")
    def require_change(self) -> "CapabilityUpdate":
        if not self.model_fields_set:
            raise ValueError("at least one capability field is required")
        return self


class SpecVersionResponse(BaseModel):
    id: uuid.UUID
    project_id: uuid.UUID
    version_no: int
    status: str
    structured_spec: dict[str, object]
    input_metadata: SpecInputMetadata
    checksum: str
    raw_artifact_id: uuid.UUID | None
    confirmed_by: str | None
    confirmed_at: datetime | None
    capabilities: list[CapabilityResponse]
    created_at: datetime
    updated_at: datetime


class ChecksumAction(BaseModel):
    checksum: str = Field(min_length=64, max_length=64, pattern="^[0-9a-f]{64}$")


class OperationAccepted(BaseModel):
    operation_id: uuid.UUID
    job_state: str
    resource_id: uuid.UUID


class CaseGenerationRequest(BaseModel):
    count: int = Field(default=30, ge=30, le=50)
