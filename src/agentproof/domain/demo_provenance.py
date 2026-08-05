from __future__ import annotations

from typing import Literal, Self

from pydantic import BaseModel, ConfigDict, Field, model_validator


class BundledDemoProvenance(BaseModel):
    """Trusted, internal-only disclosure facts frozen into bundled Demo Runs."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    schema_version: Literal["agentproof.bundled-demo-provenance.v1"] = (
        "agentproof.bundled-demo-provenance.v1"
    )
    data_classification: Literal["fully_synthetic"] = "fully_synthetic"
    source_fixture_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    authored_case_count: int = Field(ge=1, le=50)
    repetitions: int = Field(ge=1, le=5)
    derived_case_count: int = Field(ge=1, le=50)
    sample_independence: Literal["CORRELATED_DETERMINISTIC_REPETITIONS"] = (
        "CORRELATED_DETERMINISTIC_REPETITIONS"
    )
    generation_id: str = Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,199}$")
    maintainer_fixture_review: Literal["ACKNOWLEDGED"] = "ACKNOWLEDGED"
    judge_provider: Literal["template"] = "template"
    judge_kind: Literal["DETERMINISTIC_FIXTURE_NOT_LLM"] = (
        "DETERMINISTIC_FIXTURE_NOT_LLM"
    )
    judge_human_calibration: Literal["NOT_MEASURED"] = "NOT_MEASURED"
    external_user_validation: Literal["NOT_MEASURED"] = "NOT_MEASURED"

    @model_validator(mode="after")
    def derived_count_matches_declared_construction(self) -> Self:
        if self.derived_case_count != self.authored_case_count * self.repetitions:
            raise ValueError(
                "derived Demo case count must equal authored cases times repetitions"
            )
        return self


__all__ = ["BundledDemoProvenance"]
