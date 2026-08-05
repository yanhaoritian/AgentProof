from __future__ import annotations

import pytest
from pydantic import ValidationError

from agentproof.api.security import ShareCapabilityAccessLogMiddleware
from agentproof.config import LOCAL_DEMO_SHARE_SIGNING_KEY, Settings


@pytest.mark.asyncio
async def test_share_capability_path_is_redacted_only_for_outer_access_log_send() -> None:
    token = "A" * 64
    scope = {
        "type": "http",
        "path": f"/share/reports/{token}",
        "raw_path": f"/share/reports/{token}".encode("ascii"),
        "query_string": b"probe=must-not-log",
    }
    observed: dict[str, object] = {}

    async def inner_app(inner_scope, _receive, send) -> None:
        observed["routed_path"] = inner_scope["path"]
        await send({"type": "http.response.start", "status": 200, "headers": []})
        observed["restored_during_app"] = inner_scope["path"]
        await send({"type": "http.response.body", "body": b"", "more_body": False})

    async def receive() -> dict[str, object]:
        return {"type": "http.disconnect"}

    async def access_log_send(message) -> None:
        if message["type"] == "http.response.start":
            observed["access_path"] = scope["path"]
            observed["access_query"] = scope["query_string"]

    middleware = ShareCapabilityAccessLogMiddleware(inner_app)
    await middleware(scope, receive, access_log_send)

    assert observed["routed_path"] == f"/share/reports/{token}"
    assert observed["access_path"] == "/share/reports/[REDACTED]"
    assert observed["access_query"] == b""
    assert observed["restored_during_app"] == f"/share/reports/{token}"
    assert scope["path"] == f"/share/reports/{token}"


def test_share_signing_key_rejects_short_or_public_demo_value_outside_development() -> None:
    with pytest.raises(ValidationError, match="at least 32"):
        Settings(share_signing_key="too-short")
    with pytest.raises(ValidationError, match="forbidden outside development"):
        Settings(app_env="production", share_signing_key=LOCAL_DEMO_SHARE_SIGNING_KEY)

    settings = Settings(
        _env_file=None,
        app_env="production",
        public_base_url="https://demo.example.com",
        share_signing_key="synthetic-production-test-key-at-least-32-bytes",
        agentproof_code_sha="a" * 40,
        agentproof_image_digest="sha256:" + ("b" * 64),
    )
    assert "synthetic-production-test-key" not in repr(settings)


def test_production_requires_canonical_code_and_image_provenance() -> None:
    common = {
        "app_env": "production",
        "public_base_url": "https://demo.example.com",
        "share_signing_key": "synthetic-production-test-key-at-least-32-bytes",
        "_env_file": None,
    }
    with pytest.raises(ValidationError, match="AGENTPROOF_CODE_SHA"):
        Settings(**common)
    with pytest.raises(ValidationError, match="AGENTPROOF_IMAGE_DIGEST"):
        Settings(**common, agentproof_code_sha="a" * 40)

    settings = Settings(
        **common,
        agentproof_code_sha="a" * 40,
        agentproof_image_digest="sha256:" + ("b" * 64),
    )
    assert settings.agentproof_code_sha == "a" * 40


def test_settings_validation_errors_never_include_runtime_secrets() -> None:
    database_secret = "visible-database-password-must-not-leak"
    share_secret = "visible-share-signing-key-must-not-leak-123456"
    provider_secret = "sk-proj-visible-provider-key-must-not-leak"

    with pytest.raises(ValidationError) as exc_info:
        Settings(
            _env_file=None,
            app_env="production",
            app_role="api",
            database_url=(
                "postgresql+psycopg://agentproof:"
                f"{database_secret}@postgres:5432/agentproof"
            ),
            public_base_url="http://invalid.example.com",
            share_signing_key=share_secret,
            openai_api_key=provider_secret,
            agentproof_code_sha="a" * 40,
            agentproof_image_digest="sha256:" + ("b" * 64),
        )

    rendered = f"{exc_info.value!r}\n{exc_info.value}"
    assert "canonical HTTPS" in rendered
    assert "input_value" not in rendered
    assert database_secret not in rendered
    assert share_secret not in rendered
    assert provider_secret not in rendered


@pytest.mark.parametrize(
    ("override", "message"),
    [
        (
            {"share_signing_key": "REPLACE_WITH_RANDOM_32_PLUS_BYTE_VALUE"},
            "placeholder credentials",
        ),
        (
            {
                "database_url": (
                    "postgresql+psycopg://agentproof:"
                    "REPLACE_WITH_URL_ENCODED_PASSWORD@postgres:5432/agentproof"
                )
            },
            "placeholder credentials",
        ),
        ({"public_base_url": "http://demo.example.com"}, "canonical HTTPS"),
        ({"public_base_url": "https://demo.example.com/path"}, "canonical HTTPS"),
        ({"agentproof_code_sha": "0" * 40}, "all-zero sentinel"),
        (
            {"agentproof_image_digest": "sha256:" + ("0" * 64)},
            "all-zero sentinel",
        ),
    ],
)
def test_production_rejects_public_placeholders_and_noncanonical_origin(
    override: dict[str, str],
    message: str,
) -> None:
    values = {
        "app_env": "production",
        "database_url": "postgresql+psycopg://agentproof:test@postgres:5432/agentproof",
        "public_base_url": "https://demo.example.com",
        "share_signing_key": "synthetic-production-test-key-at-least-32-bytes",
        "agentproof_code_sha": "a" * 40,
        "agentproof_image_digest": "sha256:" + ("b" * 64),
        **override,
    }
    with pytest.raises(ValueError, match=message):
        Settings(**values)
