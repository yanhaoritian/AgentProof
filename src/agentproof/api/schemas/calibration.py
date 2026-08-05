from __future__ import annotations

import uuid
from typing import Literal, Self

from pydantic import BaseModel, ConfigDict, Field, model_validator

from agentproof.services.metrics import (
    JudgeCalibrationReport,
    MetricAvailability,
    RatioMetric,
)


class _FrozenResponseModel(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class CalibrationSourceCounts(_FrozenResponseModel):
    judge_case_executions: int = Field(ge=0)
    judge_result_records: int = Field(ge=0)
    reviewed_case_executions: int = Field(ge=0)
    human_review_records: int = Field(ge=0)
    distinct_operators: int = Field(ge=0)
    consensus_binary_cases: int = Field(ge=0)
    double_labelled_binary_cases: int = Field(ge=0)
    double_labelled_consensus_cases: int = Field(ge=0)
    eligible_sample_count: int = Field(ge=0)


class CalibrationExclusions(_FrozenResponseModel):
    disagreement_case_ids: tuple[uuid.UUID, ...] = ()
    uncertain_case_ids: tuple[uuid.UUID, ...] = ()
    unlabeled_case_ids: tuple[uuid.UUID, ...] = ()
    no_prediction_case_ids: tuple[uuid.UUID, ...] = ()


class CohensKappaMetric(_FrozenResponseModel):
    sample_count: int = Field(ge=0)
    availability: MetricAvailability
    value: float | None = Field(default=None, ge=-1.0, le=1.0)
    unavailable_reason: Literal[
        "NO_COMPARABLE_DOUBLE_LABELS",
        "INCONSISTENT_OPERATOR_PAIRING",
        "DEGENERATE_MARGINALS",
    ] | None = None

    @model_validator(mode="after")
    def availability_is_consistent(self) -> Self:
        if self.availability is MetricAvailability.AVAILABLE:
            if self.sample_count == 0 or self.value is None:
                raise ValueError("available Cohen's Kappa requires samples and a value")
            if self.unavailable_reason is not None:
                raise ValueError("available Cohen's Kappa cannot have an unavailable reason")
        elif self.value is not None or self.unavailable_reason is None:
            raise ValueError("unavailable Cohen's Kappa requires a reason and no value")
        return self


class JudgeCalibrationSnapshot(_FrozenResponseModel):
    schema_version: Literal["agentproof.judge-calibration.v1"] = (
        "agentproof.judge-calibration.v1"
    )
    scope_type: Literal["PROJECT", "WORKSPACE"]
    scope_id: uuid.UUID
    snapshot_origin: Literal["CALCULATED", "LEGACY_SAFE_DEFAULT"]
    judge_enabled: bool
    evaluator_fingerprint: str | None = Field(
        default=None,
        pattern=r"^[0-9a-f]{64}$",
    )
    source_counts: CalibrationSourceCounts
    exclusions: CalibrationExclusions
    eligible_case_execution_ids: tuple[uuid.UUID, ...] = Field(
        default=(),
        max_length=500,
    )
    sample_set_schema_version: Literal[
        "agentproof.judge-calibration-sample-set.v1"
    ] = "agentproof.judge-calibration-sample-set.v1"
    sample_set_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    operator_agreement: RatioMetric
    cohens_kappa: CohensKappaMetric
    metrics: JudgeCalibrationReport
    calibration_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")

    @model_validator(mode="after")
    def enabled_state_has_fingerprint(self) -> "JudgeCalibrationSnapshot":
        if self.judge_enabled and self.evaluator_fingerprint is None:
            raise ValueError("enabled Judge calibration requires an evaluator fingerprint")
        if not self.judge_enabled and self.evaluator_fingerprint is not None:
            raise ValueError("disabled Judge calibration cannot name an evaluator fingerprint")
        if self.source_counts.eligible_sample_count != self.metrics.human_labeled_cases:
            raise ValueError("eligible sample count must match calibrated human labels")
        if len(self.eligible_case_execution_ids) != self.source_counts.eligible_sample_count:
            raise ValueError("eligible CaseExecution IDs must match eligible sample count")
        if len(set(self.eligible_case_execution_ids)) != len(self.eligible_case_execution_ids):
            raise ValueError("eligible CaseExecution IDs must be unique")
        if tuple(map(str, self.eligible_case_execution_ids)) != tuple(
            sorted(map(str, self.eligible_case_execution_ids))
        ):
            raise ValueError("eligible CaseExecution IDs must be canonically sorted")
        if (
            self.source_counts.double_labelled_consensus_cases
            > self.source_counts.double_labelled_binary_cases
            or self.source_counts.double_labelled_consensus_cases
            > self.source_counts.consensus_binary_cases
        ):
            raise ValueError("double-labelled consensus cannot exceed double-labelled cases")
        if (
            self.metrics.reliability_sufficient
            and self.source_counts.double_labelled_consensus_cases < 10
        ):
            raise ValueError("reliable calibration requires 10 double-labelled consensus cases")
        return self


class JudgeCalibrationScopeResponse(_FrozenResponseModel):
    schema_version: Literal["agentproof.judge-calibration-list.v1"] = (
        "agentproof.judge-calibration-list.v1"
    )
    scope_type: Literal["PROJECT", "WORKSPACE"]
    scope_id: uuid.UUID
    calibrations: tuple[JudgeCalibrationSnapshot, ...] = ()


__all__ = [
    "CalibrationExclusions",
    "CalibrationSourceCounts",
    "CohensKappaMetric",
    "JudgeCalibrationScopeResponse",
    "JudgeCalibrationSnapshot",
]
