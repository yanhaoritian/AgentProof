from fastapi import FastAPI

from agentproof.api.routes import health, projects, runs


def create_app() -> FastAPI:
    application = FastAPI(
        title="AgentProof API",
        version="0.1.0",
        description="Control plane for AI application acceptance and regression evaluation.",
    )
    application.include_router(health.router)
    application.include_router(projects.router)
    application.include_router(runs.router)
    return application


app = create_app()
