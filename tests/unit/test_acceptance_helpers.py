from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

from agentproof import day1_acceptance, day2_acceptance


@pytest.mark.parametrize(
    "guard",
    [
        day1_acceptance._require_test_database,
        day2_acceptance._require_test_database,
    ],
)
@pytest.mark.parametrize(
    "database_url",
    [
        "postgresql+psycopg://user:password@localhost:5432/agentproof_test",
        "postgresql://user@localhost/agentproof_test_local?sslmode=disable",
    ],
)
def test_acceptance_database_guards_allow_only_explicit_test_database_names(
    guard,
    database_url: str,
) -> None:
    guard(database_url)


@pytest.mark.parametrize(
    "guard",
    [
        day1_acceptance._require_test_database,
        day2_acceptance._require_test_database,
    ],
)
@pytest.mark.parametrize(
    "database_url",
    [
        "postgresql+psycopg://user:password@localhost:5432/agentproof",
        "postgresql+psycopg://user:password@localhost:5432/agentproof_local",
        "postgresql+psycopg://user:password@localhost:5432/agentproof_public",
        "postgresql+psycopg://user:password@localhost:5432/postgres",
        "not-a-database-url",
    ],
)
def test_acceptance_database_guards_reject_non_test_targets_without_connecting(
    guard,
    database_url: str,
) -> None:
    with pytest.raises(RuntimeError, match=r"test-only.*agentproof_test\*"):
        guard(database_url)


def test_acceptance_automation_uses_unambiguous_test_only_actor_ids() -> None:
    assert day1_acceptance.ACCEPTANCE_ACTOR == (
        "test-only-day1-acceptance-automation"
    )
    assert day1_acceptance.ACCEPTANCE_SEED_ACTOR == (
        "test-only-day1-acceptance-seed"
    )
    assert day2_acceptance.ACTOR == "test-only-day2-acceptance-automation"


def test_day1_entrypoint_rejects_production_database_before_opening_session(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class ForbiddenSessionLocal:
        @staticmethod
        def begin():
            raise AssertionError("the acceptance guard must run before opening a session")

    monkeypatch.setattr(day1_acceptance, "SessionLocal", ForbiddenSessionLocal)
    monkeypatch.setattr(
        day1_acceptance,
        "get_settings",
        lambda: SimpleNamespace(
            database_url="postgresql+psycopg://user:password@db/agentproof_public"
        ),
    )

    with pytest.raises(RuntimeError, match=r"Day 1 acceptance is test-only"):
        day1_acceptance.main()


def test_day2_entrypoint_rejects_production_database_before_reading_fixture_or_db(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        day2_acceptance,
        "get_settings",
        lambda: SimpleNamespace(
            database_url="postgresql+psycopg://user:password@db/agentproof_local"
        ),
    )
    monkeypatch.setattr(
        day2_acceptance,
        "_fixture_path",
        lambda: (_ for _ in ()).throw(
            AssertionError("the acceptance guard must run before reading its fixture")
        ),
    )

    with pytest.raises(RuntimeError, match=r"Day 2 acceptance is test-only"):
        asyncio.run(day2_acceptance.run_acceptance())
