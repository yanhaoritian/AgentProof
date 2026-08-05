from __future__ import annotations

import uuid
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Response, status
from sqlalchemy.orm import Session

from agentproof.api.dependencies import get_db
from agentproof.api.schemas.calibration import JudgeCalibrationScopeResponse
from agentproof.application.judge_calibration import (
    CalibrationCapacityError,
    CalibrationScopeNotFoundError,
    load_judge_calibrations,
)


router = APIRouter(tags=["calibration"])


def _load(
    session: Session,
    *,
    scope_type: Literal["PROJECT", "WORKSPACE"],
    scope_id: uuid.UUID,
    evaluator_fingerprint: str | None,
) -> JudgeCalibrationScopeResponse:
    try:
        return load_judge_calibrations(
            session,
            scope_type=scope_type,
            scope_id=scope_id,
            evaluator_fingerprint=evaluator_fingerprint,
        )
    except CalibrationScopeNotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except CalibrationCapacityError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc


@router.get(
    "/v1/projects/{project_id}/judge-calibration",
    response_model=JudgeCalibrationScopeResponse,
)
def get_project_judge_calibration(
    project_id: uuid.UUID,
    response: Response,
    evaluator_fingerprint: str | None = Query(
        default=None,
        pattern=r"^[0-9a-f]{64}$",
    ),
    session: Session = Depends(get_db),
) -> JudgeCalibrationScopeResponse:
    response.headers["Cache-Control"] = "no-store"
    return _load(
        session,
        scope_type="PROJECT",
        scope_id=project_id,
        evaluator_fingerprint=evaluator_fingerprint,
    )


@router.get(
    "/v1/workspaces/{workspace_id}/judge-calibration",
    response_model=JudgeCalibrationScopeResponse,
)
def get_workspace_judge_calibration(
    workspace_id: uuid.UUID,
    response: Response,
    evaluator_fingerprint: str | None = Query(
        default=None,
        pattern=r"^[0-9a-f]{64}$",
    ),
    session: Session = Depends(get_db),
) -> JudgeCalibrationScopeResponse:
    response.headers["Cache-Control"] = "no-store"
    return _load(
        session,
        scope_type="WORKSPACE",
        scope_id=workspace_id,
        evaluator_fingerprint=evaluator_fingerprint,
    )


__all__ = ["router"]
