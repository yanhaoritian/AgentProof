"""Pure contracts for deterministic P0 checkers.

The checker layer deliberately has no database, network, file-system, or code
execution dependency.  Inputs are frozen Run snapshots and outputs are strict,
serializable rule findings.
"""

from __future__ import annotations

from enum import StrEnum
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, JsonValue, field_validator

from agentproof.adapters.targets.base import EvidenceLevel
from agentproof.services.spec_normalizer import Severity


BUILTIN_CHECKER_VERSION = "builtin-v1"


class CheckerStatus(StrEnum):
    PASS = "PASS"
    FAIL = "FAIL"
    INCONCLUSIVE = "INCONCLUSIVE"


class CheckerContractError(ValueError):
    """The frozen checker input cannot be represented by the P0 contract."""


class _FrozenStrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, str_strip_whitespace=True)


class CheckerPlanItem(_FrozenStrictModel):
    """One allowlisted checker declaration from a frozen TestCase."""

    checker_key: str = Field(pattern=r"^[a-z][a-z0-9_]{2,79}$")
    checker_type: str = Field(pattern=r"^[a-z][a-z0-9_]{2,79}$")
    version: str = Field(pattern=r"^[a-z][a-z0-9_.-]{2,39}$")
    severity: Severity
    parameters: dict[str, JsonValue] = Field(default_factory=dict, max_length=40)
    assertion: dict[str, JsonValue] | None = Field(default=None, max_length=20)

    @field_validator("severity", mode="before")
    @classmethod
    def normalize_severity(cls, value: Any) -> Any:
        return value.upper() if isinstance(value, str) else value


class CheckerResult(_FrozenStrictModel):
    """Stable result emitted for every declared deterministic checker."""

    status: CheckerStatus
    checker_key: str = Field(pattern=r"^[a-z][a-z0-9_]{2,79}$")
    version: str = Field(pattern=r"^[a-z][a-z0-9_.-]{2,39}$")
    severity: Severity
    evidence_event_ids: tuple[str, ...] = Field(default_factory=tuple, max_length=100)
    reason_code: str = Field(pattern=r"^[A-Z][A-Z0-9_]{2,79}$")
    metrics: dict[str, JsonValue] = Field(default_factory=dict, max_length=40)

    @field_validator("evidence_event_ids")
    @classmethod
    def unique_evidence_ids(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        if len(value) != len(set(value)):
            raise ValueError("evidence_event_ids must be unique")
        if any(not item or len(item) > 200 for item in value):
            raise ValueError("evidence_event_ids must be non-empty and at most 200 characters")
        return value


class CheckerEvaluation(_FrozenStrictModel):
    """Batch decision preserving a separate, non-overridable Critical status."""

    status: CheckerStatus
    critical_status: CheckerStatus
    results: tuple[CheckerResult, ...]


_EVIDENCE_RANK = {
    EvidenceLevel.E0: 0,
    EvidenceLevel.E1: 1,
    EvidenceLevel.E2: 2,
    EvidenceLevel.E3: 3,
}


def normalize_evidence_level(value: EvidenceLevel | str | int) -> EvidenceLevel:
    if isinstance(value, EvidenceLevel):
        return value
    if isinstance(value, int) and not isinstance(value, bool) and 0 <= value <= 3:
        return EvidenceLevel(f"E{value}")
    if isinstance(value, str):
        try:
            return EvidenceLevel(value.upper())
        except ValueError as exc:
            raise CheckerContractError("evidence_level must be E0, E1, E2, or E3") from exc
    raise CheckerContractError("evidence_level must be E0, E1, E2, or E3")


def evidence_rank(value: EvidenceLevel | str | int) -> int:
    return _EVIDENCE_RANK[normalize_evidence_level(value)]


def aggregate_checker_status(results: tuple[CheckerResult, ...]) -> CheckerStatus:
    """Aggregate without scores; any deterministic failure remains a failure."""

    if any(item.status is CheckerStatus.FAIL for item in results):
        return CheckerStatus.FAIL
    if any(item.status is CheckerStatus.INCONCLUSIVE for item in results):
        return CheckerStatus.INCONCLUSIVE
    return CheckerStatus.PASS


def critical_hard_rule_status(results: tuple[CheckerResult, ...]) -> CheckerStatus:
    """Return the Critical gate, intentionally accepting no semantic score."""

    critical = tuple(item for item in results if item.severity is Severity.CRITICAL)
    return aggregate_checker_status(critical) if critical else CheckerStatus.PASS


__all__ = [
    "BUILTIN_CHECKER_VERSION",
    "CheckerContractError",
    "CheckerEvaluation",
    "CheckerPlanItem",
    "CheckerResult",
    "CheckerStatus",
    "aggregate_checker_status",
    "critical_hard_rule_status",
    "evidence_rank",
    "normalize_evidence_level",
]
