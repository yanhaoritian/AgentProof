from __future__ import annotations

import os

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, inspect, text


RETENTION_HEAD = "c7d1a4e9f802"
PUBLICATION_HEAD = "d9e4b2c7f310"


def _alembic_config() -> Config:
    config = Config("alembic.ini")
    config.set_main_option("sqlalchemy.url", os.environ["DATABASE_URL"])
    return config


@pytest.mark.integration
def test_sample_publication_migration_upgrades_and_downgrades_cleanly() -> None:
    config = _alembic_config()
    engine = create_engine(os.environ["DATABASE_URL"])
    try:
        command.downgrade(config, RETENTION_HEAD)
        with engine.begin() as connection:
            assert "sample_report_publications" not in inspect(connection).get_table_names()

        command.upgrade(config, PUBLICATION_HEAD)
        with engine.begin() as connection:
            inspector = inspect(connection)
            assert "sample_report_publications" in inspector.get_table_names()
            columns = {
                item["name"]
                for item in inspector.get_columns("sample_report_publications")
            }
            assert {
                "id",
                "workspace_id",
                "report_id",
                "comparison_id",
                "baseline_run_id",
                "candidate_run_id",
                "manifest",
                "manifest_sha256",
                "published_by",
                "published_at",
                "created_at",
                "updated_at",
            } == columns
            checks = {
                item["name"]
                for item in inspector.get_check_constraints(
                    "sample_report_publications"
                )
            }
            assert {
                "ck_sample_report_publications_manifest_contract",
                "ck_sample_report_publications_manifest_sha256_format",
                "ck_sample_report_publications_published_by_nonempty",
            } <= checks
            uniques = {
                item["name"]
                for item in inspector.get_unique_constraints(
                    "sample_report_publications"
                )
            }
            assert "uq_sample_report_publications_report_id" in uniques
            triggers = set(
                connection.execute(
                    text(
                        "SELECT tgname FROM pg_trigger "
                        "WHERE tgrelid = 'sample_report_publications'::regclass "
                        "AND NOT tgisinternal"
                    )
                ).scalars()
            )
            assert triggers == {
                "trg_sample_report_publications_scope",
                "trg_sample_report_publications_append_only",
            }

        command.downgrade(config, RETENTION_HEAD)
        with engine.begin() as connection:
            assert "sample_report_publications" not in inspect(connection).get_table_names()
            functions = set(
                connection.execute(
                    text(
                        "SELECT proname FROM pg_proc WHERE proname IN ("
                        "'agentproof_validate_sample_publication_scope', "
                        "'agentproof_reject_sample_publication_mutation')"
                    )
                ).scalars()
            )
            assert functions == set()
    finally:
        command.upgrade(config, "head")
        engine.dispose()
