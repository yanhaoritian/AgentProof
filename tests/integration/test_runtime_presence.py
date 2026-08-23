from __future__ import annotations

import os
from collections.abc import Iterator

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, text
from sqlalchemy.orm import Session
from sqlalchemy.pool import NullPool

from agentproof.api.dependencies import get_db
from agentproof.api.routes import health
from agentproof.config import Settings, get_settings
from agentproof.infrastructure.runtime_presence import (
    RUNTIME_PRESENCE_NAMESPACE,
    RuntimePresenceLease,
    RuntimePresenceStatus,
    RuntimeRole,
    build_runtime_application_name,
    control_capability_mask,
    read_runtime_readiness,
)


pytestmark = pytest.mark.integration


def _settings() -> Settings:
    return Settings(
        _env_file=None,
        app_env="development",
        database_url=os.environ["DATABASE_URL"],
        agentproof_code_sha="a" * 40,
        agentproof_image_digest="sha256:" + ("b" * 64),
        allowed_target_hosts="demo-agent",
        allowed_target_ports="443",
        allowed_http_target_hosts="",
        allowed_private_target_hosts="",
        allow_http_targets=False,
    )


def test_real_postgres_shared_leases_report_all_roles_and_release_on_close() -> None:
    settings = _settings()
    engine = create_engine(settings.database_url, poolclass=NullPool)
    leases = [
        RuntimePresenceLease(
            settings=settings,
            role=RuntimeRole.WORKER_CONTROL,
            capability_mask=control_capability_mask(
                casegen_available=True,
                judge_available=False,
            ),
            heartbeat_interval_seconds=0.1,
        ),
        RuntimePresenceLease(
            settings=settings,
            role=RuntimeRole.WORKER_RUNNER,
            heartbeat_interval_seconds=0.1,
        ),
        RuntimePresenceLease(
            settings=settings,
            role=RuntimeRole.SCHEDULER,
            heartbeat_interval_seconds=0.1,
        ),
    ]
    try:
        for lease in leases:
            lease.start()
        with Session(engine) as session:
            result = read_runtime_readiness(session, settings)
            names = session.execute(
                text(
                    "SELECT application_name FROM pg_stat_activity "
                    "WHERE datid = (SELECT oid FROM pg_database "
                    "WHERE datname = current_database()) "
                    "AND application_name LIKE 'ap1:%'"
                )
            ).scalars()
            application_names = list(names)

        assert result.status is RuntimePresenceStatus.READY
        assert result.ready is True
        assert [item.status for item in result.roles] == [
            RuntimePresenceStatus.READY,
            RuntimePresenceStatus.READY,
            RuntimePresenceStatus.READY,
        ]
        assert result.roles[0].capabilities == {
            "casegen_provider": True,
            "judge_provider": False,
        }
        assert len(application_names) == 3
        assert all(len(value.encode("ascii")) <= 63 for value in application_names)

        leases[1].close()
        with Session(engine) as session:
            after_close = read_runtime_readiness(session, settings)
        assert after_close.roles[1].status is RuntimePresenceStatus.MISSING
        assert after_close.ready is False
    finally:
        for lease in reversed(leases):
            lease.close()
        engine.dispose()


def test_real_postgres_exclusive_or_unknown_reserved_lock_fails_closed() -> None:
    settings = _settings()
    engine = create_engine(
        settings.database_url,
        poolclass=NullPool,
        isolation_level="AUTOCOMMIT",
    )
    leases = [
        RuntimePresenceLease(settings=settings, role=RuntimeRole.WORKER_CONTROL),
        RuntimePresenceLease(settings=settings, role=RuntimeRole.SCHEDULER),
    ]
    connection = None
    try:
        for lease in leases:
            lease.start()
        connection = engine.connect()
        application_name = build_runtime_application_name(
            settings,
            RuntimeRole.WORKER_RUNNER,
        )
        connection.execute(
            text("SELECT set_config('application_name', :value, false)"),
            {"value": application_name},
        )
        assert connection.execute(
            text("SELECT pg_try_advisory_lock(:namespace, 2)"),
            {"namespace": RUNTIME_PRESENCE_NAMESPACE},
        ).scalar_one() is True

        with Session(engine) as session:
            result = read_runtime_readiness(session, settings)

        assert result.status is RuntimePresenceStatus.MALFORMED
        assert result.ready is False
        assert result.roles[1].status is RuntimePresenceStatus.MISSING
    finally:
        if connection is not None:
            connection.close()
        for lease in reversed(leases):
            lease.close()
        engine.dispose()


def test_real_postgres_health_endpoint_is_200_only_while_all_roles_are_present() -> None:
    settings = _settings()
    engine = create_engine(settings.database_url, poolclass=NullPool)
    leases = [
        RuntimePresenceLease(settings=settings, role=role)
        for role in RuntimeRole
    ]
    application = FastAPI()
    application.include_router(health.router)

    def _database() -> Iterator[Session]:
        with Session(engine) as session:
            yield session

    application.dependency_overrides[get_db] = _database
    application.dependency_overrides[get_settings] = lambda: settings
    try:
        for lease in leases:
            lease.start()
        with TestClient(application) as client:
            ready_response = client.get("/health/ready")
            assert ready_response.status_code == 200
            assert ready_response.headers["cache-control"] == "no-store"
            assert "retry-after" not in ready_response.headers
            assert ready_response.json()["status"] == "ready"
            assert ready_response.json()["runtime"]["status"] == "READY"

            leases[2].close()
            missing_response = client.get("/health/ready")
            assert missing_response.status_code == 503
            assert missing_response.headers["retry-after"] == "5"
            assert missing_response.json()["status"] == "not_ready"
            assert (
                missing_response.json()["runtime"]["roles"]["scheduler"]["status"]
                == "MISSING"
            )
    finally:
        for lease in reversed(leases):
            lease.close()
        engine.dispose()
