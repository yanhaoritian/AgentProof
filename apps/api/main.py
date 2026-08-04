from pathlib import Path

from fastapi import FastAPI

from fastapi.staticfiles import StaticFiles

from agentproof.api.routes import (
    golden_sets,
    health,
    jobs,
    projects,
    runs,
    specs,
    targets,
    ui,
    ui_day3,
)


def create_app() -> FastAPI:
    application = FastAPI(
        title="AgentProof API",
        version="0.1.0",
        description="Control plane for AI application acceptance and regression evaluation.",
    )
    application.include_router(health.router)
    application.include_router(projects.router)
    application.include_router(specs.router)
    application.include_router(golden_sets.router)
    application.include_router(jobs.router)
    application.include_router(targets.router)
    application.include_router(runs.router)
    application.include_router(ui.router)
    application.include_router(ui_day3.router)
    static_root = Path(__file__).resolve().parents[2] / "web" / "static"
    application.mount("/static", StaticFiles(directory=static_root), name="static")
    return application


app = create_app()
