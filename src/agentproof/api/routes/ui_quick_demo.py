from __future__ import annotations

import uuid
from typing import Any

from fastapi import APIRouter, Depends, Form, Request, status
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from sqlalchemy.orm import Session

from agentproof.api.dependencies import get_db
from agentproof.api.routes.ui import _render
from agentproof.application.quick_demo import (
    QuickDemoError,
    load_quick_demo_progress,
    resolve_quick_demo_recipe,
    start_quick_demo,
)
from agentproof.application.report_access import (
    ReportAccessError,
    load_report_document_by_run,
)
from agentproof.config import get_settings
from agentproof.security.identifiers import new_opaque_machine_identifier


router = APIRouter(tags=["ui-quick-demo"])
_QUICK_DEMO_HEADERS = {
    "Cache-Control": "no-store",
    "Pragma": "no-cache",
    "Referrer-Policy": "no-referrer",
    "X-Content-Type-Options": "nosniff",
}


def _no_store(response: Response) -> Response:
    response.headers.update(_QUICK_DEMO_HEADERS)
    return response


def _review_context(
    session: Session,
    *,
    errors: list[str] | None = None,
    generation_id: str | None = None,
    idempotency_key: str | None = None,
) -> dict[str, Any]:
    settings = get_settings()
    template_judge_ready = (
        settings.control_evaluator_mode == "template"
        and settings.judge_provider.strip().lower() == "template"
    )
    recipe = (
        resolve_quick_demo_recipe(session, settings=settings)
        if template_judge_ready
        else None
    )
    return {
        "recipe_ready": recipe is not None,
        "template_judge_ready": template_judge_ready,
        "source_fixture_sha256": (
            recipe.source_fixture_sha256 if recipe is not None else ""
        ),
        "publication_manifest_sha256": (
            recipe.publication_manifest_sha256 if recipe is not None else ""
        ),
        "generation_id": generation_id
        or new_opaque_machine_identifier("quick-demo-generation"),
        "idempotency_key": idempotency_key
        or new_opaque_machine_identifier("quick-demo-ui"),
        "start_url": "/ui/quick-demo/start",
        "form_errors": errors or [],
        "nav_items": [
            {"label": "首页", "url": "/", "current": False},
            {"label": "快速体验", "url": "/ui/quick-demo", "current": True},
            {"label": "项目", "url": "/ui/projects", "current": False},
        ],
    }


@router.get("/ui/quick-demo", response_class=HTMLResponse)
def quick_demo_review(
    request: Request,
    session: Session = Depends(get_db),
) -> Response:
    return _no_store(
        _render(request, "quick_demo/review.html", _review_context(session))
    )


@router.post("/ui/quick-demo/start", response_class=Response)
def start_quick_demo_from_browser(
    request: Request,
    generation_id: str = Form(...),
    idempotency_key: str = Form(...),
    session: Session = Depends(get_db),
) -> Response:
    try:
        with session.begin():
            result = start_quick_demo(
                session,
                generation_id=generation_id,
                idempotency_key=idempotency_key,
                settings=get_settings(),
                request_id=request.headers.get("X-Request-Id"),
            )
    except QuickDemoError as exc:
        return _no_store(
            _render(
                request,
                "quick_demo/review.html",
                _review_context(
                    session,
                    errors=[str(exc)],
                    generation_id=generation_id,
                    idempotency_key=idempotency_key,
                ),
                status_code=status.HTTP_409_CONFLICT,
            )
        )
    return _no_store(
        RedirectResponse(
            url=f"/ui/quick-demo/runs/{result.baseline_run_id}",
            status_code=status.HTTP_303_SEE_OTHER,
        )
    )


def _progress_context(
    session: Session,
    *,
    baseline_run_id: uuid.UUID,
) -> dict[str, Any]:
    baseline, candidate = load_quick_demo_progress(
        session,
        baseline_run_id=baseline_run_id,
    )
    report = None
    report_error = None
    if candidate is not None and candidate.state == "COMPLETED":
        try:
            report, _document = load_report_document_by_run(session, candidate.id)
        except ReportAccessError:
            report_error = "比较 Run 已结束，但报告证据未通过完整性校验。"
    terminal_error = (
        baseline.state in {"FAILED", "CANCELLED"}
        or (
            candidate is not None
            and candidate.state in {"FAILED", "CANCELLED"}
        )
        or report_error is not None
    )
    return {
        "baseline": baseline,
        "candidate": candidate,
        "report": report,
        "report_url": f"/ui/reports/{report.id}" if report is not None else None,
        "report_error": report_error,
        "terminal_error": terminal_error,
        "polling": report is None and not terminal_error,
        "status_url": f"/ui/quick-demo/runs/{baseline.id}/status",
        "baseline_run_url": f"/ui/runs/{baseline.id}",
        "candidate_run_url": (
            f"/ui/runs/{candidate.id}" if candidate is not None else None
        ),
        "nav_items": [
            {"label": "首页", "url": "/", "current": False},
            {"label": "快速体验", "url": "/ui/quick-demo", "current": True},
            {"label": "项目", "url": "/ui/projects", "current": False},
        ],
    }


@router.get("/ui/quick-demo/runs/{baseline_run_id}", response_class=Response)
def quick_demo_progress_page(
    baseline_run_id: uuid.UUID,
    request: Request,
    session: Session = Depends(get_db),
) -> Response:
    try:
        context = _progress_context(session, baseline_run_id=baseline_run_id)
    except QuickDemoError as exc:
        return _no_store(
            _render(
                request,
                "quick_demo/progress.html",
                {
                    "load_error": str(exc),
                    "polling": False,
                    "nav_items": [
                        {"label": "首页", "url": "/", "current": False},
                        {"label": "快速体验", "url": "/ui/quick-demo", "current": True},
                    ],
                },
                status_code=status.HTTP_404_NOT_FOUND,
            )
        )
    if context["report_url"]:
        return _no_store(
            RedirectResponse(
                url=str(context["report_url"]),
                status_code=status.HTTP_303_SEE_OTHER,
            )
        )
    return _no_store(_render(request, "quick_demo/progress.html", context))


@router.get(
    "/ui/quick-demo/runs/{baseline_run_id}/status",
    response_class=Response,
)
def quick_demo_progress_status(
    baseline_run_id: uuid.UUID,
    request: Request,
    session: Session = Depends(get_db),
) -> Response:
    try:
        context = _progress_context(session, baseline_run_id=baseline_run_id)
    except QuickDemoError:
        return _no_store(Response(status_code=status.HTTP_404_NOT_FOUND))
    if context["report_url"]:
        return _no_store(
            Response(
                status_code=status.HTTP_204_NO_CONTENT,
                headers={"HX-Redirect": str(context["report_url"])},
            )
        )
    return _no_store(_render(request, "quick_demo/_progress.html", context))


__all__ = ["router"]
