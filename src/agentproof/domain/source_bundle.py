"""Immutable, data-only contracts for screened source and static observations."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field


class _SourceModel(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class SourceFile(_SourceModel):
    path: str = Field(min_length=1, max_length=240)
    sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    language: str = Field(min_length=1, max_length=32)
    content: str = Field(max_length=65536)
    line_count: int = Field(ge=0)


class SourceChunk(_SourceModel):
    evidence_id: str = Field(min_length=1, max_length=100)
    path: str = Field(min_length=1, max_length=240)
    start_line: int = Field(ge=1)
    end_line: int = Field(ge=1)
    content: str = Field(min_length=1, max_length=4000)


class ExcludedSourceFile(_SourceModel):
    path: str = Field(min_length=1, max_length=240)
    reason: str = Field(min_length=1, max_length=80)


class SourceSnapshot(_SourceModel):
    schema_version: Literal["source-snapshot.v1"] = "source-snapshot.v1"
    archive_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    files: list[SourceFile]
    chunks: list[SourceChunk]
    excluded: list[ExcludedSourceFile]


class SourceFinding(_SourceModel):
    finding_id: str = Field(min_length=1, max_length=100)
    origin: Literal["rule", "ai"]
    category: str = Field(min_length=1, max_length=80)
    severity: Literal["high", "medium", "low"]
    summary: str = Field(min_length=1, max_length=2000)
    recommendation: str = Field(min_length=1, max_length=2000)
    evidence_ids: list[str] = Field(min_length=1, max_length=64)
    rule_id: str = Field(min_length=1, max_length=100)
    verification: Literal[
        "static_observation", "suspected", "supported", "dismissed", "unverified"
    ] = "static_observation"
