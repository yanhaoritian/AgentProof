"""Mock HTTP only. No live provider, secrets or real project source are used."""

from __future__ import annotations

import asyncio
import json

import httpx
import pytest
from pydantic import SecretStr

from agentproof.adapters.llm.source_review import (
    OpenAIResponsesSourceReviewProvider,
    UnavailableSourceReviewProvider,
    build_source_review_descriptor,
    build_source_review_provider,
)
from agentproof.config import Settings
from agentproof.domain.source_bundle import SourceChunk
from agentproof.services.source_review import (
    SourceReviewError,
    SourceReviewRequest,
    request_budget_units,
)


def request() -> SourceReviewRequest:
    return SourceReviewRequest(phase="reading", chunks=[SourceChunk(
        evidence_id="src-001", path="app.py", start_line=1, end_line=1, content="answer = None\n",
    )])


def output(**overrides) -> str:
    return json.dumps({
        "business_summary": "当前仅看到一个空值声明。", "business_summary_evidence_ids": ["src-001"],
        "findings": [], "follow_up_evidence_ids": [], "review_complete": True, **overrides,
    }, ensure_ascii=False)


def envelope(**overrides) -> dict:
    return {"status": "completed", "output_text": output(), **overrides}


def provider(handler, **overrides) -> OpenAIResponsesSourceReviewProvider:
    return OpenAIResponsesSourceReviewProvider(**{
        "model": "custom-model", "api_key": "fixture-auth-only", "base_url": "https://vendor.example",
        "transport": httpx.MockTransport(handler), **overrides,
    })


def settings(**overrides) -> Settings:
    return Settings(_env_file=None, **{
        "app_role": "worker-control", "control_evaluator_mode": "openai",
        "control_evaluator_model": "custom-model", "control_evaluator_base_url": "https://vendor.example",
        "openai_base_url": "https://vendor.example", "openai_api_key": SecretStr("fixture-auth-only"), **overrides,
    })


@pytest.mark.asyncio
async def test_exact_body_budget_compatible_endpoint_and_usage() -> None:
    calls = []
    def handler(req: httpx.Request):
        calls.append(req)
        assert str(req.url) == "https://vendor.example/v1/responses"
        assert req.headers["authorization"] == "Bearer fixture-auth-only"
        assert request_budget_units(request(), model="custom-model") == len(req.content) + 2048
        assert "fixture-auth-only" not in req.content.decode()
        return httpx.Response(200, json=envelope(usage={"input_tokens": 90, "output_tokens": 15}))
    result = await provider(handler).review(request())
    assert len(calls) == 1
    assert result.usage_input_tokens == 90
    assert result.usage_output_tokens == 15


@pytest.mark.asyncio
async def test_message_output_and_private_reasoning_are_separated() -> None:
    result = await provider(lambda _: httpx.Response(200, json={
        "status": "completed", "output": [
            {"type": "reasoning", "summary": [{"text": "private material not stored"}]},
            {"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": output()}]},
        ],
    })).review(request())
    assert "private material" not in result.model_dump_json()
    assert result.usage_input_tokens is None


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [301, 302, 307, 400, 401, 429, 500])
async def test_http_failure_or_redirect_is_not_retried(status: int) -> None:
    calls = []
    def handler(req):
        calls.append(req)
        return httpx.Response(status, headers={"location": "https://other.example"}, text="private provider response")
    with pytest.raises(SourceReviewError, match="SOURCE_REVIEW_HTTP_ERROR") as exc:
        await provider(handler).review(request())
    assert len(calls) == 1
    assert "private" not in str(exc.value)


@pytest.mark.asyncio
@pytest.mark.parametrize("data,code", [
    (envelope(status="incomplete"), "SOURCE_REVIEW_INCOMPLETE"),
    (envelope(output_text="not JSON private"), "SOURCE_REVIEW_INVALID_OUTPUT"),
    (envelope(output_text=output(business_summary_evidence_ids=["imaginary"])), "SOURCE_REVIEW_INVALID_EVIDENCE"),
    (envelope(output=[{"type": "function_call", "name": "run_shell"}]), "SOURCE_REVIEW_TOOL_OUTPUT"),
    (envelope(output=[{"type": "message", "content": [{"type": "refusal", "refusal": "no"}]}]), "SOURCE_REVIEW_REFUSED"),
    (envelope(output={}), "SOURCE_REVIEW_INVALID_RESPONSE"),
    (envelope(error={"message": "private error"}), "SOURCE_REVIEW_INVALID_RESPONSE"),
    ([], "SOURCE_REVIEW_INVALID_RESPONSE"),
])
async def test_invalid_provider_output_is_safe_and_never_retried(data, code) -> None:
    calls = []
    def handler(req):
        calls.append(req)
        return httpx.Response(200, json=data)
    with pytest.raises(SourceReviewError, match=code):
        await provider(handler).review(request())
    assert len(calls) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("usage", [None, {}, {"input_tokens": True, "output_tokens": "42"}, {"input_tokens": -1, "output_tokens": 1e100}])
async def test_missing_or_invalid_usage_stays_unmeasured(usage) -> None:
    result = await provider(lambda _: httpx.Response(200, json=envelope(usage=usage))).review(request())
    assert result.usage_input_tokens is None
    assert result.usage_output_tokens is None


@pytest.mark.asyncio
async def test_body_size_is_enforced_even_without_content_length() -> None:
    async def body():
        yield b"x" * 80
        yield b"x" * 80
    with pytest.raises(SourceReviewError, match="SOURCE_REVIEW_RESPONSE_TOO_LARGE"):
        await provider(lambda _: httpx.Response(200, content=body()), max_response_bytes=100).review(request())


@pytest.mark.asyncio
@pytest.mark.parametrize("length,code", [
    ("1000", "SOURCE_REVIEW_RESPONSE_TOO_LARGE"), ("-1", "SOURCE_REVIEW_INVALID_RESPONSE"),
    ("not-a-length", "SOURCE_REVIEW_INVALID_RESPONSE"),
])
async def test_declared_response_size_is_checked(length, code) -> None:
    with pytest.raises(SourceReviewError, match=code):
        await provider(lambda _: httpx.Response(200, headers={"content-length": length}, content=b"{}"), max_response_bytes=100).review(request())


@pytest.mark.asyncio
async def test_total_deadline_and_transport_errors_are_content_free() -> None:
    async def slow(_):
        await asyncio.sleep(0.05)
        return httpx.Response(200, json=envelope())
    with pytest.raises(SourceReviewError, match="SOURCE_REVIEW_TIMEOUT"):
        await provider(slow, timeout_seconds=0.005).review(request())
    def broken(req):
        raise httpx.ConnectError("private data from transport", request=req)
    with pytest.raises(SourceReviewError, match="SOURCE_REVIEW_TRANSPORT_ERROR"):
        await provider(broken).review(request())


@pytest.mark.asyncio
async def test_sensitive_output_is_not_returned() -> None:
    with pytest.raises(SourceReviewError, match="SOURCE_REVIEW_SENSITIVE_CONTENT"):
        await provider(lambda _: httpx.Response(200, json=envelope(output_text=output(
            business_summary="sk-proj-syntheticcredential000000000000",
        )))).review(request())


def test_public_descriptor_matches_worker_and_contains_no_key_or_url() -> None:
    public = build_source_review_descriptor(settings(app_role="api", openai_api_key=None))
    runtime = build_source_review_provider(settings())
    assert runtime.descriptor == public
    text = json.dumps(public)
    assert "fixture-auth-only" not in text
    assert "vendor.example" not in text
    assert "fixture-auth-only" not in repr(runtime)
    copy = runtime.descriptor
    copy["tools"].append("evil")
    assert runtime.descriptor["tools"] == []


def test_descriptor_identity_rotates_for_endpoint_or_model() -> None:
    before = build_source_review_descriptor(settings())
    equivalent = build_source_review_descriptor(settings(control_evaluator_base_url="https://VENDOR.EXAMPLE:443/"))
    changed = build_source_review_descriptor(settings(control_evaluator_base_url="https://other.example"))
    model_changed = build_source_review_descriptor(settings(control_evaluator_model="another-model"))
    assert before == equivalent
    assert before["evaluator_fingerprint"] != changed["evaluator_fingerprint"]
    assert before["evaluator_fingerprint"] != model_changed["evaluator_fingerprint"]


@pytest.mark.asyncio
@pytest.mark.parametrize("changes,code", [
    ({"control_evaluator_mode": "template"}, "SOURCE_REVIEW_UNAVAILABLE"),
    ({"app_role": "api"}, "SOURCE_REVIEW_UNAVAILABLE"),
    ({"app_role": "worker-runner"}, "SOURCE_REVIEW_UNAVAILABLE"),
    ({"openai_api_key": None}, "SOURCE_REVIEW_UNAVAILABLE"),
    ({"openai_api_key": SecretStr("")}, "SOURCE_REVIEW_CONFIGURATION"),
    ({"openai_base_url": "https://wrong.example"}, "SOURCE_REVIEW_DESCRIPTOR_MISMATCH"),
])
async def test_unavailable_or_split_brain_never_calls_provider(changes, code) -> None:
    runtime = build_source_review_provider(settings(**changes))
    assert isinstance(runtime, UnavailableSourceReviewProvider)
    with pytest.raises(SourceReviewError, match=code):
        await runtime.review(request())


@pytest.mark.parametrize("changes", [
    {"base_url": "http://vendor.example"}, {"base_url": "https://user:private@vendor.example"},
    {"base_url": "https://vendor.example?key=private"}, {"api_key": "private\r\n"},
    {"model": "private\nmodel"}, {"timeout_seconds": 61}, {"max_response_bytes": 300_000},
    {"model": "sk-proj-syntheticcredential000000000000"},
])
def test_invalid_provider_configuration_has_only_safe_error_code(changes) -> None:
    with pytest.raises(SourceReviewError, match="SOURCE_REVIEW_CONFIGURATION"):
        provider(lambda _: httpx.Response(200), **changes)


@pytest.mark.asyncio
@pytest.mark.parametrize("changes", [
    {"control_evaluator_model": "unsupported synthetic model alias"},
    {"control_evaluator_model": "不支持的合成模型别名"},
    {"control_evaluator_base_url": "http://synthetic-unsupported.example"},
    {"control_evaluator_base_url": "https://user:synthetic-private@provider.example"},
    {"control_evaluator_base_url": "https://provider.example?credential=synthetic-private"},
])
async def test_invalid_source_descriptor_does_not_crash_existing_control_worker(changes) -> None:
    runtime = build_source_review_provider(settings(source_audit_enabled=False, **changes))
    assert isinstance(runtime, UnavailableSourceReviewProvider)
    fallback = build_source_review_descriptor(settings(control_evaluator_mode="template"))
    assert runtime.descriptor == fallback
    assert runtime.descriptor["provider"] == "unavailable"
    assert runtime.descriptor["model"] == "NOT_CONFIGURED"
    assert "synthetic-private" not in json.dumps(runtime.descriptor)
    with pytest.raises(SourceReviewError, match="SOURCE_REVIEW_CONFIGURATION"):
        await runtime.review(request())
