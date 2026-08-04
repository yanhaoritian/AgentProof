from __future__ import annotations

import uuid
from datetime import datetime

from pydantic import BaseModel, ConfigDict, Field, model_validator


class SpecVersionCreate(BaseModel):
    content: str = Field(min_length=1, max_length=10_000)
    source_name: str = Field(default="prd.txt", min_length=1, max_length=200)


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
