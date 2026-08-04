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
        app_env="production",
        share_signing_key="synthetic-production-test-key-at-least-32-bytes",
    )
    assert "synthetic-production-test-key" not in repr(settings)
