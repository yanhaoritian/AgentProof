"""OpenAI Responses adapter for the semantic Judge.

The HTTP transport is injectable so tests never contact a real API.  The
adapter requests strict Structured Outputs, exposes no tools to the model, and
retries schema/evidence validation exactly once before returning an explicit
``EVALUATOR_ERROR`` abstention.
"""

from __future__ import annotations

import copy
import json
from collections.abc import Mapping
from typing import Any
from urllib.parse import urlsplit

import httpx
from pydantic import ValidationError

from agentproof.adapters.judges.base import (
    JUDGE_PROMPT_SHA256,
    JUDGE_SYSTEM_PROMPT,
    JudgeDecision,
    JudgeRequest,
    JudgeRunResult,
    JudgeRunStatus,
    abstain_decision,
    make_evaluator_fingerprint,
    make_judge_cache_key,
    render_judge_input,
    sha256_json,
    validate_decision_for_request,
)


DEFAULT_OPENAI_RESPONSES_BASE_URL = "https://api.openai.com"
_RESPONSES_PATH = "/v1/responses"
_TEMPERATURE = 0.0


class _TransportFailure(RuntimeError):
    def __init__(self, code: str, detail: str) -> None:
        super().__init__(detail)
        self.code = code
        self.detail = detail


class _InvalidJudgeOutput(ValueError):
    pass


def _strict_object_schema(node: Any) -> None:
    if isinstance(node, dict):
        node.pop("default", None)
        properties = node.get("properties")
        if isinstance(properties, dict):
            node["type"] = "object"
            node["additionalProperties"] = False
            node["required"] = list(properties)
        for value in node.values():
            _strict_object_schema(value)
    elif isinstance(node, list):
        for item in node:
            _strict_object_schema(item)


def judge_output_json_schema() -> dict[str, Any]:
    """Return an isolated strict schema for Responses ``text.format``."""

    schema = copy.deepcopy(JudgeDecision.model_json_schema())
    _strict_object_schema(schema)
    return schema


def normalize_openai_responses_base_url(value: str) -> str:
    """Return the exact HTTPS base URL shared by descriptor and runtime."""

    parsed = urlsplit(value)
    if parsed.scheme.lower() != "https":
        raise ValueError("OpenAI base_url must use HTTPS")
    if not parsed.hostname or parsed.username is not None or parsed.password is not None:
        raise ValueError("OpenAI base_url must contain a host and no user information")
    if parsed.query or parsed.fragment:
        raise ValueError("OpenAI base_url must not contain a query or fragment")
    try:
        host = parsed.hostname.encode("idna").decode("ascii").lower()
        port = parsed.port
    except (UnicodeError, ValueError) as exc:
        raise ValueError("OpenAI base_url contains an invalid host or port") from exc
    authority_host = f"[{host}]" if ":" in host else host
    authority = authority_host if port in {None, 443} else f"{authority_host}:{port}"
    path = parsed.path.rstrip("/")
    return f"https://{authority}{path}"


def openai_responses_endpoint_sha256(base_url: str) -> str:
    normalized = normalize_openai_responses_base_url(base_url)
    return sha256_json(
        {
            "adapter_contract": "agentproof-openai-responses-judge-v1",
            "base_url": normalized,
            "responses_path": _RESPONSES_PATH,
        }
    )


def openai_responses_evaluator_fingerprint(*, model: str, base_url: str) -> str:
    normalized_model = model.strip()
    if not normalized_model:
        raise ValueError("Judge model must not be empty")
    schema_sha256 = sha256_json(judge_output_json_schema())
    return make_evaluator_fingerprint(
        provider="openai_responses",
        model=normalized_model,
        temperature=_TEMPERATURE,
        schema_sha256=schema_sha256,
        provider_endpoint_sha256=openai_responses_endpoint_sha256(base_url),
    )


class OpenAIResponsesJudgeProvider:
    """Evaluate one semantic criterion through Responses Structured Outputs."""

    def __init__(
        self,
        *,
        model: str,
        api_key: str,
        base_url: str = DEFAULT_OPENAI_RESPONSES_BASE_URL,
        timeout_seconds: float = 60.0,
        max_output_tokens: int = 2_000,
        max_response_bytes: int = 262_144,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        if not model.strip():
            raise ValueError("Judge model must not be empty")
        if not api_key.strip():
            raise ValueError("OpenAI API key must not be empty")
        if "\r" in api_key or "\n" in api_key:
            raise ValueError("OpenAI API key contains invalid header characters")
        if timeout_seconds <= 0:
            raise ValueError("timeout_seconds must be positive")
        if max_output_tokens <= 0:
            raise ValueError("max_output_tokens must be positive")
        if max_response_bytes <= 0:
            raise ValueError("max_response_bytes must be positive")

        self._model = model.strip()
        self._api_key = api_key.strip()
        self._base_url = normalize_openai_responses_base_url(base_url)
        self._timeout = httpx.Timeout(timeout_seconds)
        self._max_output_tokens = max_output_tokens
        self._max_response_bytes = max_response_bytes
        self._transport = transport
        self._schema = judge_output_json_schema()
        self._schema_sha256 = sha256_json(self._schema)
        self._provider_endpoint_sha256 = openai_responses_endpoint_sha256(
            self._base_url
        )
        self._fingerprint = openai_responses_evaluator_fingerprint(
            model=self._model,
            base_url=self._base_url,
        )

    def __repr__(self) -> str:
        return (
            f"{type(self).__name__}(model={self._model!r}, "
            f"base_url={self._base_url!r}, api_key=<redacted>)"
        )

    @property
    def prompt_sha256(self) -> str:
        return JUDGE_PROMPT_SHA256

    @property
    def evaluator_fingerprint(self) -> str:
        return self._fingerprint

    @property
    def provider_endpoint_sha256(self) -> str:
        return self._provider_endpoint_sha256

    def _request_payload(
        self,
        request: JudgeRequest,
        *,
        schema_retry: bool,
    ) -> dict[str, Any]:
        return {
            "model": self._model,
            "input": [
                {"role": "system", "content": JUDGE_SYSTEM_PROMPT},
                {
                    "role": "user",
                    "content": render_judge_input(request, schema_retry=schema_retry),
                },
            ],
            "text": {
                "format": {
                    "type": "json_schema",
                    "name": "agentproof_semantic_judge",
                    "description": "AgentProof semantic-only 0-4 Judge decision",
                    "strict": True,
                    "schema": copy.deepcopy(self._schema),
                }
            },
            "temperature": _TEMPERATURE,
            "max_output_tokens": self._max_output_tokens,
            "tools": [],
            "store": False,
        }

    async def _post_json(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        headers = {
            "Authorization": f"Bearer {self._api_key}",
            "Content-Type": "application/json",
        }
        try:
            async with httpx.AsyncClient(
                base_url=self._base_url,
                timeout=self._timeout,
                follow_redirects=False,
                trust_env=False,
                transport=self._transport,
            ) as client:
                async with client.stream(
                    "POST",
                    _RESPONSES_PATH,
                    headers=headers,
                    json=dict(payload),
                ) as response:
                    if response.status_code < 200 or response.status_code >= 300:
                        raise _TransportFailure(
                            "OPENAI_HTTP_ERROR",
                            f"OpenAI Responses API returned HTTP {response.status_code}",
                        )
                    declared_length = response.headers.get("content-length")
                    if declared_length is not None:
                        try:
                            if int(declared_length) > self._max_response_bytes:
                                raise _TransportFailure(
                                    "OPENAI_RESPONSE_TOO_LARGE",
                                    "OpenAI Responses API response exceeded the size limit",
                                )
                        except ValueError:
                            raise _TransportFailure(
                                "OPENAI_INVALID_CONTENT_LENGTH",
                                "OpenAI Responses API returned invalid content length",
                            ) from None
                    chunks: list[bytes] = []
                    received = 0
                    async for chunk in response.aiter_bytes():
                        received += len(chunk)
                        if received > self._max_response_bytes:
                            raise _TransportFailure(
                                "OPENAI_RESPONSE_TOO_LARGE",
                                "OpenAI Responses API response exceeded the size limit",
                            )
                        chunks.append(chunk)
        except _TransportFailure:
            raise
        except httpx.TimeoutException:
            raise _TransportFailure(
                "OPENAI_TIMEOUT",
                "OpenAI Responses API request timed out",
            ) from None
        except httpx.HTTPError:
            raise _TransportFailure(
                "OPENAI_TRANSPORT_ERROR",
                "OpenAI Responses API transport failed",
            ) from None

        try:
            decoded = json.loads(b"".join(chunks))
        except (UnicodeDecodeError, json.JSONDecodeError):
            raise _TransportFailure(
                "OPENAI_INVALID_RESPONSE_JSON",
                "OpenAI Responses API returned an invalid response object",
            ) from None
        if not isinstance(decoded, dict):
            raise _TransportFailure(
                "OPENAI_INVALID_RESPONSE_JSON",
                "OpenAI Responses API returned an invalid response object",
            )
        return decoded

    @staticmethod
    def _extract_output_text(response: Mapping[str, Any]) -> str:
        if response.get("status") != "completed":
            raise _InvalidJudgeOutput("OpenAI Judge response was not completed")
        text_parts: list[str] = []
        output = response.get("output")
        if isinstance(output, list):
            for item in output:
                if not isinstance(item, dict) or item.get("type") != "message":
                    continue
                content = item.get("content")
                if not isinstance(content, list):
                    continue
                for part in content:
                    if not isinstance(part, dict):
                        continue
                    if part.get("type") == "refusal":
                        raise _InvalidJudgeOutput("OpenAI Judge refused the request")
                    if part.get("type") == "output_text" and isinstance(part.get("text"), str):
                        text_parts.append(part["text"])
        if not text_parts and isinstance(response.get("output_text"), str):
            text_parts.append(response["output_text"])
        if not text_parts:
            raise _InvalidJudgeOutput("OpenAI Judge returned no structured output")
        return "".join(text_parts)

    def _error_result(
        self,
        request: JudgeRequest,
        *,
        attempts: int,
        code: str,
        detail: str,
    ) -> JudgeRunResult:
        return JudgeRunResult(
            status=JudgeRunStatus.EVALUATOR_ERROR,
            decision=abstain_decision(
                request.criterion.criterion_id,
                "Judge 评估失败，已 abstain 并需要人工复核。",
            ),
            attempts=attempts,
            prompt_sha256=self.prompt_sha256,
            evaluator_fingerprint=self.evaluator_fingerprint,
            cache_key=make_judge_cache_key(request, self.evaluator_fingerprint),
            evaluator_error_code=code,
            evaluator_error_detail=detail,
        )

    async def evaluate(self, request: JudgeRequest) -> JudgeRunResult:
        cache_key = make_judge_cache_key(request, self.evaluator_fingerprint)
        if not request.has_evidence:
            return JudgeRunResult(
                status=JudgeRunStatus.SUCCEEDED,
                decision=abstain_decision(
                    request.criterion.criterion_id,
                    "没有冻结来源或 Trace 证据，Judge 必须 abstain。",
                ),
                attempts=0,
                prompt_sha256=self.prompt_sha256,
                evaluator_fingerprint=self.evaluator_fingerprint,
                cache_key=cache_key,
            )

        for attempt in (1, 2):
            try:
                response = await self._post_json(
                    self._request_payload(request, schema_retry=attempt == 2)
                )
            except _TransportFailure as exc:
                return self._error_result(
                    request,
                    attempts=attempt,
                    code=exc.code,
                    detail=exc.detail,
                )

            try:
                output_text = self._extract_output_text(response)
                decision = JudgeDecision.model_validate_json(output_text)
                decision = validate_decision_for_request(decision, request)
            except (ValidationError, ValueError, _InvalidJudgeOutput):
                if attempt == 1:
                    continue
                return self._error_result(
                    request,
                    attempts=2,
                    code="INVALID_JUDGE_OUTPUT",
                    detail="Judge output failed schema or evidence validation twice",
                )

            return JudgeRunResult(
                status=JudgeRunStatus.SUCCEEDED,
                decision=decision,
                attempts=attempt,
                prompt_sha256=self.prompt_sha256,
                evaluator_fingerprint=self.evaluator_fingerprint,
                cache_key=cache_key,
            )

        raise AssertionError("unreachable Judge retry state")


__all__ = [
    "DEFAULT_OPENAI_RESPONSES_BASE_URL",
    "OpenAIResponsesJudgeProvider",
    "judge_output_json_schema",
    "normalize_openai_responses_base_url",
    "openai_responses_endpoint_sha256",
    "openai_responses_evaluator_fingerprint",
]
