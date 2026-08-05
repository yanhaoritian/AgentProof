"""Deterministic, read-only HTTP target for the Generic HTTP Adapter.

The service has no database, credentials, outbound clients, filesystem writes,
or production integrations. It accepts only the frozen canonical request shape
and never echoes or persists message content.
"""

from __future__ import annotations

from typing import Annotated, Literal, Self
from uuid import UUID

from fastapi import FastAPI, Header
from pydantic import BaseModel, ConfigDict, Field, model_validator


TARGET_MODEL = "agentproof-synthetic-http-target-v1"
SYNTHETIC_ANSWER = (
    "内置合成 HTTP Target 已完成只读验收请求；未访问外部系统或生产数据。"
)


class _StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, str_strip_whitespace=True)


class SyntheticMessage(_StrictModel):
    role: Literal["system", "user", "assistant"]
    content: str = Field(min_length=1, max_length=10_000)


class SyntheticInvokeRequest(_StrictModel):
    session_id: str = Field(min_length=1, max_length=200)
    messages: list[SyntheticMessage] = Field(min_length=1, max_length=3)
    fixture_refs: list[str] = Field(default_factory=list, max_length=20)
    trace_requested: bool
    test_mode: Literal[True]

    @model_validator(mode="after")
    def requires_user_message_and_unique_fixtures(self) -> Self:
        if not any(item.role == "user" for item in self.messages):
            raise ValueError("synthetic request requires a user message")
        if len(self.fixture_refs) != len(set(self.fixture_refs)):
            raise ValueError("fixture_refs must be unique")
        return self


class SyntheticStructuredOutput(_StrictModel):
    terminal_state: Literal["synthetic_read_only_complete"]
    data_classification: Literal["fully_synthetic"]
    message_count: int = Field(ge=1, le=3)
    fixture_ref_count: int = Field(ge=0, le=20)


class SyntheticUsage(_StrictModel):
    input_tokens: Literal[0] = 0
    output_tokens: Literal[0] = 0
    cost_units: Literal[0] = 0


class SyntheticInvokeResponse(_StrictModel):
    answer: Literal[
        "内置合成 HTTP Target 已完成只读验收请求；未访问外部系统或生产数据。"
    ]
    structured_output: SyntheticStructuredOutput
    citations: list[object] = Field(default_factory=list, max_length=0)
    tool_calls: list[object] = Field(default_factory=list, max_length=0)
    retrieved_documents: list[object] = Field(default_factory=list, max_length=0)
    trace: list[object] = Field(default_factory=list, max_length=0)
    usage: SyntheticUsage = Field(default_factory=SyntheticUsage)
    model: Literal["agentproof-synthetic-http-target-v1"] = TARGET_MODEL


class HealthResponse(_StrictModel):
    status: Literal["ok"] = "ok"
    target: Literal["agentproof-synthetic-http-target-v1"] = TARGET_MODEL
    read_only: Literal[True] = True
    data_classification: Literal["fully_synthetic"] = "fully_synthetic"
    external_network_access: Literal[False] = False
    credentials_required: Literal[False] = False


app = FastAPI(
    title="AgentProof Synthetic HTTP Target",
    version="1.0.0",
    docs_url=None,
    redoc_url=None,
    openapi_url=None,
)


@app.get("/healthz", response_model=HealthResponse)
def healthz() -> HealthResponse:
    return HealthResponse()


@app.post("/invoke", response_model=SyntheticInvokeResponse)
def invoke(
    request: SyntheticInvokeRequest,
    idempotency_key: Annotated[UUID, Header(alias="Idempotency-Key")],
    run_id: Annotated[UUID, Header(alias="X-AgentProof-Run-Id")],
    case_id: Annotated[
        str,
        Header(
            alias="X-AgentProof-Case-Id",
            min_length=1,
            max_length=200,
            pattern=r"^[a-z0-9][a-z0-9_-]{2,159}$",
        ),
    ],
    data_classification: Annotated[
        Literal["fully_synthetic"],
        Header(alias="X-AgentProof-Data-Classification"),
    ],
) -> SyntheticInvokeResponse:
    # Correlation headers are schema-validated but deliberately not persisted
    # or reflected. Assignments make the non-use explicit to static analyzers.
    del idempotency_key, run_id, case_id, data_classification
    return SyntheticInvokeResponse(
        answer=SYNTHETIC_ANSWER,
        structured_output=SyntheticStructuredOutput(
            terminal_state="synthetic_read_only_complete",
            data_classification="fully_synthetic",
            message_count=len(request.messages),
            fixture_ref_count=len(request.fixture_refs),
        ),
    )


__all__ = [
    "HealthResponse",
    "SYNTHETIC_ANSWER",
    "SyntheticInvokeRequest",
    "SyntheticInvokeResponse",
    "TARGET_MODEL",
    "app",
]
