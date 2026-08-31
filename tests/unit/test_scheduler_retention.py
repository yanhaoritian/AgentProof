from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

from agentproof.application.artifact_retention import ArtifactRetentionResult
from apps.scheduler import main


class _Transaction:
    def __init__(self, session: object) -> None:
        self.session = session

    def __enter__(self) -> object:
        return self.session

    def __exit__(self, exc_type, exc, traceback) -> None:
        return None


class _SessionFactory:
    def __init__(self, session: object) -> None:
        self.session = session
        self.transactions = 0

    def begin(self) -> _Transaction:
        self.transactions += 1
        return _Transaction(self.session)


def test_scheduler_retention_tick_uses_configured_store_and_audited_actor(
    monkeypatch,
    tmp_path: Path,
) -> None:
    session = object()
    observed: dict[str, object] = {}
    calls = []
    expected = ArtifactRetentionResult(1, 1, 1, 0, 0)

    def fake_purge(db_session, *, artifact_store, actor_id):
        calls.append("purge")
        observed.update(
            session=db_session,
            store_root=artifact_store.root,
            actor_id=actor_id,
        )
        return expected

    factory = _SessionFactory(session)
    def fake_discover(db_session, *, artifact_store, actor_id):
        assert db_session is session
        assert actor_id == "scheduler-retention-test"
        assert artifact_store.root == tmp_path.resolve()
        calls.append("discover")
        return 0
    monkeypatch.setattr(main, "SessionLocal", factory)
    monkeypatch.setattr(main, "get_settings", lambda: SimpleNamespace(artifact_root=tmp_path))
    monkeypatch.setattr(main, "purge_expired_artifacts", fake_purge)
    monkeypatch.setattr(main, "discover_source_orphans", fake_discover)
    monkeypatch.setattr(main, "purge_source_staging", lambda *args, **kwargs: calls.append("staging") or 0)

    result = main.artifact_retention_tick("scheduler-retention-test")

    assert result == expected
    assert calls == ["discover", "staging", "purge"]
    assert factory.transactions == 2
    assert observed == {
        "session": session,
        "store_root": tmp_path.resolve(),
        "actor_id": "scheduler-retention-test",
    }
