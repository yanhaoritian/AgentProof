from pathlib import Path

from fastapi import FastAPI
from fastapi.exceptions import RequestValidationError

from fastapi.staticfiles import StaticFiles

from agentproof.api.payload_limit import RequestBodyLimitMiddleware
from agentproof.api.routes import (
    calibration,
    golden_sets,
    health,
    evaluations,
    jobs,
    ops,
    projects,
    reports,
    runs,
    specs,
    source_audits,
    targets,
    ui,
    ui_continuous_golden_review,
    ui_day3,
    ui_guided_http,
    ui_quick_demo,
    ui_source_audit,
)
from agentproof.config import get_settings
from agentproof.api.security import (
    ShareCapabilityAccessLogMiddleware,
    redacted_validation_error_handler,
)


def create_app() -> FastAPI:
    application = FastAPI(
        title="AgentProof API",
        version="0.1.0",
        description="Control plane for AI application acceptance and regression evaluation.",
    )
    application.add_middleware(ShareCapabilityAccessLogMiddleware)
    application.add_middleware(
        RequestBodyLimitMiddleware,
        max_bytes=get_settings().max_api_request_bytes,
    )
    application.add_exception_handler(
        RequestValidationError,
        redacted_validation_error_handler,
    )
    application.include_router(health.router)
    application.include_router(calibration.router)
    application.include_router(evaluations.router)
    application.include_router(projects.router)
    application.include_router(reports.router)
    application.include_router(specs.router)
    application.include_router(source_audits.router)
    application.include_router(golden_sets.router)
    application.include_router(jobs.router)
    application.include_router(ops.router)
    application.include_router(targets.router)
    application.include_router(runs.router)
    application.include_router(ui.router)
    application.include_router(ui_continuous_golden_review.router)
    application.include_router(ui_day3.router)
    application.include_router(ui_guided_http.router)
    application.include_router(ui_quick_demo.router)
    application.include_router(ui_source_audit.router)
    static_root = Path(__file__).resolve().parents[2] / "web" / "static"
    application.mount("/static", StaticFiles(directory=static_root), name="static")
    return application


app = create_app()
