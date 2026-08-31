"""Single-call Responses-compatible source review; no tools and no retries."""

from __future__ import annotations

import asyncio
import copy
import hashlib
import json
import re
from typing import Any

import httpx

from agentproof.adapters.judges.openai_responses import normalize_openai_responses_base_url
from agentproof.config import Settings
from agentproof.security.source_archive import contains_sensitive_source
from agentproof.services.source_review import (
    SOURCE_REVIEW_PROMPT_SHA256,
    SOURCE_REVIEW_VERSION,
    SourceReviewError,
    SourceReviewProvider,
    SourceReviewRequest,
    SourceReviewResponse,
    parse_source_review_output,
    serialize_source_review_request,
    source_review_output_json_schema,
)


_RESPONSES_PATH = "/v1/responses"


def _sha256(value: Any) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def _descriptor(*, mode: str, model: str, base_url: str) -> dict[str, Any]:
    if mode == "template":
        provider, model, endpoint = "unavailable", "NOT_CONFIGURED", None
    elif mode == "openai":
        try:
            normalized = normalize_openai_responses_base_url(base_url)
            if (
                not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.:/-]{0,199}", model)
                or contains_sensitive_source(model)
            ):
                raise ValueError("invalid model")
        except (ValueError, TypeError, AttributeError):
            raise SourceReviewError("SOURCE_REVIEW_CONFIGURATION") from None
        provider = "openai_responses"
        endpoint = _sha256({"base_url": normalized, "path": _RESPONSES_PATH})
    else:
        raise SourceReviewError("SOURCE_REVIEW_CONFIGURATION")
    result: dict[str, Any] = {
        "provider": provider,
        "model": model,
        "prompt_version": SOURCE_REVIEW_VERSION,
        "prompt_sha256": SOURCE_REVIEW_PROMPT_SHA256,
        "schema_sha256": _sha256(source_review_output_json_schema()),
        "provider_endpoint_sha256": endpoint,
        "temperature": 0,
        "tools": [],
        "store": False,
    }
    return {**result, "evaluator_fingerprint": _sha256(result)}


def build_source_review_descriptor(settings: Settings) -> dict[str, Any]:
    """Public identity; never dereferences Settings.openai_api_key."""
    return _descriptor(
        mode=settings.control_evaluator_mode,
        model=settings.control_evaluator_model.strip(),
        base_url=settings.control_evaluator_base_url,
    )


class UnavailableSourceReviewProvider:
    def __init__(self, descriptor: dict[str, Any], *, code: str = "SOURCE_REVIEW_UNAVAILABLE") -> None:
        self._descriptor = copy.deepcopy(descriptor)
        self._code = code

    @property
    def descriptor(self) -> dict[str, Any]:
        return copy.deepcopy(self._descriptor)

    async def review(self, request: SourceReviewRequest) -> SourceReviewResponse:
        raise SourceReviewError(self._code)


class OpenAIResponsesSourceReviewProvider:
    def __init__(
        self, *, model: str, api_key: str, base_url: str = "https://api.openai.com",
        timeout_seconds: float = 60.0, max_response_bytes: int = 262_144,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self._descriptor = _descriptor(mode="openai", model=model, base_url=base_url)
        if (
            not api_key or not api_key.strip() or not api_key.isascii()
            or any(ord(char) < 32 or ord(char) == 127 for char in api_key)
            or not 0 < timeout_seconds <= 60
            or not 1 <= max_response_bytes <= 262_144
        ):
            raise SourceReviewError("SOURCE_REVIEW_CONFIGURATION")
        self._model = model
        self._api_key = api_key.strip()
        self._base_url = normalize_openai_responses_base_url(base_url)
        self._timeout_seconds = timeout_seconds
        self._max_response_bytes = max_response_bytes
        self._transport = transport

    def __repr__(self) -> str:
        return f"{type(self).__name__}(provider=openai_responses, api_key=<redacted>)"

    @property
    def descriptor(self) -> dict[str, Any]:
        return copy.deepcopy(self._descriptor)

    async def _post(self, body: bytes) -> dict[str, Any]:
        chunks: list[bytes] = []
        try:
            async with asyncio.timeout(self._timeout_seconds):
                async with httpx.AsyncClient(
                    base_url=self._base_url,
                    timeout=httpx.Timeout(self._timeout_seconds),
                    trust_env=False, follow_redirects=False, transport=self._transport,
                ) as client:
                    async with client.stream(
                        "POST", _RESPONSES_PATH, content=body,
                        headers={"Authorization": f"Bearer {self._api_key}", "Content-Type": "application/json"},
                    ) as response:
                        if not 200 <= response.status_code < 300:
                            raise SourceReviewError("SOURCE_REVIEW_HTTP_ERROR")
                        declared = response.headers.get("content-length")
                        if declared is not None:
                            if not declared.isascii() or not declared.isdigit():
                                raise SourceReviewError("SOURCE_REVIEW_INVALID_RESPONSE")
                            if int(declared) > self._max_response_bytes:
                                raise SourceReviewError("SOURCE_REVIEW_RESPONSE_TOO_LARGE")
                        received = 0
                        async for chunk in response.aiter_bytes():
                            received += len(chunk)
                            if received > self._max_response_bytes:
                                raise SourceReviewError("SOURCE_REVIEW_RESPONSE_TOO_LARGE")
                            chunks.append(chunk)
        except SourceReviewError:
            raise
        except (httpx.TimeoutException, TimeoutError):
            raise SourceReviewError("SOURCE_REVIEW_TIMEOUT") from None
        except (httpx.HTTPError, UnicodeError, ValueError):
            raise SourceReviewError("SOURCE_REVIEW_TRANSPORT_ERROR") from None
        try:
            decoded = json.loads(b"".join(chunks))
        except (ValueError, UnicodeError, RecursionError):
            raise SourceReviewError("SOURCE_REVIEW_INVALID_RESPONSE") from None
        if not isinstance(decoded, dict):
            raise SourceReviewError("SOURCE_REVIEW_INVALID_RESPONSE")
        return decoded

    @staticmethod
    def _extract_text(response: dict[str, Any]) -> str:
        if response.get("error") is not None:
            raise SourceReviewError("SOURCE_REVIEW_INVALID_RESPONSE")
        if response.get("status") != "completed":
            raise SourceReviewError("SOURCE_REVIEW_INCOMPLETE")
        text_parts: list[str] = []
        output = response.get("output")
        if output is not None:
            if not isinstance(output, list):
                raise SourceReviewError("SOURCE_REVIEW_INVALID_RESPONSE")
            for item in output:
                if not isinstance(item, dict):
                    raise SourceReviewError("SOURCE_REVIEW_INVALID_RESPONSE")
                if item.get("type") == "reasoning":
                    # Private reasoning is never persisted or passed to the report.
                    continue
                if item.get("type") != "message":
                    raise SourceReviewError("SOURCE_REVIEW_TOOL_OUTPUT")
                if item.get("role", "assistant") != "assistant":
                    raise SourceReviewError("SOURCE_REVIEW_INVALID_RESPONSE")
                content = item.get("content")
                if not isinstance(content, list):
                    raise SourceReviewError("SOURCE_REVIEW_INVALID_RESPONSE")
                for part in content:
                    if not isinstance(part, dict):
                        raise SourceReviewError("SOURCE_REVIEW_INVALID_RESPONSE")
                    if part.get("type") == "refusal":
                        raise SourceReviewError("SOURCE_REVIEW_REFUSED")
                    if part.get("type") != "output_text" or not isinstance(part.get("text"), str):
                        raise SourceReviewError("SOURCE_REVIEW_INVALID_RESPONSE")
                    text_parts.append(part["text"])
        # Keep the repository's minimal compatible-gateway contract, but do not
        # let it mask a refusal/tool item because those were rejected above.
        if not text_parts and isinstance(response.get("output_text"), str):
            text_parts.append(response["output_text"])
        if not text_parts:
            raise SourceReviewError("SOURCE_REVIEW_INVALID_RESPONSE")
        return "".join(text_parts)

    async def review(self, request: SourceReviewRequest) -> SourceReviewResponse:
        body = serialize_source_review_request(request, model=self._model)
        response = await self._post(body)
        output_text = self._extract_text(response)
        usage = response.get("usage")
        input_tokens = output_tokens = None
        if isinstance(usage, dict):
            raw_input, raw_output = usage.get("input_tokens"), usage.get("output_tokens")
            if type(raw_input) is int and 0 <= raw_input <= 1_000_000_000:
                input_tokens = raw_input
            if type(raw_output) is int and 0 <= raw_output <= 1_000_000_000:
                output_tokens = raw_output
        return parse_source_review_output(
            output_text, request, usage_input_tokens=input_tokens, usage_output_tokens=output_tokens,
        )


def build_source_review_provider(settings: Settings) -> SourceReviewProvider:
    try:
        descriptor = build_source_review_descriptor(settings)
    except SourceReviewError:
        # Optional source review must not crash the existing control worker.
        # Do not retain malformed model/endpoint input in fallback metadata.
        fallback = _descriptor(mode="template", model="NOT_CONFIGURED", base_url="https://api.openai.com")
        return UnavailableSourceReviewProvider(fallback, code="SOURCE_REVIEW_CONFIGURATION")
    if descriptor["provider"] == "unavailable" or settings.app_role != "worker-control":
        return UnavailableSourceReviewProvider(descriptor)
    try:
        runtime = _descriptor(
            mode=settings.control_evaluator_mode, model=settings.control_evaluator_model.strip(),
            base_url=settings.openai_base_url,
        )
    except SourceReviewError:
        return UnavailableSourceReviewProvider(descriptor, code="SOURCE_REVIEW_CONFIGURATION")
    if runtime != descriptor:
        return UnavailableSourceReviewProvider(descriptor, code="SOURCE_REVIEW_DESCRIPTOR_MISMATCH")
    key = settings.openai_api_key
    if key is None:
        return UnavailableSourceReviewProvider(descriptor)
    try:
        return OpenAIResponsesSourceReviewProvider(
            model=settings.control_evaluator_model.strip(), api_key=key.get_secret_value(),
            base_url=settings.openai_base_url,
        )
    except SourceReviewError:
        return UnavailableSourceReviewProvider(descriptor, code="SOURCE_REVIEW_CONFIGURATION")
