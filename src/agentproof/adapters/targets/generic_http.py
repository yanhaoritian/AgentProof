"""Declarative HTTP target adapter with a deliberately small mapping language."""

from __future__ import annotations

import asyncio
import json
import re
import time
from collections.abc import Mapping
from enum import StrEnum
from typing import Any, Literal

import httpx
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from agentproof.adapters.targets.base import (
    CanonicalCase,
    Citation,
    DeliveryStatus,
    EvidenceLevel,
    HealthResult,
    InvocationContext,
    InvocationResult,
    RetrievedDocument,
    ToolCall,
    TraceEvent,
    Usage,
    validate_trace_events,
)
from agentproof.security.ssrf import (
    Resolver,
    SSRFValidationError,
    TargetUrlPolicy,
    ValidatedTargetUrl,
    system_resolver,
    validate_credential_headers,
    validate_request_headers,
    validate_target_url,
)


_MAX_P0_RESPONSE_BYTES = 2_097_152
_MAX_P0_REQUEST_BYTES = 2_097_152
_SAFE_OBJECT_KEY = re.compile(r"^[A-Za-z_][A-Za-z0-9_.-]*$")
_MISSING = object()


class HttpMethod(StrEnum):
    GET = "GET"
    POST = "POST"


class HttpMappingPreset(StrEnum):
    GENERIC_ANSWER = "generic_answer"
    OPENAI_CHAT = "openai_chat"
    AGENTPROOF_CANONICAL = "agentproof_canonical"
    CUSTOM = "custom"


class RequestValueSource(StrEnum):
    """Finite source vocabulary; it cannot evaluate expressions or templates."""

    CASE_MESSAGES = "case.messages"
    CASE_LAST_USER_MESSAGE = "case.last_user_message"
    CASE_STABLE_KEY = "case.stable_key"
    CASE_FIXTURES = "case.fixtures"
    CASE_FIXTURE_REFS = "case.fixture_refs"
    CASE_TASK = "case.task"
    CONTEXT_SESSION_ID = "context.session_id"
    CONTEXT_RUN_ID = "context.run_id"
    CONTEXT_CASE_ID = "context.case_id"
    CONTEXT_TRACE_REQUESTED = "context.trace_requested"
    CONSTANT_TRUE = "constant.true"


_REQUEST_PRESETS: dict[HttpMappingPreset, dict[str, RequestValueSource]] = {
    HttpMappingPreset.GENERIC_ANSWER: {
        "/input": RequestValueSource.CASE_LAST_USER_MESSAGE,
    },
    HttpMappingPreset.OPENAI_CHAT: {
        "/messages": RequestValueSource.CASE_MESSAGES,
    },
    HttpMappingPreset.AGENTPROOF_CANONICAL: {
        "/session_id": RequestValueSource.CONTEXT_SESSION_ID,
        "/messages": RequestValueSource.CASE_MESSAGES,
        "/fixture_refs": RequestValueSource.CASE_FIXTURE_REFS,
        "/trace_requested": RequestValueSource.CONTEXT_TRACE_REQUESTED,
        "/test_mode": RequestValueSource.CONSTANT_TRUE,
    },
}

_RESPONSE_PRESETS: dict[HttpMappingPreset, dict[str, str]] = {
    HttpMappingPreset.GENERIC_ANSWER: {
        "answer": "/answer",
        "structured_output": "/structured_output",
        "citations": "/citations",
        "tool_calls": "/tool_calls",
        "retrieved_documents": "/retrieved_documents",
        "trace": "/trace",
        "usage": "/usage",
        "model": "/model",
    },
    HttpMappingPreset.OPENAI_CHAT: {
        "answer": "/choices/0/message/content",
        "tool_calls": "/choices/0/message/tool_calls",
        "usage": "/usage",
        "model": "/model",
    },
    HttpMappingPreset.AGENTPROOF_CANONICAL: {
        "answer": "/answer",
        "structured_output": "/structured_output",
        "citations": "/citations",
        "tool_calls": "/tool_calls",
        "retrieved_documents": "/retrieved_documents",
        "trace": "/trace",
        "usage": "/usage",
        "model": "/model",
    },
}

_RESPONSE_FIELDS = frozenset(
    {
        "answer",
        "structured_output",
        "citations",
        "tool_calls",
        "retrieved_documents",
        "trace",
        "usage",
        "model",
    }
)


class GenericHttpConfig(BaseModel):
    """Immutable P0 HTTP mapping snapshot.

    Mappings are data-only: target request locations are JSON Pointers and
    sources are enum values. Response paths are JSON Pointer or a restricted
    JSONPath subset (field/index access only).
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    url: str = Field(min_length=1, max_length=2048)
    method: HttpMethod = HttpMethod.POST
    preset: HttpMappingPreset = HttpMappingPreset.AGENTPROOF_CANONICAL
    request_mapping: dict[str, RequestValueSource] | None = None
    response_mapping: dict[str, str] | None = None
    headers: dict[str, str] = Field(default_factory=dict)
    connect_timeout_seconds: float = Field(default=5.0, gt=0, le=30)
    read_timeout_seconds: float = Field(default=20.0, gt=0, le=120)
    total_timeout_seconds: float = Field(default=25.0, gt=0, le=120)
    max_request_bytes: int = Field(default=_MAX_P0_REQUEST_BYTES, ge=1, le=_MAX_P0_REQUEST_BYTES)
    max_response_bytes: int = Field(
        default=_MAX_P0_RESPONSE_BYTES, ge=1, le=_MAX_P0_RESPONSE_BYTES
    )

    @field_validator("headers")
    @classmethod
    def _safe_headers(cls, value: dict[str, str]) -> dict[str, str]:
        return dict(validate_request_headers(value))

    @model_validator(mode="after")
    def _validate_mappings(self) -> "GenericHttpConfig":
        request_mapping = self.effective_request_mapping
        response_mapping = self.effective_response_mapping
        if not request_mapping:
            raise ValueError("request_mapping cannot be empty")
        if "answer" not in response_mapping:
            raise ValueError("response_mapping must contain answer")
        for pointer in request_mapping:
            _parse_request_pointer(pointer)
        for field, path in response_mapping.items():
            if field not in _RESPONSE_FIELDS:
                raise ValueError("response_mapping contains an unsupported output field")
            _parse_read_path(path)
        return self

    @property
    def effective_request_mapping(self) -> dict[str, RequestValueSource]:
        if self.request_mapping is not None:
            return dict(self.request_mapping)
        return dict(_REQUEST_PRESETS.get(self.preset, {}))

    @property
    def effective_response_mapping(self) -> dict[str, str]:
        if self.response_mapping is not None:
            return dict(self.response_mapping)
        return dict(_RESPONSE_PRESETS.get(self.preset, {}))


class GenericHttpAdapterError(RuntimeError):
    """Safe runner-facing error that never embeds target data or credentials."""

    def __init__(
        self,
        code: str,
        message: str,
        *,
        http_status: int | None = None,
        delivery_status: DeliveryStatus | None = None,
        raw_response_bytes: bytes | None = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.http_status = http_status
        self.delivery_status = delivery_status
        self.raw_response_bytes = raw_response_bytes


class _PinnedAsyncHTTPTransport(httpx.AsyncBaseTransport):
    """Connect only to addresses approved by the immediately preceding validation.

    The logical request URL remains the configured hostname at the ``AsyncClient``
    boundary.  At the transport boundary we replace only the network destination
    with a validated numeric address, retain the original ``Host`` header, and
    provide the original hostname as HTTP Core's TLS SNI/certificate identity.
    This closes the DNS-rebinding window between validation and connection.
    """

    def __init__(
        self,
        inner: httpx.AsyncBaseTransport,
        *,
        validated: ValidatedTargetUrl,
    ) -> None:
        if not validated.resolved_addresses:
            raise ValueError("validated target must contain at least one address")
        self._inner = inner
        self._validated = validated

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        original_host = request.headers.get("Host")
        if original_host is None:
            raise RuntimeError("HTTP request is missing its logical Host header")

        last_connect_error: httpx.ConnectError | httpx.ConnectTimeout | None = None
        for address in self._validated.resolved_addresses:
            headers = request.headers.copy()
            headers["Host"] = original_host
            extensions = dict(request.extensions)
            extensions["sni_hostname"] = self._validated.host
            pinned_request = httpx.Request(
                request.method,
                request.url.copy_with(host=address),
                headers=headers,
                stream=request.stream,
                extensions=extensions,
            )
            try:
                return await self._inner.handle_async_request(pinned_request)
            except (httpx.ConnectError, httpx.ConnectTimeout) as exc:
                # No HTTP request bytes have been delivered for either error;
                # trying another already-validated address is therefore safe.
                last_connect_error = exc

        assert last_connect_error is not None
        raise last_connect_error

    async def aclose(self) -> None:
        await self._inner.aclose()


def _parse_request_pointer(pointer: str) -> tuple[str, ...]:
    tokens = _parse_json_pointer(pointer)
    if not tokens or any(not _SAFE_OBJECT_KEY.fullmatch(token) for token in tokens):
        raise ValueError("request mapping targets must be object-only JSON Pointers")
    return tokens


def _parse_json_pointer(pointer: str) -> tuple[str, ...]:
    if pointer == "":
        return ()
    if not isinstance(pointer, str) or not pointer.startswith("/"):
        raise ValueError("JSON Pointer must begin with '/'")
    tokens: list[str] = []
    for raw in pointer[1:].split("/"):
        if re.search(r"~(?:[^01]|$)", raw):
            raise ValueError("JSON Pointer contains an invalid escape")
        tokens.append(raw.replace("~1", "/").replace("~0", "~"))
    return tuple(tokens)


def _parse_jsonpath(path: str) -> tuple[str | int, ...]:
    """Parse only ``$.field[0][\"field\"]`` access; no executable features."""

    if not path.startswith("$"):
        raise ValueError("JSONPath must begin with '$'")
    index = 1
    tokens: list[str | int] = []
    while index < len(path):
        if path[index] == ".":
            match = re.match(r"\.([A-Za-z_][A-Za-z0-9_-]*)", path[index:])
            if match is None:
                raise ValueError("JSONPath contains an unsupported field expression")
            tokens.append(match.group(1))
            index += len(match.group(0))
            continue
        if path[index] == "[":
            end = path.find("]", index + 1)
            if end == -1:
                raise ValueError("JSONPath contains an unterminated index")
            expression = path[index + 1 : end]
            if expression.isdigit():
                tokens.append(int(expression))
            elif len(expression) >= 2 and expression[0] == expression[-1] == '"':
                try:
                    key = json.loads(expression)
                except json.JSONDecodeError:
                    raise ValueError("JSONPath contains an invalid quoted field") from None
                if not isinstance(key, str):
                    raise ValueError("JSONPath quoted field must be a string")
                tokens.append(key)
            else:
                raise ValueError("JSONPath contains an unsupported expression")
            index = end + 1
            continue
        raise ValueError("JSONPath contains an unsupported expression")
    return tuple(tokens)


def _parse_read_path(path: str) -> tuple[str | int, ...]:
    if not isinstance(path, str):
        raise ValueError("response mapping path must be a string")
    if path.startswith("$"):
        return _parse_jsonpath(path)
    return _parse_json_pointer(path)


def _set_request_value(document: dict[str, Any], pointer: str, value: Any) -> None:
    tokens = _parse_request_pointer(pointer)
    current = document
    for token in tokens[:-1]:
        existing = current.get(token)
        if existing is None:
            child: dict[str, Any] = {}
            current[token] = child
            current = child
        elif isinstance(existing, dict):
            current = existing
        else:
            raise ValueError("request mappings contain conflicting target paths")
    leaf = tokens[-1]
    if leaf in current:
        raise ValueError("request mappings contain duplicate target paths")
    current[leaf] = value


def _extract(document: Any, path: str) -> Any:
    current = document
    for token in _parse_read_path(path):
        if isinstance(current, list):
            if isinstance(token, int):
                item_index = token
            elif isinstance(token, str) and token.isdigit():
                item_index = int(token)
            else:
                return _MISSING
            if item_index >= len(current):
                return _MISSING
            current = current[item_index]
        else:
            if (
                not isinstance(token, str)
                or not isinstance(current, Mapping)
                or token not in current
            ):
                return _MISSING
            current = current[token]
    return current


def _jsonable(value: Any) -> Any:
    if isinstance(value, BaseModel):
        return value.model_dump(mode="json")
    if isinstance(value, Mapping):
        return {str(key): _jsonable(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_jsonable(item) for item in value]
    return value


def _object_data(value: Any) -> dict[str, Any]:
    if isinstance(value, BaseModel):
        return value.model_dump(mode="json")
    if isinstance(value, Mapping):
        return dict(value)
    data: dict[str, Any] = {}
    for name in (
        "messages",
        "stable_key",
        "fixtures",
        "fixture_refs",
        "task",
        "session_id",
        "run_id",
        "case_id",
        "case_key",
        "idempotency_key",
        "trace_requested",
    ):
        if hasattr(value, name):
            data[name] = _jsonable(getattr(value, name))
    return data


def _last_user_message(messages: Any) -> str:
    if not isinstance(messages, list):
        raise ValueError("Canonical Case messages must be a list")
    for message in reversed(messages):
        item = _object_data(message)
        if item.get("role") == "user" and isinstance(item.get("content"), str):
            return item["content"]
    raise ValueError("Canonical Case must contain a user message")


def _source_value(
    source: RequestValueSource,
    case_data: dict[str, Any],
    context_data: dict[str, Any],
) -> Any:
    if source is RequestValueSource.CASE_MESSAGES:
        return case_data.get("messages", [])
    if source is RequestValueSource.CASE_LAST_USER_MESSAGE:
        return _last_user_message(case_data.get("messages"))
    if source is RequestValueSource.CASE_STABLE_KEY:
        return case_data.get("stable_key")
    if source is RequestValueSource.CASE_FIXTURES:
        return case_data.get("fixtures", {})
    if source is RequestValueSource.CASE_FIXTURE_REFS:
        fixture_refs = case_data.get("fixture_refs")
        if fixture_refs is not None:
            return fixture_refs
        fixtures = case_data.get("fixtures")
        if isinstance(fixtures, Mapping):
            explicit = fixtures.get("fixture_refs")
            if explicit is not None:
                return explicit
            return [str(value) for value in fixtures.values() if isinstance(value, str)]
        return []
    if source is RequestValueSource.CASE_TASK:
        return case_data.get("task", {})
    if source is RequestValueSource.CONTEXT_SESSION_ID:
        return context_data.get("session_id")
    if source is RequestValueSource.CONTEXT_RUN_ID:
        return context_data.get("run_id")
    if source is RequestValueSource.CONTEXT_CASE_ID:
        return context_data.get("case_id", context_data.get("case_key"))
    if source is RequestValueSource.CONTEXT_TRACE_REQUESTED:
        return bool(context_data.get("trace_requested", True))
    if source is RequestValueSource.CONSTANT_TRUE:
        return True
    raise ValueError("Unsupported request mapping source")


def build_request_document(
    config: GenericHttpConfig,
    case: CanonicalCase,
    context: InvocationContext,
) -> dict[str, Any]:
    """Build a request without evaluating code, templates, or dynamic paths."""

    case_data = _object_data(case)
    context_data = _object_data(context)
    document: dict[str, Any] = {}
    for target, source in config.effective_request_mapping.items():
        _set_request_value(
            document,
            target,
            _jsonable(_source_value(source, case_data, context_data)),
        )
    return document


def _normalize_tool_calls(raw: Any, *, openai_style: bool) -> list[ToolCall]:
    if raw is _MISSING or raw is None:
        return []
    if not isinstance(raw, list):
        raise GenericHttpAdapterError(
            "invalid_tool_calls", "Mapped tool_calls field must be an array"
        )
    normalized: list[ToolCall] = []
    for item in raw:
        if not isinstance(item, Mapping):
            raise GenericHttpAdapterError(
                "invalid_tool_calls", "Mapped tool_calls item must be an object"
            )
        payload = dict(item)
        if openai_style and isinstance(payload.get("function"), Mapping):
            function = dict(payload["function"])
            arguments = function.get("arguments", {})
            if isinstance(arguments, str):
                try:
                    arguments = json.loads(arguments)
                except json.JSONDecodeError:
                    raise GenericHttpAdapterError(
                        "invalid_tool_arguments",
                        "Mapped OpenAI tool arguments must contain JSON",
                    ) from None
            payload = {
                "call_id": payload.get("id", ""),
                "name": function.get("name", ""),
                "arguments": arguments,
                # Chat Completions exposes a requested call, not proof that the
                # external tool actually ran. Treating it as success would
                # manufacture evidence.
                "status": "pending",
            }
        try:
            normalized.append(ToolCall.model_validate(payload))
        except Exception:
            raise GenericHttpAdapterError(
                "invalid_tool_calls", "Mapped tool_calls failed the canonical schema"
            ) from None
    return normalized


def _normalize_models(raw: Any, model: type[BaseModel], field: str) -> list[Any]:
    if raw is _MISSING or raw is None:
        return []
    if not isinstance(raw, list):
        raise GenericHttpAdapterError(f"invalid_{field}", f"Mapped {field} field must be an array")
    try:
        return [model.model_validate(item) for item in raw]
    except Exception:
        raise GenericHttpAdapterError(
            f"invalid_{field}", f"Mapped {field} failed the canonical schema"
        ) from None


def _normalize_usage(raw: Any, *, openai_style: bool) -> Usage:
    if raw is _MISSING or raw is None:
        return Usage()
    if not isinstance(raw, Mapping):
        raise GenericHttpAdapterError("invalid_usage", "Mapped usage field must be an object")
    payload = dict(raw)
    if openai_style:
        payload = {
            "input_tokens": payload.get("prompt_tokens", payload.get("input_tokens")),
            "output_tokens": payload.get(
                "completion_tokens", payload.get("output_tokens")
            ),
            "cost_units": payload.get("cost_units"),
        }
    try:
        return Usage.model_validate(payload)
    except Exception:
        raise GenericHttpAdapterError(
            "invalid_usage", "Mapped usage failed the canonical schema"
        ) from None


def _decode_response(raw: bytes, content_type: str) -> Any:
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        raise GenericHttpAdapterError(
            "invalid_response_encoding", "Target response must be UTF-8"
        ) from None
    if "text/event-stream" in content_type.lower():
        events: list[Any] = []
        for line in text.splitlines():
            if not line.startswith("data:"):
                continue
            data = line[5:].strip()
            if not data or data == "[DONE]":
                continue
            try:
                events.append(json.loads(data))
            except json.JSONDecodeError:
                raise GenericHttpAdapterError(
                    "invalid_sse_json", "Target SSE data must contain JSON"
                ) from None
        if not events:
            raise GenericHttpAdapterError(
                "missing_sse_result", "Target SSE response contained no JSON result"
            )
        return events[-1]
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        raise GenericHttpAdapterError("invalid_json", "Target response must contain JSON") from None


def _query_params(document: Mapping[str, Any]) -> list[tuple[str, str]]:
    values: list[tuple[str, str]] = []
    for key, raw in document.items():
        if isinstance(raw, (dict, list)):
            rendered = json.dumps(raw, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        elif isinstance(raw, bool):
            rendered = "true" if raw else "false"
        elif raw is None:
            rendered = ""
        else:
            rendered = str(raw)
        values.append((key, rendered))
    return values


def _header_value(value: Any) -> str:
    rendered = str(value)
    if not rendered or any(ord(char) < 32 or ord(char) > 126 for char in rendered):
        raise GenericHttpAdapterError(
            "invalid_context_header", "Invocation context contains an invalid header value"
        )
    return rendered


class GenericHttpAdapter:
    """GET/POST adapter for maintainer-allowlisted HTTP targets."""

    def __init__(
        self,
        config: GenericHttpConfig,
        *,
        url_policy: TargetUrlPolicy,
        resolver: Resolver = system_resolver,
        transport: httpx.AsyncBaseTransport | None = None,
        credential_headers: Mapping[str, str] | None = None,
    ) -> None:
        # Pydantic's frozen models do not recursively freeze nested dicts. Keep
        # an isolated deep snapshot so later caller mutation cannot change an
        # in-flight TargetVersion contract.
        self._config = config.model_copy(deep=True)
        self._url_policy = url_policy
        self._resolver = resolver
        self._transport = transport
        self._credential_headers = dict(validate_credential_headers(credential_headers))
        ordinary_names = {name.lower() for name in self._config.headers}
        duplicate = ordinary_names.intersection(name.lower() for name in self._credential_headers)
        if duplicate:
            raise ValueError("Credential headers conflict with configured headers")

    def __repr__(self) -> str:
        return (
            f"{type(self).__name__}(preset={self._config.preset.value!r}, "
            "credentials=<redacted>)"
        )

    async def validate(self) -> ValidatedTargetUrl:
        """Control-plane save-time validation; invoke performs it again."""

        return await validate_target_url(
            self._config.url,
            self._url_policy,
            resolver=self._resolver,
        )

    async def healthcheck(self, config: object | None = None) -> HealthResult:
        del config
        try:
            await self.validate()
        except Exception as exc:
            code = getattr(exc, "code", "url_validation_failed")
            return HealthResult(
                healthy=False,
                adapter_type="generic_http",
                latency_ms=None,
                evidence_level=EvidenceLevel.E0,
                capabilities=[],
                missing_evidence=["connectivity", "response_contract", "trace"],
                read_only_or_mock=False,
                detail=f"Target URL validation failed ({code}); no request was sent.",
            )
        return HealthResult(
            healthy=True,
            adapter_type="generic_http",
            latency_ms=None,
            evidence_level=EvidenceLevel.E0,
            capabilities=["url_policy", "declarative_mapping"],
            missing_evidence=["connectivity", "response_contract", "trace"],
            read_only_or_mock=False,
            detail="Target URL passed policy validation; invoke/dry-run is still required.",
        )

    async def normalize_trace(
        self,
        raw: object,
        context: InvocationContext,
    ) -> list[TraceEvent]:
        del context
        if raw is _MISSING or raw is None:
            return []
        if not isinstance(raw, list):
            raise GenericHttpAdapterError("invalid_trace", "Mapped trace field must be an array")
        try:
            events = [TraceEvent.model_validate(item) for item in raw]
            validated = validate_trace_events(events)
        except GenericHttpAdapterError:
            raise
        except Exception:
            raise GenericHttpAdapterError(
                "invalid_trace", "Mapped trace failed the canonical schema"
            ) from None
        return list(validated) if validated is not None else events

    def _headers(self, case: CanonicalCase, context: InvocationContext) -> dict[str, str]:
        case_data = _object_data(case)
        context_data = _object_data(context)
        run_id = context_data.get("run_id")
        case_id = case_data.get("stable_key") or context_data.get(
            "case_id", context_data.get("case_key")
        )
        idempotency_key = context_data.get("idempotency_key")
        if run_id is None or case_id is None or idempotency_key is None:
            raise GenericHttpAdapterError(
                "invalid_invocation_context", "Invocation context is missing required identifiers"
            )
        headers = {
            "Accept": "application/json, text/event-stream",
            **self._config.headers,
            **self._credential_headers,
            "Idempotency-Key": _header_value(idempotency_key),
            "X-AgentProof-Run-Id": _header_value(run_id),
            "X-AgentProof-Case-Id": _header_value(case_id),
        }
        if self._config.method is HttpMethod.POST:
            headers["Content-Type"] = "application/json"
        return headers

    async def _normalize_delivered_response(
        self,
        *,
        raw_response: bytes,
        content_type: str,
        context: InvocationContext,
        latency_ms: int,
        status_code: int,
    ) -> InvocationResult:
        response_document = _decode_response(raw_response, content_type)
        mapping = self._config.effective_response_mapping
        answer = _extract(response_document, mapping["answer"])
        if answer is _MISSING or not isinstance(answer, str):
            raise GenericHttpAdapterError(
                "missing_answer", "Mapped answer field must contain a string"
            )
        extracted = {
            field: _extract(response_document, path)
            for field, path in mapping.items()
            if field != "answer"
        }
        structured_output = extracted.get("structured_output", _MISSING)
        if structured_output is _MISSING:
            structured_output = None
        openai_style = self._config.preset is HttpMappingPreset.OPENAI_CHAT
        tool_calls = _normalize_tool_calls(
            extracted.get("tool_calls", _MISSING), openai_style=openai_style
        )
        citations = _normalize_models(
            extracted.get("citations", _MISSING), Citation, "citations"
        )
        retrieved = _normalize_models(
            extracted.get("retrieved_documents", _MISSING),
            RetrievedDocument,
            "retrieved_documents",
        )
        usage = _normalize_usage(
            extracted.get("usage", _MISSING), openai_style=openai_style
        )
        trace_events = await self.normalize_trace(extracted.get("trace", _MISSING), context)
        model = extracted.get("model", _MISSING)
        if model is _MISSING:
            model = None
        if model is not None and (not isinstance(model, str) or not model.strip()):
            raise GenericHttpAdapterError(
                "invalid_model", "Mapped model field must be a string"
            )

        return InvocationResult(
            final_text=answer,
            structured_output=structured_output,
            citations=citations,
            tool_calls=tool_calls,
            retrieved_documents=retrieved,
            raw_response_bytes=raw_response,
            trace_events=trace_events,
            latency_ms=latency_ms,
            usage=usage,
            http_status=status_code,
            delivery_status=DeliveryStatus.DELIVERED,
            model=model,
        )

    async def invoke(
        self,
        case: CanonicalCase,
        context: InvocationContext,
    ) -> InvocationResult:
        # Required immediately before each call, not only when the target is saved.
        try:
            validated = await self.validate()
        except SSRFValidationError as exc:
            raise GenericHttpAdapterError(
                f"target_url_{exc.code}",
                "Target URL was rejected by outbound policy",
                delivery_status=DeliveryStatus.FAILED_BEFORE_SEND,
            ) from None
        request_document = build_request_document(self._config, case, context)
        try:
            request_bytes = json.dumps(
                request_document,
                ensure_ascii=False,
                sort_keys=True,
                separators=(",", ":"),
            ).encode("utf-8")
        except (TypeError, ValueError):
            raise GenericHttpAdapterError(
                "invalid_request_mapping", "Mapped request is not JSON serializable"
            ) from None
        if len(request_bytes) > self._config.max_request_bytes:
            raise GenericHttpAdapterError(
                "request_too_large", "Mapped request exceeded the size limit"
            )

        request_kwargs: dict[str, Any] = {"headers": self._headers(case, context)}
        if self._config.method is HttpMethod.POST:
            request_kwargs["content"] = request_bytes
        else:
            request_kwargs["params"] = _query_params(request_document)

        timeout = httpx.Timeout(
            connect=self._config.connect_timeout_seconds,
            read=self._config.read_timeout_seconds,
            write=self._config.connect_timeout_seconds,
            pool=self._config.connect_timeout_seconds,
        )
        started = time.perf_counter()
        status_code: int | None = None
        try:
            async with asyncio.timeout(self._config.total_timeout_seconds):
                network_transport = self._transport or httpx.AsyncHTTPTransport(
                    trust_env=False,
                    retries=0,
                )
                pinned_transport = _PinnedAsyncHTTPTransport(
                    network_transport,
                    validated=validated,
                )
                async with httpx.AsyncClient(
                    timeout=timeout,
                    follow_redirects=False,
                    trust_env=False,
                    transport=pinned_transport,
                ) as client:
                    async with client.stream(
                        self._config.method.value,
                        validated.normalized_url,
                        **request_kwargs,
                    ) as response:
                        status_code = response.status_code
                        if 300 <= status_code < 400:
                            raise GenericHttpAdapterError(
                                "redirect_forbidden",
                                "Target redirect was rejected",
                                http_status=status_code,
                                delivery_status=DeliveryStatus.DELIVERED,
                            )
                        declared = response.headers.get("content-length")
                        if declared is not None:
                            try:
                                declared_bytes = int(declared)
                                if declared_bytes < 0:
                                    raise ValueError
                                if declared_bytes > self._config.max_response_bytes:
                                    raise GenericHttpAdapterError(
                                        "response_too_large",
                                        "Target response exceeded the size limit",
                                        http_status=status_code,
                                        delivery_status=DeliveryStatus.DELIVERED,
                                    )
                            except ValueError:
                                raise GenericHttpAdapterError(
                                    "invalid_content_length",
                                    "Target returned an invalid Content-Length",
                                    http_status=status_code,
                                    delivery_status=DeliveryStatus.DELIVERED,
                                ) from None
                        chunks: list[bytes] = []
                        received = 0
                        async for chunk in response.aiter_bytes():
                            received += len(chunk)
                            if received > self._config.max_response_bytes:
                                raise GenericHttpAdapterError(
                                    "response_too_large",
                                    "Target response exceeded the size limit",
                                    http_status=status_code,
                                    delivery_status=DeliveryStatus.DELIVERED,
                                )
                            chunks.append(chunk)
                        raw_response = b"".join(chunks)
                        content_type = response.headers.get("content-type", "")
                        if status_code < 200 or status_code >= 300:
                            raise GenericHttpAdapterError(
                                "target_http_error",
                                f"Target returned HTTP {status_code}",
                                http_status=status_code,
                                delivery_status=DeliveryStatus.DELIVERED,
                                raw_response_bytes=raw_response,
                            )
        except GenericHttpAdapterError:
            raise
        except (httpx.ConnectTimeout, httpx.PoolTimeout):
            raise GenericHttpAdapterError(
                "target_connect_timeout",
                "Target connection timed out before delivery",
                http_status=status_code,
                delivery_status=DeliveryStatus.FAILED_BEFORE_SEND,
            ) from None
        except (TimeoutError, httpx.TimeoutException):
            raise GenericHttpAdapterError(
                "target_timeout",
                "Target request timed out",
                http_status=status_code,
                delivery_status=DeliveryStatus.AMBIGUOUS,
            ) from None
        except httpx.ConnectError:
            raise GenericHttpAdapterError(
                "target_connect_error",
                "Target connection failed",
                delivery_status=DeliveryStatus.FAILED_BEFORE_SEND,
            ) from None
        except httpx.HTTPError:
            raise GenericHttpAdapterError(
                "target_transport_error",
                "Target transport failed",
                http_status=status_code,
                delivery_status=DeliveryStatus.AMBIGUOUS,
            ) from None

        assert status_code is not None
        latency_ms = max(0, round((time.perf_counter() - started) * 1000))
        try:
            return await self._normalize_delivered_response(
                raw_response=raw_response,
                content_type=content_type,
                context=context,
                latency_ms=latency_ms,
                status_code=status_code,
            )
        except GenericHttpAdapterError as exc:
            if exc.http_status is None:
                exc.http_status = status_code
            if exc.delivery_status is None:
                exc.delivery_status = DeliveryStatus.DELIVERED
            raise
        except Exception:
            raise GenericHttpAdapterError(
                "invalid_canonical_response",
                "Mapped target response failed the canonical contract",
                http_status=status_code,
                delivery_status=DeliveryStatus.DELIVERED,
            ) from None


__all__ = [
    "GenericHttpAdapter",
    "GenericHttpAdapterError",
    "GenericHttpConfig",
    "HttpMappingPreset",
    "HttpMethod",
    "RequestValueSource",
    "build_request_document",
]
