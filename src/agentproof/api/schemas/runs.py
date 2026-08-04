import uuid
from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field


class RunLimits(BaseModel):
    max_cases: int = Field(default=50, ge=1, le=50)
    max_concurrency: int = Field(default=5, ge=1, le=5)
    case_timeout_ms: int = Field(default=20_000, ge=100, le=300_000)
    budget_units: int = Field(default=200_000, ge=1)


class GatePolicyInput(BaseModel):
    critical_case_pass_rate: float = Field(default=1.0, ge=0.0, le=1.0)
    overall_pass_rate: float = Field(default=0.9, ge=0.0, le=1.0)
    max_critical_regressions: int = Field(default=0, ge=0)
    max_infra_error_rate: float = Field(default=0.02, ge=0.0, le=1.0)


class RunCreate(BaseModel):
    golden_set_version_id: uuid.UUID
    target_version_id: uuid.UUID
    baseline_run_id: uuid.UUID | None = None
    mode: Literal["DEMO", "LIVE_HTTP", "JSONL_REPLAY"] = "DEMO"
    limits: RunLimits = Field(default_factory=RunLimits)
    gate_policy: GatePolicyInput = Field(default_factory=GatePolicyInput)

class RunCreateResponse(BaseModel):
    id: uuid.UUID
    state: str
    project_id: uuid.UUID
    golden_set_version_id: uuid.UUID
    target_version_id: uuid.UUID
    job_ids: list[uuid.UUID]
    created_at: datetime


class RunResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    state: str
    project_id: uuid.UUID
    golden_set_version_id: uuid.UUID
    target_version_id: uuid.UUID
    baseline_run_id: uuid.UUID | None
    mode: str
    limits: dict[str, object]
    gate_policy: dict[str, object]
    frozen_snapshot: dict[str, object]
    summary: dict[str, object]
    created_at: datetime
    updated_at: datetime
