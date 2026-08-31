import asyncio
import logging
import signal

from agentproof.config import get_settings
from agentproof.application.artifact_retention import (
    ArtifactRetentionResult,
    purge_expired_artifacts,
)
from agentproof.application.day2_processors import mark_dead_control_resource
from agentproof.application.day4_processors import mark_dead_evaluation_resource
from agentproof.application.day5_processors import mark_dead_day5_resource
from agentproof.application.runner_processor import mark_dead_runner_resource
from agentproof.application.source_audit_processor import mark_dead_source_resource
from agentproof.application.source_artifact_cleanup import discover_source_orphans, purge_source_staging
from agentproof.infrastructure.db.models import Job
from agentproof.infrastructure.db.session import SessionLocal
from agentproof.infrastructure.artifacts import LocalArtifactStore
from agentproof.infrastructure.jobs.postgres_queue import (
    recover_expired_leases,
    release_due_retries,
)
from agentproof.infrastructure.runtime_presence import RuntimePresenceLease, RuntimeRole
from agentproof.logging import configure_logging
from agentproof.security.identifiers import new_opaque_machine_identifier


def _mark_dead_resource(session: object, job: Job, actor_id: str) -> None:
    if job.kind == "audit_source":
        mark_dead_source_resource(session, job, actor_id)
    elif job.kind == "execute_case":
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


def artifact_retention_tick(scheduler_id: str) -> ArtifactRetentionResult:
    settings = get_settings()
    # Commit orphan maintenance receipts before unlinking any content. A crash
    # between the two transactions leaves a recoverable normal retention row.
    with SessionLocal.begin() as session:
        discover_source_orphans(
            session, artifact_store=LocalArtifactStore(settings.artifact_root),
            actor_id=scheduler_id,
        )
    with SessionLocal.begin() as session:
        purge_source_staging(
            session, artifact_store=LocalArtifactStore(settings.artifact_root),
            actor_id=scheduler_id,
        )
        return purge_expired_artifacts(
            session,
            artifact_store=LocalArtifactStore(settings.artifact_root),
            actor_id=scheduler_id,
        )


async def run() -> None:
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for signal_name in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(signal_name, stop.set)

    logger = logging.getLogger("agentproof.scheduler")
    scheduler_id = new_opaque_machine_identifier("scheduler")
    next_retention_scan = 0.0
    presence = RuntimePresenceLease(
        settings=get_settings(),
        role=RuntimeRole.SCHEDULER,
    )
    try:
        presence.start()
        logger.info("scheduler started")
        while not stop.is_set():
            try:
                expired, released = await asyncio.to_thread(scheduler_tick, scheduler_id)
                if expired or released:
                    logger.info("queue recovery tick expired=%d released=%d", expired, released)
            except Exception:
                logger.exception("queue recovery tick failed")
            if loop.time() >= next_retention_scan:
                try:
                    retained = await asyncio.to_thread(
                        artifact_retention_tick,
                        scheduler_id,
                    )
                    if retained.eligible_count or retained.failed_count:
                        logger.info(
                            "artifact retention tick eligible=%d tombstoned=%d "
                            "physical_deleted=%d already_missing=%d failed=%d",
                            retained.eligible_count,
                            retained.tombstoned_count,
                            retained.physical_deleted_count,
                            retained.already_missing_count,
                            retained.failed_count,
                        )
                except Exception:
                    logger.exception("artifact retention tick failed")
                finally:
                    next_retention_scan = loop.time() + 60.0
            try:
                await asyncio.wait_for(stop.wait(), timeout=2.0)
            except TimeoutError:
                pass
    finally:
        presence.close()
        logger.info("scheduler stopped")


def main() -> None:
    configure_logging(get_settings().log_level)
    asyncio.run(run())


if __name__ == "__main__":
    main()
