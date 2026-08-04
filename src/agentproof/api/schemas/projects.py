import uuid
from datetime import datetime

from pydantic import BaseModel, ConfigDict, Field


class ProjectCreate(BaseModel):
    name: str = Field(min_length=1, max_length=200)
    description: str = Field(default="", max_length=5_000)
    application_purpose: str = Field(default="", max_length=5_000)
    target_users: list[str] = Field(default_factory=list, max_length=50)
    core_tasks: list[str] = Field(default_factory=list, max_length=50)


class ProjectResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    workspace_id: uuid.UUID
    name: str
    description: str
    application_purpose: str
    target_users: list[str]
    core_tasks: list[str]
    default_gate_policy: dict[str, object]
    created_at: datetime
    updated_at: datetime

