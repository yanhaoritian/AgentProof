from __future__ import annotations

import uuid
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from agentproof.infrastructure.db.models import EvaluationRun, RunEvent


def append_run_event(
    session: Session,
    *,
    run: EvaluationRun,
    event_type: str,
    data: dict[str, Any],
) -> RunEvent:
    """Append a durable event while the caller holds the Run row lock.

    Serializing writers on ``evaluation_runs`` gives each Run a gap-free,
    reconnect-safe SSE cursor without introducing a second broker.
    """

    locked = session.scalar(
        select(EvaluationRun).where(EvaluationRun.id == run.id).with_for_update()
    )
    if locked is None:
        raise ValueError("run not found")
    current = session.scalar(
        select(func.coalesce(func.max(RunEvent.event_no), 0)).where(
            RunEvent.run_id == run.id
        )
    )
    event = RunEvent(
        run_id=run.id,
        event_no=int(current or 0) + 1,
        event_type=event_type,
        data=data,
    )
    session.add(event)
    session.flush()
    return event
