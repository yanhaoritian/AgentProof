from __future__ import annotations

import json
import os
import uuid
import urllib.error
import urllib.request
from urllib.parse import urlsplit

import pytest


_OPT_IN_VARIABLE = "AGENTPROOF_E2E"
_BASE_URL_VARIABLE = "AGENTPROOF_E2E_BASE_URL"
_GOLDEN_ID_VARIABLE = "AGENTPROOF_E2E_GOLDEN_ID"
_PROJECT_NAME_VARIABLE = "AGENTPROOF_E2E_PROJECT_NAME"
if os.environ.get(_OPT_IN_VARIABLE) != "1":
    raise pytest.UsageError(
        "Browser E2E is explicit opt-in and was not run. "
        "Use scripts/test-e2e.ps1; do not treat a missing browser as a passing test."
    )


@pytest.fixture(scope="session")
def e2e_base_url() -> str:
    base_url = os.environ.get(
        _BASE_URL_VARIABLE,
        "",
    ).rstrip("/")
    try:
        parsed = urlsplit(base_url)
        port = parsed.port
    except ValueError as exc:
        raise pytest.UsageError(
            f"{_BASE_URL_VARIABLE} must be a canonical loopback HTTP origin."
        ) from exc
    if (
        parsed.scheme != "http"
        or parsed.hostname not in {"127.0.0.1", "localhost"}
        or port is None
        or not (1 <= port <= 65535)
        or parsed.username is not None
        or parsed.password is not None
        or parsed.path not in {"", "/"}
        or parsed.query
        or parsed.fragment
        or base_url != f"http://{parsed.hostname}:{port}"
    ):
        raise pytest.UsageError(
            f"{_BASE_URL_VARIABLE} must be a canonical loopback HTTP origin."
        )
    return base_url


@pytest.fixture(scope="session")
def e2e_golden_set_version_id() -> str:
    raw_value = os.environ.get(_GOLDEN_ID_VARIABLE, "")
    try:
        value = str(uuid.UUID(raw_value))
    except ValueError as exc:
        raise pytest.UsageError(
            f"{_GOLDEN_ID_VARIABLE} must identify the disposable E2E Golden Set."
        ) from exc
    if raw_value != value:
        raise pytest.UsageError(
            f"{_GOLDEN_ID_VARIABLE} must be a canonical lowercase UUID."
        )
    return value


@pytest.fixture(scope="session")
def e2e_project_name() -> str:
    value = os.environ.get(_PROJECT_NAME_VARIABLE, "")
    if value != "E2E TEST-ONLY · NON-HUMAN · NON-PUBLIC":
        raise pytest.UsageError(
            f"{_PROJECT_NAME_VARIABLE} does not identify the non-human E2E fixture."
        )
    return value


@pytest.fixture(scope="session", autouse=True)
def require_ready_local_compose(e2e_base_url: str) -> None:
    request = urllib.request.Request(
        f"{e2e_base_url}/health/ready",
        headers={"User-Agent": "AgentProof-local-e2e"},
    )
    try:
        with urllib.request.urlopen(request, timeout=10) as response:
            payload = json.load(response)
    except (OSError, ValueError, urllib.error.URLError) as exc:
        pytest.fail(
            "The local AgentProof Compose gateway is not ready. "
            "Run scripts/test-e2e.ps1 so it can create an isolated stack.",
            pytrace=False,
        )
    if payload.get("status") != "ready":
        pytest.fail(
            "The local AgentProof readiness endpoint did not return status=ready.",
            pytrace=False,
        )
