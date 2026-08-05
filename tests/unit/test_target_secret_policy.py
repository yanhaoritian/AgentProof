from __future__ import annotations

import pytest
from pydantic import ValidationError

from agentproof.api.schemas.targets import TargetVersionCreate


def _http_version(secret_ref: str) -> dict[str, object]:
    return {
        "name": "http-v1",
        "secret_ref": secret_ref,
        "config": {
            "adapter_type": "GENERIC_HTTP",
            "url": "https://target.example/invoke",
            "declared_read_only": True,
            "test_environment": True,
            "secret_header": "Authorization",
        },
    }


@pytest.mark.parametrize(
    "secret_ref",
    [
        "sk-proj-plaintext-must-not-be-stored",
        "env:DATABASE_URL",
        "env:OPENAI_API_KEY",
        "env:OPENAI_API_KEY_NOT_A_TARGET_SECRET_1234567890",
        "file:/run/secrets/target",
    ],
)
def test_target_version_rejects_plaintext_and_non_target_secret_refs(
    secret_ref: str,
) -> None:
    with pytest.raises(ValidationError):
        TargetVersionCreate.model_validate(_http_version(secret_ref))


def test_target_version_accepts_dedicated_target_secret_namespace() -> None:
    command = TargetVersionCreate.model_validate(
        _http_version("env:AGENTPROOF_TARGET_SECRET_SUPPORTDESK")
    )

    assert command.secret_ref == "env:AGENTPROOF_TARGET_SECRET_SUPPORTDESK"


def test_http_target_rejects_secret_and_ordinary_header_name_collision() -> None:
    payload = _http_version("env:AGENTPROOF_TARGET_SECRET_SUPPORTDESK")
    payload["config"]["secret_header"] = "X-Client-Version"
    payload["config"]["headers"] = {"x-client-version": "synthetic-non-secret"}

    with pytest.raises(ValidationError, match="conflicts with a configured"):
        TargetVersionCreate.model_validate(payload)
