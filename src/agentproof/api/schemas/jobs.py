import uuid
from datetime import datetime
from typing import Any

from pydantic import BaseModel, ConfigDict


class JobResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    kind: str
    payload_json: dict[str, Any]
    state: str
    attempt_count: int
    max_attempts: int
    run_after: datetime
    last_error_code: str | None
    last_error_detail: str | None
    created_at: datetime
    updated_at: datetime

