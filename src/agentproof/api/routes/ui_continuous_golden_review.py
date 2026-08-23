from __future__ import annotations

import uuid
from typing import Any

from fastapi import APIRouter, Depends, Form, HTTPException, Request, status
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from sqlalchemy.orm import Session

from agentproof.api.dependencies import get_db
from agentproof.api.routes.ui import (
    _render,
    _spec_target_source,
    _target_setup_url,
)
from agentproof.application.continuous_golden_review import (
    ContinuousGoldenReviewError,
    approve_continuously_reviewed_golden_set,
    bulk_review_golden_set,
    load_continuous_golden_review_view,
)
from agentproof.infrastructure.db.models import GoldenSetVersion, SpecVersion


router = APIRouter(tags=["ui-continuous-golden-review"])
_RESPONSE_HEADERS = {
    "Cache-Control": "no-store",
    "Pragma": "no-cache",
    "Referrer-Policy": "no-referrer",
    "X-Content-Type-Options": "nosniff",
    "X-Robots-Tag": "noindex, nofollow",
}


def _no_store(response: Response) -> Response:
    response.headers.update(_RESPONSE_HEADERS)
    return response


def _target_setup_context(
    session: Session,
    golden_set_version_id: uuid.UUID,
    project_id: uuid.UUID,
) -> dict[str, str]:
    golden = session.get(GoldenSetVersion, golden_set_version_id)
    spec = (
        session.get(SpecVersion, golden.spec_version_id)
        if golden is not None
        else None
    )
    is_http = _spec_target_source(spec) == "http_allowlisted"
    return {
        "target_setup_url": _target_setup_url(project_id, spec),
        "target_setup_label": "进入快速接入" if is_http else "配置待测应用",
        "target_setup_detail": (
            "下一步可以配置自己的文本型 HTTP Agent。"
            if is_http
            else "下一步可以配置这个项目的待测应用。"
        ),
    }


def _page_context(
    session: Session,
    golden_set_version_id: uuid.UUID,
    *,
    errors: list[str] | None = None,
) -> dict[str, Any]:
    review = load_continuous_golden_review_view(session, golden_set_version_id)
    base_url = f"/ui/golden-set-versions/{golden_set_version_id}/continuous-review"
    return {
        "review": review,
        "cases": review.cases,
        "form_errors": errors or [],
        "bulk_review_url": f"{base_url}/bulk-review",
        "approval_url": f"{base_url}/approve",
        **_target_setup_context(
            session,
            golden_set_version_id,
            review.project_id,
        ),
        "project_url": f"/ui/projects/{review.project_id}",
        "nav_items": [
            {"label": "项目", "url": "/ui/projects", "current": False},
            {
                "label": "连续审核",
                "url": base_url,
                "current": True,
            },
        ],
    }


@router.get(
    "/ui/golden-set-versions/{golden_set_version_id}/continuous-review",
    response_class=HTMLResponse,
)
def continuous_golden_review_page(
    golden_set_version_id: uuid.UUID,
    request: Request,
    session: Session = Depends(get_db),
) -> Response:
    try:
        context = _page_context(session, golden_set_version_id)
    except ContinuousGoldenReviewError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    return _no_store(
        _render(request, "golden_sets/continuous_review.html", context)
    )


@router.post(
    "/ui/golden-set-versions/{golden_set_version_id}/continuous-review/bulk-review",
    response_class=Response,
)
def bulk_review_golden_set_from_browser(
    golden_set_version_id: uuid.UUID,
    request: Request,
    reviewer_id: str = Form(...),
    displayed_checksum: str = Form(...),
    acknowledged_all_cases: bool = Form(False),
    session: Session = Depends(get_db),
) -> Response:
    try:
        with session.begin():
            bulk_review_golden_set(
                session,
                golden_set_version_id=golden_set_version_id,
                displayed_checksum=displayed_checksum,
                reviewer_id=reviewer_id,
                acknowledged_all_cases=acknowledged_all_cases,
                request_id=request.headers.get("X-Request-Id"),
            )
    except ContinuousGoldenReviewError as exc:
        return _no_store(
            _render(
                request,
                "golden_sets/continuous_review.html",
                _page_context(session, golden_set_version_id, errors=[str(exc)]),
                status_code=status.HTTP_409_CONFLICT,
            )
        )
    return _no_store(
        RedirectResponse(
            url=(
                f"/ui/golden-set-versions/{golden_set_version_id}"
                "/continuous-review"
            ),
            status_code=status.HTTP_303_SEE_OTHER,
        )
    )


@router.post(
    "/ui/golden-set-versions/{golden_set_version_id}/continuous-review/approve",
    response_class=Response,
)
def approve_golden_set_from_browser(
    golden_set_version_id: uuid.UUID,
    request: Request,
    reviewer_id: str = Form(...),
    displayed_checksum: str = Form(...),
    confirmed_immutable: bool = Form(False),
    session: Session = Depends(get_db),
) -> Response:
    try:
        with session.begin():
            result = approve_continuously_reviewed_golden_set(
                session,
                golden_set_version_id=golden_set_version_id,
                displayed_checksum=displayed_checksum,
                reviewer_id=reviewer_id,
                confirmed_immutable=confirmed_immutable,
                request_id=request.headers.get("X-Request-Id"),
            )
    except ContinuousGoldenReviewError as exc:
        return _no_store(
            _render(
                request,
                "golden_sets/continuous_review.html",
                _page_context(session, golden_set_version_id, errors=[str(exc)]),
                status_code=status.HTTP_409_CONFLICT,
            )
        )
    return _no_store(
        RedirectResponse(
            url=_target_setup_context(
                session,
                golden_set_version_id,
                result.project_id,
            )["target_setup_url"],
            status_code=status.HTTP_303_SEE_OTHER,
        )
    )


__all__ = ["router"]
