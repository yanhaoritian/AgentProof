from __future__ import annotations

from fastapi import APIRouter, Depends, Response
from sqlalchemy.orm import Session

from agentproof.api.dependencies import get_db
from agentproof.api.schemas.ops import OpsMetricsResponse
from agentproof.application.operational_metrics import load_operational_metrics


router = APIRouter(prefix="/v1/ops", tags=["ops"])


@router.get("/metrics", response_model=OpsMetricsResponse)
def get_metrics(
    response: Response,
    session: Session = Depends(get_db),
) -> OpsMetricsResponse:
    response.headers["Cache-Control"] = "no-store"
    return load_operational_metrics(session)


__all__ = ["router"]
