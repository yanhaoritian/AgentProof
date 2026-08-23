from __future__ import annotations

from fastapi import Response
from sqlalchemy.exc import OperationalError

from agentproof.api.routes import health
from agentproof.api.routes.health import ready
from agentproof.config import Settings
from agentproof.infrastructure.runtime_presence import (
    RuntimePresenceStatus,
    RuntimeReadiness,
)


class _HealthySession:
    def execute(self, _statement: object) -> None:
        return None


def test_ready_response_is_bound_to_runtime_code_and_image() -> None:
    settings = Settings(
        _env_file=None,
        agentproof_code_sha="synthetic-test-code-sha",
        agentproof_image_digest="synthetic-test-image-digest",
    )

    http_response = Response()
    runtime = RuntimeReadiness(
        status=RuntimePresenceStatus.READY,
        roles=(),
        fresh_after_seconds=20.0,
    )
    original = health.read_runtime_readiness
    health.read_runtime_readiness = lambda *_args, **_kwargs: runtime  # type: ignore[assignment]
    try:
        response = ready(  # type: ignore[arg-type]
            response=http_response,
            session=_HealthySession(),
            settings=settings,
        )
    finally:
        health.read_runtime_readiness = original

    assert response["status"] == "ready"
    assert response["code_sha"] == "synthetic-test-code-sha"
    assert response["image_digest"] == "synthetic-test-image-digest"
    assert response["provenance"] == "UNVERIFIED_DEVELOPMENT"
    assert response["database"] == {"status": "READY"}
    assert response["runtime"] == runtime.as_dict()
    assert http_response.status_code == 200
    assert http_response.headers["cache-control"] == "no-store"
    assert "retry-after" not in http_response.headers


class _UnavailableSession:
    def execute(self, _statement: object) -> None:
        raise OperationalError("SELECT 1", {}, Exception("unavailable"))


def test_ready_database_failure_is_structured_and_retryable() -> None:
    settings = Settings(_env_file=None)
    http_response = Response()

    payload = ready(  # type: ignore[arg-type]
        response=http_response,
        session=_UnavailableSession(),
        settings=settings,
    )

    assert http_response.status_code == 503
    assert http_response.headers["cache-control"] == "no-store"
    assert http_response.headers["retry-after"] == "5"
    assert payload["status"] == "not_ready"
    assert payload["database"] == {"status": "UNAVAILABLE"}
    assert payload["code_sha"] == settings.agentproof_code_sha
    assert payload["image_digest"] == settings.agentproof_image_digest


def test_ready_returns_503_when_a_required_runtime_role_is_not_ready() -> None:
    settings = Settings(_env_file=None)
    http_response = Response()
    runtime = RuntimeReadiness(
        status=RuntimePresenceStatus.MISSING,
        roles=(),
        fresh_after_seconds=20.0,
    )
    original = health.read_runtime_readiness
    health.read_runtime_readiness = lambda *_args, **_kwargs: runtime  # type: ignore[assignment]
    try:
        payload = ready(  # type: ignore[arg-type]
            response=http_response,
            session=_HealthySession(),
            settings=settings,
        )
    finally:
        health.read_runtime_readiness = original

    assert http_response.status_code == 503
    assert http_response.headers["retry-after"] == "5"
    assert payload["status"] == "not_ready"
    assert payload["database"] == {"status": "READY"}
    assert payload["runtime"] == runtime.as_dict()


def test_ready_runtime_contract_error_is_structured_instead_of_500() -> None:
    settings = Settings(_env_file=None)
    http_response = Response()
    original = health.read_runtime_readiness

    def _invalid_runtime(*_args: object, **_kwargs: object) -> RuntimeReadiness:
        raise ValueError("synthetic malformed runtime identity")

    health.read_runtime_readiness = _invalid_runtime  # type: ignore[assignment]
    try:
        payload = ready(  # type: ignore[arg-type]
            response=http_response,
            session=_HealthySession(),
            settings=settings,
        )
    finally:
        health.read_runtime_readiness = original

    assert http_response.status_code == 503
    assert payload["database"] == {"status": "READY"}
    assert payload["runtime"]["status"] == "MALFORMED"  # type: ignore[index]
