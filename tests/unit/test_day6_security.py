from __future__ import annotations

import io
import json
import logging
import uuid

import httpx
import pytest
from fastapi import FastAPI, Request
from pydantic import SecretStr, ValidationError

from agentproof.api.payload_limit import RequestBodyLimitMiddleware
from agentproof.config import Settings
from agentproof.logging import JsonFormatter
from agentproof.security import identifiers
from agentproof.security.identifiers import (
    OpaqueIdentifierError,
    encode_opaque_machine_hex,
    new_opaque_machine_identifier,
    new_opaque_uuid,
    validate_opaque_identifier,
)
from agentproof.security.redaction import REDACTED, redact_text, redact_value
from agentproof.security.ssrf import SSRFValidationError, TargetUrlPolicy, validate_target_url


def test_json_formatter_redacts_message_exception_secret_and_pii() -> None:
    stream = io.StringIO()
    handler = logging.StreamHandler(stream)
    handler.setFormatter(JsonFormatter())
    logger = logging.getLogger("agentproof.test.day6.redaction")
    logger.handlers = [handler]
    logger.propagate = False
    logger.setLevel(logging.INFO)

    secret = "ghp_abcdefghijklmnopqrstuvwxyz1234567890"
    email = "synthetic.user@example.test"
    phone = "+86 13800138000"
    try:
        raise RuntimeError(f"token={secret} owner={email} phone={phone}")
    except RuntimeError:
        logger.exception(
            "Authorization: Bearer %s owner=%s phone=%s",
            secret,
            email,
            phone,
        )

    rendered = stream.getvalue()
    payload = json.loads(rendered)
    assert secret not in rendered
    assert email not in rendered
    assert phone not in rendered
    assert "[REDACTED]" in payload["message"]
    assert "[REDACTED_EMAIL]" in rendered
    assert "[REDACTED_PHONE]" in rendered


def test_redaction_covers_plain_token_keys_and_common_provider_formats() -> None:
    values = {
        "token": "ordinary-unstructured-secret",
        "github": "github_pat_abcdefghijklmnopqrstuvwxyz1234567890",
        "aws": "AKIAABCDEFGHIJKLMNOP",
        "slack": "xoxb-123456789012-abcdefghijklmnop",
        "google": "AIzaabcdefghijklmnopqrstuvwxyz123456",
    }

    redacted = redact_value(values)
    rendered = redact_text(" ".join(str(value) for value in values.values()))

    assert redacted["token"] == REDACTED
    assert all(value not in rendered for value in values.values() if value != values["token"])


@pytest.mark.asyncio
async def test_payload_limit_rejects_declared_and_chunked_bodies_before_endpoint() -> None:
    app = FastAPI()
    app.add_middleware(RequestBodyLimitMiddleware, max_bytes=8)
    calls = 0

    @app.post("/body")
    async def consume(request: Request) -> dict[str, int]:
        nonlocal calls
        body = await request.body()
        calls += 1
        return {"size": len(body)}

    async def oversized_chunks():
        yield b"12345"
        yield b"6789"

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://testserver",
    ) as client:
        exact = await client.post("/body", content=b"12345678")
        declared = await client.post("/body", content=b"123456789")
        chunked = await client.post("/body", content=oversized_chunks())

    assert exact.status_code == 200
    assert exact.json() == {"size": 8}
    assert declared.status_code == 413
    assert chunked.status_code == 413
    assert declared.json() == {"detail": "request body too large"}
    assert chunked.json() == {"detail": "request body too large"}
    assert calls == 1


@pytest.mark.asyncio
async def test_metadata_host_suffix_and_cloud_metadata_addresses_are_blocked() -> None:
    async def public_resolver(_host: str, _port: int) -> tuple[str, ...]:
        return ("93.184.216.34",)

    hostname = "node.metadata.google.internal"
    policy = TargetUrlPolicy(allowed_hosts=frozenset({hostname}))
    with pytest.raises(SSRFValidationError) as host_error:
        await validate_target_url(
            f"https://{hostname}/computeMetadata/v1/",
            policy,
            resolver=public_resolver,
        )
    assert host_error.value.code == "metadata_host"

    for address in ("169.254.170.2", "100.100.100.200", "fd00:ec2::254"):
        async def metadata_resolver(
            _host: str,
            _port: int,
            *,
            value: str = address,
        ) -> tuple[str, ...]:
            return (value,)

        with pytest.raises(SSRFValidationError) as address_error:
            await validate_target_url(
                "https://target.example/invoke",
                TargetUrlPolicy(allowed_hosts=frozenset({"target.example"})),
                resolver=metadata_resolver,
            )
        assert address_error.value.code == "metadata_address"


def test_plain_http_targets_cannot_be_enabled_outside_development() -> None:
    with pytest.raises(ValidationError) as error:
        Settings(
            app_env="production",
            allow_http_targets=True,
            share_signing_key=SecretStr("production-test-key-with-more-than-32-bytes"),
            _env_file=None,
        )

    assert "ALLOW_HTTP_TARGETS" in str(error.value)


def test_named_private_target_allowlist_is_development_only() -> None:
    settings = Settings(
        app_env="development",
        allowed_target_hosts="target.example,demo-http-target",
        allowed_http_target_hosts="demo-http-target",
        allowed_private_target_hosts="demo-http-target",
        _env_file=None,
    )
    assert settings.allowed_private_target_host_set == frozenset(
        {"demo-http-target"}
    )
    assert settings.allowed_http_target_host_set == frozenset({"demo-http-target"})

    with pytest.raises(ValidationError) as error:
        Settings(
            app_env="production",
            allowed_http_target_hosts="",
            allowed_private_target_hosts="demo-http-target",
            share_signing_key=SecretStr(
                "production-test-key-with-more-than-32-bytes"
            ),
            _env_file=None,
        )

    assert "ALLOWED_PRIVATE_TARGET_HOSTS" in str(error.value)

    with pytest.raises(ValidationError) as http_error:
        Settings(
            app_env="production",
            allowed_http_target_hosts="demo-http-target",
            allowed_private_target_hosts="",
            share_signing_key=SecretStr(
                "production-test-key-with-more-than-32-bytes"
            ),
            _env_file=None,
        )

    assert "ALLOWED_HTTP_TARGET_HOSTS" in str(http_error.value)


def test_operator_cannot_raise_p0_payload_caps_above_frozen_limits() -> None:
    with pytest.raises(ValidationError):
        Settings(max_jsonl_bytes=52_428_801, _env_file=None)
    with pytest.raises(ValidationError):
        Settings(max_response_bytes=2_097_153, _env_file=None)
    with pytest.raises(ValidationError):
        Settings(max_api_request_bytes=268_435_457, _env_file=None)


@pytest.mark.parametrize(
    "value",
    [
        "synthetic.user@example.test",
        "13800138000",
        "ghp_abcdefghijklmnopqrstuvwxyz1234567890",
        "display name",
    ],
)
def test_persisted_identity_rejects_secrets_pii_and_display_names(value: str) -> None:
    with pytest.raises(OpaqueIdentifierError):
        validate_opaque_identifier(value, label="operator ID")


def test_persisted_identity_accepts_and_normalizes_opaque_reference() -> None:
    assert validate_opaque_identifier("  reviewer:team-7  ") == "reviewer:team-7"


def test_internal_machine_encoding_never_weakens_user_pii_rejection() -> None:
    phone_shaped_hex = "d290b18678448645fbc23e51fa9c4087"
    encoded = encode_opaque_machine_hex(phone_shaped_hex)
    generated = new_opaque_machine_identifier("synthetic-command")

    assert len(encoded) == len(phone_shaped_hex)
    assert encoded.isalpha()
    assert validate_opaque_identifier(
        f"synthetic-command-{encoded}",
        label="idempotency key",
    ).endswith(encoded)
    assert generated.startswith("synthetic-command-")
    assert generated.removeprefix("synthetic-command-").isalpha()
    with pytest.raises(OpaqueIdentifierError):
        validate_opaque_identifier(
            "actor-abc13812345678def",
            label="actor ID",
        )


def test_machine_uuid_retries_a_phone_shaped_canonical_uuid(monkeypatch) -> None:
    values = iter(
        (
            uuid.UUID("00000000-0000-4000-8000-a13812345678"),
            uuid.UUID("00000000-0000-4000-8000-abcdefabcdef"),
        )
    )
    monkeypatch.setattr(identifiers.uuid, "uuid4", lambda: next(values))

    assert new_opaque_uuid() == "00000000-0000-4000-8000-abcdefabcdef"
