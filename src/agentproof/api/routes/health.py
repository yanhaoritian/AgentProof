import re

from fastapi import APIRouter, Depends, Response, status
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from agentproof.api.dependencies import get_db
from agentproof.config import Settings, get_settings
from agentproof.infrastructure.runtime_presence import (
    RuntimePresenceError,
    read_runtime_readiness,
)


router = APIRouter(tags=["health"])


def _runtime_provenance(settings: Settings) -> str:
    code_is_verified = (
        re.fullmatch(r"[0-9a-f]{40}", settings.agentproof_code_sha) is not None
        and settings.agentproof_code_sha != "0" * 40
    )
    image_is_verified = (
        re.fullmatch(r"sha256:[0-9a-f]{64}", settings.agentproof_image_digest)
        is not None
        and settings.agentproof_image_digest != "sha256:" + ("0" * 64)
    )
    return "VERIFIED" if code_is_verified and image_is_verified else "UNVERIFIED_DEVELOPMENT"


@router.get("/health/live")
def live() -> dict[str, str]:
    return {"status": "ok"}


@router.get("/health/ready")
def ready(
    response: Response,
    session: Session = Depends(get_db),
    settings: Settings = Depends(get_settings),
) -> dict[str, object]:
    response.headers["Cache-Control"] = "no-store"
    try:
        session.execute(text("SELECT 1"))
    except SQLAlchemyError:
        response.status_code = status.HTTP_503_SERVICE_UNAVAILABLE
        response.headers["Retry-After"] = "5"
        return {
            "status": "not_ready",
            "code_sha": settings.agentproof_code_sha,
            "image_digest": settings.agentproof_image_digest,
            "provenance": _runtime_provenance(settings),
            "database": {"status": "UNAVAILABLE"},
            "runtime": {
                "status": "MISSING",
                "fresh_after_seconds": 20.0,
                "roles": {},
            },
        }
    try:
        runtime = read_runtime_readiness(session, settings)
    except (SQLAlchemyError, RuntimePresenceError, ValueError):
        response.status_code = status.HTTP_503_SERVICE_UNAVAILABLE
        response.headers["Retry-After"] = "5"
        return {
            "status": "not_ready",
            "code_sha": settings.agentproof_code_sha,
            "image_digest": settings.agentproof_image_digest,
            "provenance": _runtime_provenance(settings),
            "database": {"status": "READY"},
            "runtime": {
                "status": "MALFORMED",
                "fresh_after_seconds": 20.0,
                "roles": {},
            },
        }
    if not runtime.ready:
        response.status_code = status.HTTP_503_SERVICE_UNAVAILABLE
        response.headers["Retry-After"] = "5"
    return {
        "status": "ready" if runtime.ready else "not_ready",
        "code_sha": settings.agentproof_code_sha,
        "image_digest": settings.agentproof_image_digest,
        "provenance": _runtime_provenance(settings),
        "database": {"status": "READY"},
        "runtime": runtime.as_dict(),
    }
