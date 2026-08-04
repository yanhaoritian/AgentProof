import asyncio
import logging
import signal
import uuid

from agentproof.config import get_settings
from agentproof.application.day2_processors import mark_dead_control_resource
from agentproof.application.day4_processors import mark_dead_evaluation_resource
from agentproof.application.day5_processors import mark_dead_day5_resource
from agentproof.application.runner_processor import mark_dead_runner_resource
from agentproof.infrastructure.db.models import Job
from agentproof.infrastructure.db.session import SessionLocal
from agentproof.infrastructure.jobs.postgres_queue import (
    recover_expired_leases,
    release_due_retries,
)
from agentproof.logging import configure_logging


def _mark_dead_resource(session: object, job: Job, actor_id: str) -> None:
    if job.kind == "execute_case":
        mark_dead_runner_resource(session, job, actor_id)
    elif job.kind in {"run_checkers", "run_judge"}:
        mark_dead_evaluation_resource(session, job, actor_id)
    elif job.kind in {"diagnose_case", "compare_versions", "aggregate_run", "render_report"}:
        mark_dead_day5_resource(session, job, actor_id)
    else:
        mark_dead_control_resource(session, job, actor_id)


def scheduler_tick(scheduler_id: str) -> tuple[int, int]:
    with SessionLocal.begin() as session:
        expired = recover_expired_leases(
            session,
            scheduler_id=scheduler_id,
            on_dead=_mark_dead_resource,
        )
        released = release_due_retries(session, scheduler_id=scheduler_id)
    return expired, released


async def run() -> None:
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for signal_name in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(signal_name, stop.set)

    logger = logging.getLogger("agentproof.scheduler")
    scheduler_id = f"scheduler-{uuid.uuid4()}"
    logger.info("scheduler started")
    while not stop.is_set():
        try:
            expired, released = await asyncio.to_thread(scheduler_tick, scheduler_id)
            if expired or released:
                logger.info("queue recovery tick expired=%d released=%d", expired, released)
        except Exception:
            logger.exception("queue recovery tick failed")
        try:
            await asyncio.wait_for(stop.wait(), timeout=2.0)
        except TimeoutError:
            pass
    logger.info("scheduler stopped")


def main() -> None:
    configure_logging(get_settings().log_level)
    asyncio.run(run())


if __name__ == "__main__":
    main()
