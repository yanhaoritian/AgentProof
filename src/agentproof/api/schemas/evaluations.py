from __future__ import annotations

import uuid
from datetime import datetime

from pydantic import BaseModel, ConfigDict, Field, field_validator

from agentproof.domain.enums import HumanReviewDecision


class HumanReviewCreate(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    decision: HumanReviewDecision
    reason: str = Field(min_length=3, max_length=4_000)
    review_round: int | None = Field(default=None, ge=1)
    evidence_event_ids: list[str] = Field(default_factory=list, max_length=100)
    evidence_source_ids: list[str] = Field(default_factory=list, max_length=100)

    @field_validator("evidence_event_ids", "evidence_source_ids")
    @classmethod
    def unique_bounded_ids(cls, value: list[str]) -> list[str]:
        if len(value) != len(set(value)):
            raise ValueError("evidence IDs must be unique")
        if any(not item.strip() or len(item) > 300 for item in value):
            raise ValueError("evidence IDs must be non-empty and at most 300 characters")
        return value


class HumanReviewResponse(BaseModel):
    id: uuid.UUID
    case_execution_id: uuid.UUID
    automatic_source: str
    original_verdict: str
    original_result: dict[str, object]
    decision: str
    operator_id: str
    reason: str
    reviewed_at: datetime
    review_round: int
    evidence_event_ids: list[str]
    evidence_source_ids: list[str]
    effective_verdict: str


class CaseEvaluationResponse(BaseModel):
    case_execution_id: uuid.UUID
    processing_state: str
    automatic_outcome: str | None
    automatic_verdict: str
    effective_verdict: str
    review_required: bool
    checker_results: list[dict[str, object]]
    judge_results: list[dict[str, object]]
    human_reviews: list[HumanReviewResponse]
