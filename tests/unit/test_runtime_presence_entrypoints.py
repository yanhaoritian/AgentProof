from __future__ import annotations

import asyncio

import pytest

from apps.scheduler import main as scheduler_main
from apps.worker import main as worker_main
from agentproof.config import Settings


class _PresenceSpy:
    def __init__(self, events: list[str], **kwargs: object) -> None:
        self.events = events
        self.kwargs = kwargs

    def start(self) -> None:
        self.events.append("presence.start")

    def close(self) -> None:
        self.events.append("presence.close")


async def _without_platform_signal_handlers(awaitable: object) -> object:
    loop = asyncio.get_running_loop()
    original = loop.add_signal_handler
    loop.add_signal_handler = lambda *_args: None  # type: ignore[method-assign]
    try:
        return await awaitable  # type: ignore[misc]
    finally:
        loop.add_signal_handler = original  # type: ignore[method-assign]


def test_control_registers_degraded_presence_before_consuming_jobs_and_closes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    events: list[str] = []
    observed: dict[str, object] = {}
    settings = Settings(_env_file=None, app_role="worker-control")

    def fake_presence(**kwargs: object) -> _PresenceSpy:
        observed.update(kwargs)
        return _PresenceSpy(events, **kwargs)

    async def stop_after_first_control_job(**_kwargs: object) -> bool:
        events.append("control.process")
        raise RuntimeError("synthetic processor stop")

    monkeypatch.setattr(worker_main, "get_settings", lambda: settings)
    monkeypatch.setattr(
        worker_main,
        "build_casegen_provider",
        lambda: worker_main.UnavailableCaseGenProvider(),
    )
    monkeypatch.setattr(
        worker_main,
        "build_control_judge_runtime_or_unavailable",
        lambda _settings: None,
    )
    monkeypatch.setattr(worker_main, "RuntimePresenceLease", fake_presence)
    monkeypatch.setattr(
        worker_main,
        "process_one_control_job",
        stop_after_first_control_job,
    )

    with pytest.raises(RuntimeError, match="synthetic processor stop"):
        asyncio.run(_without_platform_signal_handlers(worker_main.run("control")))

    assert events == ["presence.start", "control.process", "presence.close"]
    assert observed["role"] is worker_main.RuntimeRole.WORKER_CONTROL
    assert observed["capability_mask"] == 0


def test_presence_start_failure_calls_no_worker_processor_and_still_closes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    events: list[str] = []
    settings = Settings(_env_file=None, app_role="worker-runner")

    class _FailingPresence(_PresenceSpy):
        def start(self) -> None:
            super().start()
            raise RuntimeError("synthetic presence start failure")

    def forbidden_processor(**_kwargs: object) -> bool:
        events.append("runner.process")
        raise AssertionError("processor must not run without presence")

    monkeypatch.setattr(worker_main, "get_settings", lambda: settings)
    monkeypatch.setattr(
        worker_main,
        "RuntimePresenceLease",
        lambda **kwargs: _FailingPresence(events, **kwargs),
    )
    monkeypatch.setattr(worker_main, "process_one_runner_job", forbidden_processor)

    with pytest.raises(RuntimeError, match="synthetic presence start failure"):
        asyncio.run(_without_platform_signal_handlers(worker_main.run("runner")))

    assert events == ["presence.start", "presence.close"]


def test_scheduler_registers_presence_before_first_tick_and_closes_on_cancel(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    events: list[str] = []
    settings = Settings(_env_file=None, app_role="scheduler")

    def cancel_first_tick(_scheduler_id: str) -> tuple[int, int]:
        events.append("scheduler.tick")
        raise asyncio.CancelledError

    monkeypatch.setattr(scheduler_main, "get_settings", lambda: settings)
    monkeypatch.setattr(
        scheduler_main,
        "RuntimePresenceLease",
        lambda **kwargs: _PresenceSpy(events, **kwargs),
    )
    monkeypatch.setattr(scheduler_main, "scheduler_tick", cancel_first_tick)

    with pytest.raises(asyncio.CancelledError):
        asyncio.run(_without_platform_signal_handlers(scheduler_main.run()))

    assert events == ["presence.start", "scheduler.tick", "presence.close"]

