from __future__ import annotations

import os
from collections.abc import Iterator

import pytest
from alembic import command
from alembic.config import Config
from fastapi.testclient import TestClient
from sqlalchemy import text


def _assert_test_database() -> None:
    database_url = os.environ.get("DATABASE_URL", "")
    if not database_url.rsplit("/", 1)[-1].startswith("agentproof_test"):
        raise RuntimeError("integration tests refuse to run unless DATABASE_URL targets agentproof_test*")


@pytest.fixture(scope="session", autouse=True)
def migrated_database() -> Iterator[None]:
    _assert_test_database()
    config = Config("alembic.ini")
    config.set_main_option("sqlalchemy.url", os.environ["DATABASE_URL"])
    command.upgrade(config, "head")
    yield


@pytest.fixture(autouse=True)
def clean_business_tables(migrated_database: None) -> Iterator[None]:
    from agentproof.infrastructure.db.base import Base
    from agentproof.infrastructure.db.session import engine

    table_names = [table.name for table in reversed(Base.metadata.sorted_tables)]
    with engine.begin() as connection:
        if table_names:
            quoted = ", ".join(f'"{name}"' for name in table_names)
            connection.execute(text(f"TRUNCATE TABLE {quoted} CASCADE"))
    yield


@pytest.fixture
def client() -> Iterator[TestClient]:
    from apps.api.main import app

    with TestClient(app) as test_client:
        yield test_client

