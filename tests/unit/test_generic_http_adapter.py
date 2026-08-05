from __future__ import annotations

import json
from uuid import UUID

import httpx
import pytest
from pydantic import ValidationError

from agentproof.adapters.targets.base import (
    CanonicalCase,
    CanonicalMessage,
    DeliveryStatus,
    InvocationContext,
)
from agentproof.adapters.targets.generic_http import (
    GenericHttpAdapter,
    GenericHttpAdapterError,
    GenericHttpConfig,
    HttpMappingPreset,
    HttpMethod,
    build_request_document,
)
from agentproof.security.ssrf import TargetUrlPolicy


PUBLIC_IP = "93.184.216.34"
SECRET = "sk-proj-not-for-logs-123456789"


async def public_resolver(_host: str, _port: int) -> tuple[str, ...]:
    return (PUBLIC_IP,)


def canonical_case() -> CanonicalCase:
    return CanonicalCase(
        stable_key="rag_answer_001",
        session_id="case-session",
        messages=[
            CanonicalMessage(role="system", content="Use the frozen fixture."),
            CanonicalMessage(role="user", content="退款期限是多少？"),
        ],
        fixture_refs=["docs-v3"],
    )


def invocation_context() -> InvocationContext:
    return InvocationContext(
        run_id=UUID("00000000-0000-0000-0000-000000000011"),
        case_id="rag_answer_001",
        session_id="run-session",
        idempotency_key=UUID("00000000-0000-0000-0000-000000000022"),
        trace_id=UUID("00000000-0000-0000-0000-000000000033"),
    )


def policy() -> TargetUrlPolicy:
    return TargetUrlPolicy(allowed_hosts=frozenset({"target.example"}))


def canonical_response() -> dict[str, object]:
    return {
        "answer": "退款申请可在付款后 14 天内提交。",
        "structured_output": {"eligible_days": 14},
        "citations": [{"doc_id": "doc-refund", "chunk_id": "chunk-policy", "page": 2}],
        "tool_calls": [
            {
                "call_id": "call-1",
                "name": "search_docs",
                "arguments": {"query": "退款期限"},
                "status": "success",
            }
        ],
        "retrieved_documents": [
            {
                "doc_id": "doc-refund",
                "chunk_id": "chunk-policy",
                "content_excerpt": "付款后 14 天内可申请退款。",
                "document_sha256": "a" * 64,
                "score": 0.95,
                "rank": 1,
            }
        ],
        "trace": [],
        "usage": {"input_tokens": 9, "output_tokens": 12},
        "model": "synthetic-v1",
    }


def test_canonical_preset_builds_only_declared_contract_fields() -> None:
    config = GenericHttpConfig(url="https://target.example/agentproof/invoke")

    document = build_request_document(config, canonical_case(), invocation_context())

    assert document == {
        "session_id": "run-session",
        "messages": [
            {"role": "system", "content": "Use the frozen fixture."},
            {"role": "user", "content": "退款期限是多少？"},
        ],
        "fixture_refs": ["docs-v3"],
        "trace_requested": True,
        "test_mode": True,
    }


@pytest.mark.parametrize(
    "request_mapping",
    [
        {"/input": "case.__class__"},
        {"/input": "{{ case.messages }}"},
        {"/input": "__import__('os')"},
    ],
)
def test_request_mapping_rejects_dynamic_expressions(
    request_mapping: dict[str, str],
) -> None:
    with pytest.raises(ValidationError):
        GenericHttpConfig(
            url="https://target.example/invoke",
            preset=HttpMappingPreset.CUSTOM,
            request_mapping=request_mapping,
            response_mapping={"answer": "/answer"},
        )


@pytest.mark.parametrize(
    "path",
    [
        "$..answer",
        "$.items[*]",
        "$.items[?(@.ok)]",
        "$.items[(@.length-1)]",
        "__import__('os')",
    ],
)
def test_response_mapping_rejects_executable_or_unbounded_jsonpath(path: str) -> None:
    with pytest.raises(ValidationError):
        GenericHttpConfig(
            url="https://target.example/invoke",
            preset=HttpMappingPreset.CUSTOM,
            request_mapping={"/input": "case.last_user_message"},
            response_mapping={"answer": path},
        )


@pytest.mark.asyncio
async def test_canonical_http_invocation_maps_response_and_contract_headers() -> None:
    seen: dict[str, object] = {}

    async def handle(request: httpx.Request) -> httpx.Response:
        seen["method"] = request.method
        seen["url"] = str(request.url)
        seen["headers"] = dict(request.headers)
        seen["sni_hostname"] = request.extensions.get("sni_hostname")
        seen["json"] = json.loads(request.content)
        return httpx.Response(200, json=canonical_response())

    adapter = GenericHttpAdapter(
        GenericHttpConfig(url="https://target.example/agentproof/invoke"),
        url_policy=policy(),
        resolver=public_resolver,
        transport=httpx.MockTransport(handle),
    )

    result = await adapter.invoke(canonical_case(), invocation_context())

    assert seen["method"] == "POST"
    assert seen["url"] == f"https://{PUBLIC_IP}/agentproof/invoke"
    assert seen["json"]["test_mode"] is True  # type: ignore[index]
    headers = seen["headers"]
    assert isinstance(headers, dict)
    assert headers["host"] == "target.example"
    assert seen["sni_hostname"] == "target.example"
    assert headers["idempotency-key"] == "00000000-0000-0000-0000-000000000022"
    assert headers["x-agentproof-run-id"] == "00000000-0000-0000-0000-000000000011"
    assert headers["x-agentproof-case-id"] == "rag_answer_001"
    assert result.final_text.startswith("退款申请")
    assert result.structured_output == {"eligible_days": 14}
    assert result.tool_calls[0].name == "search_docs"
    assert result.retrieved_documents[0].chunk_id == "chunk-policy"
    assert result.citations[0].page == 2
    assert result.usage.total_tokens == 21
    assert result.delivery_status is DeliveryStatus.DELIVERED
    assert result.http_status == 200
    assert json.loads(result.raw_response_bytes)["model"] == "synthetic-v1"


@pytest.mark.asyncio
async def test_openai_chat_preset_maps_content_tool_calls_and_usage() -> None:
    async def handle(request: httpx.Request) -> httpx.Response:
        assert json.loads(request.content) == {
            "messages": [
                {"role": "system", "content": "Use the frozen fixture."},
                {"role": "user", "content": "退款期限是多少？"},
            ]
        }
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "message": {
                            "content": "已查询。",
                            "tool_calls": [
                                {
                                    "id": "call-openai-1",
                                    "type": "function",
                                    "function": {
                                        "name": "search_docs",
                                        "arguments": '{"query":"退款"}',
                                    },
                                }
                            ],
                        }
                    }
                ],
                "usage": {"prompt_tokens": 4, "completion_tokens": 2},
                "model": "openai-style-local",
            },
        )

    adapter = GenericHttpAdapter(
        GenericHttpConfig(
            url="https://target.example/chat/completions",
            preset=HttpMappingPreset.OPENAI_CHAT,
        ),
        url_policy=policy(),
        resolver=public_resolver,
        transport=httpx.MockTransport(handle),
    )

    result = await adapter.invoke(canonical_case(), invocation_context())

    assert result.final_text == "已查询。"
    assert result.tool_calls[0].arguments == {"query": "退款"}
    assert result.tool_calls[0].status == "pending"
    assert result.usage.input_tokens == 4
    assert result.usage.output_tokens == 2


@pytest.mark.asyncio
async def test_custom_mapping_supports_restricted_jsonpath_and_get() -> None:
    async def handle(request: httpx.Request) -> httpx.Response:
        assert request.method == "GET"
        assert request.url.params["q"] == "退款期限是多少？"
        return httpx.Response(200, json={"data": [{"text": "mapped"}]})

    config = GenericHttpConfig(
        url="https://target.example/query",
        method=HttpMethod.GET,
        preset=HttpMappingPreset.CUSTOM,
        request_mapping={"/q": "case.last_user_message"},
        response_mapping={"answer": '$.data[0]["text"]'},
    )
    adapter = GenericHttpAdapter(
        config,
        url_policy=policy(),
        resolver=public_resolver,
        transport=httpx.MockTransport(handle),
    )

    result = await adapter.invoke(canonical_case(), invocation_context())

    assert result.final_text == "mapped"
    assert result.usage.total_tokens is None
    assert result.usage.model_dump(mode="json", exclude_none=True) == {}


@pytest.mark.asyncio
async def test_sse_uses_last_complete_json_event() -> None:
    async def handle(_request: httpx.Request) -> httpx.Response:
        body = b'data: {"answer":"partial"}\n\ndata: {"answer":"final"}\n\ndata: [DONE]\n'
        return httpx.Response(200, content=body, headers={"Content-Type": "text/event-stream"})

    adapter = GenericHttpAdapter(
        GenericHttpConfig(
            url="https://target.example/stream",
            preset=HttpMappingPreset.GENERIC_ANSWER,
        ),
        url_policy=policy(),
        resolver=public_resolver,
        transport=httpx.MockTransport(handle),
    )

    result = await adapter.invoke(canonical_case(), invocation_context())

    assert result.final_text == "final"


@pytest.mark.asyncio
async def test_redirect_is_never_followed() -> None:
    calls = 0

    async def handle(_request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(302, headers={"Location": "http://169.254.169.254/latest"})

    adapter = GenericHttpAdapter(
        GenericHttpConfig(url="https://target.example/invoke"),
        url_policy=policy(),
        resolver=public_resolver,
        transport=httpx.MockTransport(handle),
    )

    with pytest.raises(GenericHttpAdapterError) as exc_info:
        await adapter.invoke(canonical_case(), invocation_context())

    assert calls == 1
    assert exc_info.value.code == "redirect_forbidden"
    assert "169.254" not in str(exc_info.value)
    assert exc_info.value.delivery_status is DeliveryStatus.DELIVERED


@pytest.mark.asyncio
async def test_declared_and_streamed_response_size_limits_are_enforced() -> None:
    async def declared(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=b"{}", headers={"Content-Length": "100"})

    config = GenericHttpConfig(
        url="https://target.example/invoke",
        max_response_bytes=16,
    )
    declared_adapter = GenericHttpAdapter(
        config,
        url_policy=policy(),
        resolver=public_resolver,
        transport=httpx.MockTransport(declared),
    )
    with pytest.raises(GenericHttpAdapterError) as exc_info:
        await declared_adapter.invoke(canonical_case(), invocation_context())
    assert exc_info.value.code == "response_too_large"

    class AsyncChunks(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield b"x" * 8
            yield b"x" * 9

        async def aclose(self) -> None:
            return None

    async def streamed(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, stream=AsyncChunks())

    streamed_adapter = GenericHttpAdapter(
        config,
        url_policy=policy(),
        resolver=public_resolver,
        transport=httpx.MockTransport(streamed),
    )
    with pytest.raises(GenericHttpAdapterError) as exc_info:
        await streamed_adapter.invoke(canonical_case(), invocation_context())
    assert exc_info.value.code == "response_too_large"


@pytest.mark.asyncio
async def test_url_is_revalidated_before_each_invocation_for_dns_rebinding() -> None:
    resolutions = iter([(PUBLIC_IP,), ("127.0.0.1",)])
    requests = 0

    async def changing_resolver(_host: str, _port: int) -> tuple[str, ...]:
        return next(resolutions)

    async def handle(_request: httpx.Request) -> httpx.Response:
        nonlocal requests
        requests += 1
        return httpx.Response(200, json=canonical_response())

    adapter = GenericHttpAdapter(
        GenericHttpConfig(url="https://target.example/invoke"),
        url_policy=policy(),
        resolver=changing_resolver,
        transport=httpx.MockTransport(handle),
    )
    await adapter.validate()  # save-time validation

    with pytest.raises(GenericHttpAdapterError) as exc_info:
        await adapter.invoke(canonical_case(), invocation_context())

    assert exc_info.value.code == "target_url_non_public_address"
    assert exc_info.value.delivery_status is DeliveryStatus.FAILED_BEFORE_SEND
    assert requests == 0


@pytest.mark.asyncio
async def test_validated_address_is_pinned_at_transport_boundary() -> None:
    resolver_calls = 0
    seen: dict[str, object] = {}

    async def resolver_that_would_rebind(_host: str, _port: int) -> tuple[str, ...]:
        nonlocal resolver_calls
        resolver_calls += 1
        if resolver_calls == 1:
            return (PUBLIC_IP,)
        return ("127.0.0.1",)

    async def handle(request: httpx.Request) -> httpx.Response:
        seen["network_host"] = request.url.host
        seen["host_header"] = request.headers["Host"]
        seen["sni_hostname"] = request.extensions.get("sni_hostname")
        return httpx.Response(200, json=canonical_response())

    adapter = GenericHttpAdapter(
        GenericHttpConfig(url="https://target.example/invoke"),
        url_policy=policy(),
        resolver=resolver_that_would_rebind,
        transport=httpx.MockTransport(handle),
    )

    result = await adapter.invoke(canonical_case(), invocation_context())

    assert result.http_status == 200
    assert resolver_calls == 1
    assert seen == {
        "network_host": PUBLIC_IP,
        "host_header": "target.example",
        "sni_hostname": "target.example",
    }


@pytest.mark.asyncio
async def test_http_error_does_not_echo_sensitive_response_or_credentials() -> None:
    async def handle(request: httpx.Request) -> httpx.Response:
        assert request.headers["authorization"] == f"Bearer {SECRET}"
        return httpx.Response(500, text=f"failure Authorization: Bearer {SECRET}")

    adapter = GenericHttpAdapter(
        GenericHttpConfig(url="https://target.example/invoke"),
        url_policy=policy(),
        resolver=public_resolver,
        transport=httpx.MockTransport(handle),
        credential_headers={"Authorization": f"Bearer {SECRET}"},
    )

    with pytest.raises(GenericHttpAdapterError) as exc_info:
        await adapter.invoke(canonical_case(), invocation_context())

    assert exc_info.value.code == "target_http_error"
    assert SECRET not in str(exc_info.value)
    assert SECRET not in repr(adapter)
    assert "credentials=<redacted>" in repr(adapter)


@pytest.mark.asyncio
async def test_invalid_success_response_is_still_marked_delivered_without_body_echo() -> None:
    async def handle(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, text=f"not-json {SECRET}")

    adapter = GenericHttpAdapter(
        GenericHttpConfig(url="https://target.example/invoke"),
        url_policy=policy(),
        resolver=public_resolver,
        transport=httpx.MockTransport(handle),
    )

    with pytest.raises(GenericHttpAdapterError) as exc_info:
        await adapter.invoke(canonical_case(), invocation_context())

    assert exc_info.value.code == "invalid_json"
    assert exc_info.value.http_status == 200
    assert exc_info.value.delivery_status is DeliveryStatus.DELIVERED
    assert SECRET not in str(exc_info.value)


@pytest.mark.asyncio
async def test_healthcheck_only_validates_policy_and_discloses_missing_evidence() -> None:
    adapter = GenericHttpAdapter(
        GenericHttpConfig(url="https://target.example/invoke"),
        url_policy=policy(),
        resolver=public_resolver,
        transport=httpx.MockTransport(lambda _request: httpx.Response(500)),
    )

    result = await adapter.healthcheck()

    assert result.healthy is True
    assert result.evidence_level.value == "E0"
    assert result.latency_ms is None
    assert "connectivity" in result.missing_evidence


@pytest.mark.asyncio
async def test_timeout_is_safe_and_marks_ambiguous_delivery() -> None:
    async def handle(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout(f"read failed with {SECRET}", request=request)

    adapter = GenericHttpAdapter(
        GenericHttpConfig(url="https://target.example/invoke"),
        url_policy=policy(),
        resolver=public_resolver,
        transport=httpx.MockTransport(handle),
    )

    with pytest.raises(GenericHttpAdapterError) as exc_info:
        await adapter.invoke(canonical_case(), invocation_context())

    assert exc_info.value.code == "target_timeout"
    assert exc_info.value.delivery_status is DeliveryStatus.AMBIGUOUS
    assert SECRET not in str(exc_info.value)


@pytest.mark.asyncio
async def test_connect_timeout_is_safe_to_retry_as_failed_before_send() -> None:
    async def handle(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectTimeout(f"connect failed with {SECRET}", request=request)

    adapter = GenericHttpAdapter(
        GenericHttpConfig(url="https://target.example/invoke"),
        url_policy=policy(),
        resolver=public_resolver,
        transport=httpx.MockTransport(handle),
    )

    with pytest.raises(GenericHttpAdapterError) as exc_info:
        await adapter.invoke(canonical_case(), invocation_context())

    assert exc_info.value.code == "target_connect_timeout"
    assert exc_info.value.delivery_status is DeliveryStatus.FAILED_BEFORE_SEND
    assert SECRET not in str(exc_info.value)


@pytest.mark.asyncio
async def test_adapter_keeps_an_isolated_config_snapshot() -> None:
    config = GenericHttpConfig(
        url="https://target.example/invoke",
        headers={"X-Target-Version": "v1"},
    )

    async def handle(request: httpx.Request) -> httpx.Response:
        assert request.headers["x-target-version"] == "v1"
        return httpx.Response(200, json=canonical_response())

    adapter = GenericHttpAdapter(
        config,
        url_policy=policy(),
        resolver=public_resolver,
        transport=httpx.MockTransport(handle),
    )
    config.headers["X-Target-Version"] = "mutated"

    result = await adapter.invoke(canonical_case(), invocation_context())

    assert result.http_status == 200
