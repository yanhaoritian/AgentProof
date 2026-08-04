from __future__ import annotations

import asyncio
import json
from typing import Any

import httpx
import pytest

from agentproof.adapters.llm.openai_responses import (
    OpenAIResponsesCaseGenProvider,
    case_generation_json_schema,
)
from agentproof.services.case_generator import CaseGenProviderError, TemplateCaseGenProvider
from agentproof.services.spec_normalizer import normalize_spec_text


PRD = """
目标用户：客服专员
系统必须根据冻结知识库回答并给出引用；证据不足时拒答。
退款必须人工审批，不同用户会话必须隔离。
工具错误最多重试一次，并保留 Trace 和预算信息。
"""


def _completed_response(output_text: str) -> dict[str, Any]:
    return {
        "id": "resp_mock",
        "status": "completed",
        "output": [
            {
                "type": "message",
                "content": [{"type": "output_text", "text": output_text}],
            }
        ],
    }


def _assert_closed_required_objects(node: Any) -> None:
    if isinstance(node, dict):
        properties = node.get("properties")
        if isinstance(properties, dict):
            assert node["additionalProperties"] is False
            assert node["required"] == list(properties)
        for value in node.values():
            _assert_closed_required_objects(value)
    elif isinstance(node, list):
        for value in node:
            _assert_closed_required_objects(value)


def test_openai_schema_closes_objects_and_requires_every_property() -> None:
    schema = case_generation_json_schema()

    assert schema["type"] == "object"
    _assert_closed_required_objects(schema)


def test_openai_provider_uses_responses_api_without_network_or_secret_in_body() -> None:
    spec = normalize_spec_text(PRD)
    template_result = asyncio.run(TemplateCaseGenProvider().generate_cases(spec))
    observed: dict[str, Any] = {}
    secret = "sk-test-do-not-log"

    async def handler(request: httpx.Request) -> httpx.Response:
        raw_body = await request.aread()
        observed["url"] = str(request.url)
        observed["authorization"] = request.headers.get("authorization")
        observed["body"] = json.loads(raw_body)
        assert secret.encode() not in raw_body
        return httpx.Response(
            200,
            json=_completed_response(template_result.model_dump_json()),
        )

    provider = OpenAIResponsesCaseGenProvider(
        model="gpt-test",
        api_key=secret,
        base_url="https://api.openai.test",
        transport=httpx.MockTransport(handler),
    )
    result = asyncio.run(provider.generate_cases(spec))

    assert result == template_result
    assert observed["url"] == "https://api.openai.test/v1/responses"
    assert observed["authorization"] == f"Bearer {secret}"
    assert observed["body"]["store"] is False
    assert observed["body"]["text"]["format"]["type"] == "json_schema"
    assert observed["body"]["text"]["format"]["strict"] is True
    assert secret not in repr(provider)


def test_openai_provider_can_read_key_from_environment(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    spec = normalize_spec_text(PRD)
    template_result = asyncio.run(TemplateCaseGenProvider().generate_cases(spec))
    monkeypatch.setenv("OPENAI_API_KEY", "environment-test-key")

    async def handler(request: httpx.Request) -> httpx.Response:
        assert request.headers["authorization"] == "Bearer environment-test-key"
        return httpx.Response(200, json=_completed_response(template_result.model_dump_json()))

    provider = OpenAIResponsesCaseGenProvider(
        model="gpt-test",
        base_url="https://api.openai.test",
        transport=httpx.MockTransport(handler),
    )

    assert asyncio.run(provider.generate_cases(spec)) == template_result


def test_openai_provider_rejects_missing_key_before_transport(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    spec = normalize_spec_text(PRD)
    called = False
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)

    async def handler(request: httpx.Request) -> httpx.Response:
        nonlocal called
        called = True
        return httpx.Response(500)

    provider = OpenAIResponsesCaseGenProvider(
        model="gpt-test",
        base_url="https://api.openai.test",
        transport=httpx.MockTransport(handler),
    )

    with pytest.raises(CaseGenProviderError, match="OPENAI_API_KEY"):
        asyncio.run(provider.generate_cases(spec))
    assert called is False


@pytest.mark.parametrize(
    "response_payload, message",
    [
        ({"status": "incomplete", "output": []}, "did not complete"),
        (
            {
                "status": "completed",
                "output": [
                    {
                        "type": "message",
                        "content": [{"type": "refusal", "refusal": "mock refusal"}],
                    }
                ],
            },
            "refused",
        ),
        (_completed_response("not json"), "failed the CaseGen schema"),
    ],
)
def test_openai_provider_rejects_non_successful_structured_output(
    response_payload: dict[str, Any],
    message: str,
) -> None:
    spec = normalize_spec_text(PRD)

    async def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=response_payload)

    provider = OpenAIResponsesCaseGenProvider(
        model="gpt-test",
        api_key="test-key",
        base_url="https://api.openai.test",
        transport=httpx.MockTransport(handler),
    )

    with pytest.raises(CaseGenProviderError, match=message):
        asyncio.run(provider.generate_cases(spec))


def test_openai_http_error_never_echoes_secret_or_response_body() -> None:
    spec = normalize_spec_text(PRD)
    secret = "sk-secret-sentinel"

    async def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(401, text=f"bad key {secret}")

    provider = OpenAIResponsesCaseGenProvider(
        model="gpt-test",
        api_key=secret,
        base_url="https://api.openai.test",
        transport=httpx.MockTransport(handler),
    )

    with pytest.raises(CaseGenProviderError) as captured:
        asyncio.run(provider.generate_cases(spec))
    assert "HTTP 401" in str(captured.value)
    assert secret not in str(captured.value)


def test_openai_provider_rejects_non_https_base_url() -> None:
    with pytest.raises(ValueError, match="HTTPS"):
        OpenAIResponsesCaseGenProvider(
            model="gpt-test",
            api_key="test-key",
            base_url="http://api.openai.test",
        )
