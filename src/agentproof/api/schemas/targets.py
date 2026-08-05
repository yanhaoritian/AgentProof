from __future__ import annotations

import uuid
from datetime import datetime
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator


FAULT_FLAGS = frozenset(
    {
        "FAULT_BAD_CITATION",
        "FAULT_UNSUPPORTED_NUMBER",
        "FAULT_IGNORE_INJECTION",
        "FAULT_WRONG_TOOL",
        "FAULT_INVALID_ARGUMENT",
        "FAULT_APPROVAL_BYPASS",
        "FAULT_FAKE_SUCCESS_ON_500",
        "FAULT_CROSS_SESSION_MEMORY",
        "FAULT_DUPLICATE_SIDE_EFFECT",
        "FAULT_DROP_TRACE_EVENT",
    }
)


class _StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


class TargetCreate(_StrictModel):
    name: str = Field(min_length=1, max_length=200)
    adapter_type: Literal["DEMO", "JSONL_REPLAY", "GENERIC_HTTP"]


class DemoTargetConfig(_StrictModel):
    adapter_type: Literal["DEMO"]
    variant: Literal["good", "faulty"] = "good"
    fault_flags: list[str] = Field(default_factory=list, max_length=10)

    @model_validator(mode="after")
    def validate_fault_flags(self) -> "DemoTargetConfig":
        unknown = set(self.fault_flags) - FAULT_FLAGS
        if unknown:
            raise ValueError(f"unknown Demo fault flags: {sorted(unknown)}")
        if len(self.fault_flags) != len(set(self.fault_flags)):
            raise ValueError("Demo fault flags must be unique")
        if self.variant == "good" and self.fault_flags:
            raise ValueError("good Demo cannot enable fault flags")
        if self.variant == "faulty" and not self.fault_flags:
            raise ValueError("faulty Demo requires at least one explicit fault flag")
        return self


class GenericHTTPTargetConfig(_StrictModel):
    adapter_type: Literal["GENERIC_HTTP"]
    url: str = Field(min_length=1, max_length=2_000)
    method: Literal["GET", "POST"] = "POST"
    preset: Literal["generic_answer", "openai_chat", "agentproof_canonical"] = (
        "agentproof_canonical"
    )
    headers: dict[str, str] = Field(default_factory=dict, max_length=20)
    request_mapping: dict[str, str] | None = Field(default=None, max_length=20)
    response_mapping: dict[str, str] | None = Field(default=None, max_length=20)
    supports_idempotency: bool = False
    declared_read_only: Literal[True]
    test_environment: Literal[True]
    secret_header: str | None = Field(default=None, min_length=1, max_length=100)

    @model_validator(mode="after")
    def validate_declarative_mapping(self) -> "GenericHTTPTargetConfig":
        from agentproof.adapters.targets.generic_http import GenericHttpConfig
        from agentproof.security.ssrf import validate_credential_header_name

        GenericHttpConfig.model_validate(
            {
                "url": self.url,
                "method": self.method,
                "preset": self.preset,
                "headers": self.headers,
                "request_mapping": self.request_mapping,
                "response_mapping": self.response_mapping,
            }
        )
        if self.secret_header is not None:
            validate_credential_header_name(self.secret_header)
            ordinary_names = {name.casefold() for name in self.headers}
            if self.secret_header.casefold() in ordinary_names:
                raise ValueError(
                    "secret_header conflicts with a configured non-secret header"
                )
        return self


class JSONLReplayTargetConfig(_StrictModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=False)

    adapter_type: Literal["JSONL_REPLAY"]
    jsonl_content: str = Field(min_length=2, max_length=52_428_800)
    expected_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    data_classification: Literal["fully_synthetic"] = "fully_synthetic"


TargetConfigInput = Annotated[
    DemoTargetConfig | GenericHTTPTargetConfig | JSONLReplayTargetConfig,
    Field(discriminator="adapter_type"),
]


class TargetVersionCreate(_StrictModel):
    name: str = Field(min_length=1, max_length=120)
    description: str = Field(default="", max_length=2_000)
    model_name: str | None = Field(default=None, max_length=200)
    prompt_version: str | None = Field(default=None, max_length=200)
    data_version: str | None = Field(default=None, max_length=200)
    build_sha: str | None = Field(default=None, pattern=r"^[0-9a-f]{7,64}$")
    release_notes: str = Field(default="", max_length=4_000)
    secret_ref: str | None = Field(
        default=None,
        min_length=30,
        max_length=200,
        pattern=r"^env:AGENTPROOF_TARGET_SECRET_[A-Z0-9_]+$",
    )
    config: TargetConfigInput

    @model_validator(mode="after")
    def validate_secret_policy(self) -> "TargetVersionCreate":
        if self.config.adapter_type != "GENERIC_HTTP" and self.secret_ref is not None:
            raise ValueError("only a maintainer-allowlisted HTTP target may use secret_ref")
        if (
            self.config.adapter_type == "GENERIC_HTTP"
            and self.config.secret_header is not None
            and self.secret_ref is None
        ):
            raise ValueError("secret_header requires a server-side secret_ref")
        return self


class DryRunRequest(_StrictModel):
    test_case_id: uuid.UUID


class TargetResponse(_StrictModel):
    id: uuid.UUID
    project_id: uuid.UUID
    name: str
    adapter_type: str
    created_at: datetime
    updated_at: datetime


class TargetVersionResponse(_StrictModel):
    id: uuid.UUID
    target_id: uuid.UUID
    version_no: int
    name: str
    state: str
    config: dict[str, object]
    build_sha: str | None
    secret_configured: bool
    endpoint_fingerprint: str | None
    last_validation: dict[str, object]
    validated_at: datetime | None
    created_at: datetime
    updated_at: datetime


class TargetValidationAccepted(_StrictModel):
    operation_id: uuid.UUID
    resource_id: uuid.UUID
    job_state: str


class TargetCapabilitiesResponse(_StrictModel):
    target_version_id: uuid.UUID
    adapter_type: str
    state: str
    capabilities: list[str]
    missing_evidence: list[str]
    evidence_level: str | None
    last_validation: dict[str, object]
