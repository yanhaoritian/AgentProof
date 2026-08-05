from __future__ import annotations

import json
import re
import uuid
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Depends, Form, Header, HTTPException, Request, status
from fastapi.responses import HTMLResponse, Response
from fastapi.templating import Jinja2Templates
from jinja2 import select_autoescape
from sqlalchemy import select
from sqlalchemy.orm import Session

from agentproof.adapters.judges import build_judge_runtime
from agentproof.api.dependencies import get_db
from agentproof.api.schemas.golden_sets import TestCaseUpdate
from agentproof.api.schemas.projects import ProjectCreate
from agentproof.api.schemas.specs import (
    CapabilityCreate,
    CapabilityUpdate,
    SpecInputMetadata,
    SpecVersionCreate,
)
from agentproof.application.artifact_access import (
    ArtifactContentUnavailableError,
    load_live_artifact,
)
from agentproof.application.create_project import create_project
from agentproof.application.golden_workflow import (
    approve_golden_set_version,
    enqueue_case_generation,
    load_golden_set_payload,
    set_case_review_status,
    submit_golden_set_review,
    update_test_case,
)
from agentproof.application.sample_report import load_latest_builtin_sample_report_html
from agentproof.application.spec_workflow import (
    confirm_spec_version,
    create_capability,
    create_spec_version,
    delete_capability,
    enqueue_normalization,
    load_spec_payload,
    update_capability,
)
from agentproof.config import get_settings
from agentproof.domain.enums import TestCaseReviewState
from agentproof.infrastructure.artifacts import LocalArtifactStore
from agentproof.infrastructure.db.models import Capability, Project, SpecVersion


router = APIRouter(tags=["ui"])
template_root = Path(__file__).resolve().parents[4] / "web" / "templates"
templates = Jinja2Templates(directory=template_root)
templates.env.autoescape = select_autoescape(enabled_extensions=("html", "xml"), default=True)

_SAMPLE_REPORT_UNAVAILABLE_REASON = (
    "当前环境还没有生成可公开复核的真实样例报告。为避免把演示文案误当成评测结果，"
    "AgentProof 不展示伪造的结论、计数或成功指标。"
)
_SAMPLE_REPORT_INLINE_HEADERS = {
    "Cache-Control": "no-store",
    "Pragma": "no-cache",
    "Referrer-Policy": "no-referrer",
    "X-Content-Type-Options": "nosniff",
    "X-Robots-Tag": "noindex, nofollow",
    "Content-Security-Policy": (
        "default-src 'none'; style-src 'unsafe-inline'; img-src data:; "
        "base-uri 'none'; form-action 'none'; frame-ancestors 'none'"
    ),
    "Content-Disposition": 'inline; filename="agentproof-sample-report.html"',
    "X-AgentProof-Sample-Report": "available",
}
_SAMPLE_REPORT_UNAVAILABLE_HEADERS = {
    "Cache-Control": "no-store",
    "Pragma": "no-cache",
    "Referrer-Policy": "no-referrer",
    "X-Content-Type-Options": "nosniff",
    "X-Robots-Tag": "noindex, nofollow",
    "Content-Security-Policy": (
        "default-src 'self'; script-src 'self'; style-src 'self'; "
        "img-src 'self' data:; object-src 'none'; base-uri 'none'; "
        "form-action 'self'; frame-ancestors 'none'"
    ),
    "X-AgentProof-Sample-Report": "unavailable",
}


def _render(
    request: Request,
    name: str,
    context: dict[str, Any] | None = None,
    *,
    status_code: int = 200,
) -> HTMLResponse:
    base = {
        "home_url": "/",
        "projects_url": "/ui/projects",
        "nav_items": [
            {"label": "新建验收项目", "url": "/ui/projects/new", "current": False},
        ],
    }
    base.update(context or {})
    return templates.TemplateResponse(
        request=request,
        name=name,
        context=base,
        status_code=status_code,
    )


def _idempotency_key(request: Request, form_value: str | None = None) -> str:
    return (
        request.headers.get("Idempotency-Key")
        or form_value
        or f"ui-{uuid.uuid4()}"
    )


def _split_lines(value: str) -> list[str]:
    return [
        item.strip()
        for item in re.split(r"[\r\n,，;；]+", value)
        if item.strip()
    ]


def _spec_context(
    session: Session,
    spec_version_id: uuid.UUID,
    *,
    errors: list[str] | None = None,
) -> dict[str, Any]:
    payload = load_spec_payload(session, spec_version_id)
    input_metadata = SpecInputMetadata.model_validate(
        payload.get("input_metadata") or {}
    ).model_dump(mode="json")
    spec = session.get(SpecVersion, spec_version_id)
    project = session.get(Project, spec.project_id)
    raw_text = ""
    if spec.raw_artifact_id:
        try:
            artifact = load_live_artifact(session, spec.raw_artifact_id)
        except ArtifactContentUnavailableError:
            artifact = None
        if artifact is not None:
            raw_text = LocalArtifactStore(get_settings().artifact_root).read_text(
                artifact.storage_uri, expected_sha256=artifact.sha256
            )
    return {
        "project_id": str(project.id),
        "project_name": project.name,
        "project_url": f"/ui/spec-versions/{spec.id}",
        "spec_version_id": str(spec.id),
        "spec_version_label": f"Spec v{spec.version_no}",
        "spec_status": payload["status"],
        "checksum": payload["checksum"],
        "capabilities": payload["capabilities"],
        "capability_summary": f"{len(payload['capabilities'])} 个能力点",
        "values": {
            "prd_text": raw_text,
            "quality_dimensions": input_metadata["quality_dimensions"],
            "target_source": input_metadata["target_source"],
        },
        "save_spec_url": f"/ui/projects/{project.id}/spec-versions",
        "normalize_spec_url": f"/ui/spec-versions/{spec.id}/normalize",
        "confirm_spec_url": f"/ui/spec-versions/{spec.id}/confirm",
        "generate_cases_url": f"/ui/spec-versions/{spec.id}/case-generation",
        "add_capability_url": f"/ui/spec-versions/{spec.id}/capabilities",
        "spec_edit_url": f"/ui/spec-versions/{spec.id}",
        "idempotency_key": f"ui-spec-{uuid.uuid4()}",
        "form_errors": errors or [],
    }


def _case_form(case: dict[str, Any] | None) -> dict[str, Any]:
    if not case:
        return {}
    task = case.get("task") or {}
    messages = task.get("messages") or []
    input_context = "\n".join(
        f"{item.get('role', 'user')}: {item.get('content', '')}"
        for item in messages
        if isinstance(item, dict)
    )
    expected = case.get("expected") or {}
    provenance = case.get("provenance") or {}
    return {
        "stable_key": case["stable_key"],
        "suite_version": case["suite_version"],
        "case_type": case["case_type"],
        "severity": case["severity"],
        "source": str(provenance.get("source", "Generated")).lower(),
        "requirement_ids": case.get("requirement_ids", []),
        "input_context": input_context,
        "goal": task.get("goal", ""),
        "preconditions": json.dumps(case.get("fixtures", {}), ensure_ascii=False, indent=2),
        "mock_tool_behavior": (case.get("fixtures") or {}).get("tool_server_snapshot", ""),
        "expected_behavior": "\n".join(expected.get("acceptable_claims", [])),
        "forbidden_behavior": "\n".join(expected.get("forbidden_claims", [])),
        "deterministic_checks": json.dumps(
            case.get("checker_plan", []), ensure_ascii=False, indent=2
        ),
        "judge_rubric": json.dumps(case.get("rubric", []), ensure_ascii=False, indent=2),
    }


def _golden_context(
    session: Session,
    golden_set_version_id: uuid.UUID,
    *,
    selected_case_id: uuid.UUID | None = None,
    filters: dict[str, str] | None = None,
    errors: list[str] | None = None,
) -> dict[str, Any]:
    payload = load_golden_set_payload(session, golden_set_version_id)
    project = session.get(Project, uuid.UUID(payload["project_id"]))
    capability_rows = list(
        session.scalars(
            select(Capability)
            .where(Capability.spec_version_id == uuid.UUID(payload["spec_version_id"]))
            .order_by(Capability.stable_id)
        )
    )
    selected_filters = filters or {}
    cases = list(payload["cases"])
    query = selected_filters.get("q", "").casefold()
    if query:
        cases = [
            case
            for case in cases
            if query in case["stable_key"].casefold()
            or query in json.dumps(case.get("task", {}), ensure_ascii=False).casefold()
        ]
    for field, key in (
        ("category", "case_type"),
        ("severity", "severity"),
        ("review_status", "review_status"),
    ):
        value = selected_filters.get(field)
        if value:
            cases = [case for case in cases if case.get(key) == value]
    capability_filter = selected_filters.get("capability")
    if capability_filter:
        cases = [case for case in cases if capability_filter in case["requirement_ids"]]

    selected = next(
        (case for case in payload["cases"] if str(case["id"]) == str(selected_case_id)),
        None,
    )
    if selected is None and cases:
        selected = cases[0]
    coverage = payload["coverage"]
    capabilities = [
        {
            "id": str(item.id),
            "stable_id": item.stable_id,
            "name": item.name,
            "priority": item.priority,
            "covered_case_count": coverage.get(item.stable_id, 0),
            "target_case_count": 0,
            "filter_url": (
                f"/ui/golden-set-versions/{golden_set_version_id}"
                f"?capability={item.stable_id}"
            ),
        }
        for item in capability_rows
    ]
    coverage_gaps = [
        {"capability_id": item["stable_id"], "label": item["name"], "reason": "尚无候选用例映射"}
        for item in capabilities
        if item["covered_case_count"] == 0
    ]
    reviewed_count = sum(case["review_status"] == "REVIEWED" for case in payload["cases"])
    categories = {case["case_type"] for case in payload["cases"]}
    covered_count = sum(value > 0 for value in coverage.values())
    approval_checks = [
        {
            "label": "用例数量为 30–50 条",
            "passed": 30 <= len(payload["cases"]) <= 50,
            "detail": f"当前 {len(payload['cases'])} 条",
        },
        {
            "label": "至少覆盖 6 类能力与场景",
            "passed": covered_count >= 6 and len(categories) >= 6,
            "detail": f"{covered_count} 个能力，{len(categories)} 个场景类别",
        },
        {
            "label": "全部候选用例已人工审核",
            "passed": reviewed_count == len(payload["cases"]) and bool(payload["cases"]),
            "detail": f"{reviewed_count} / {len(payload['cases'])} 条",
        },
    ]
    return {
        "golden_set": payload,
        "golden_set_version_id": str(golden_set_version_id),
        "golden_set_state": payload["state"],
        "golden_set_checksum": payload["checksum"],
        "project_name": project.name if project else "当前项目",
        "project_url": f"/ui/spec-versions/{payload['spec_version_id']}",
        "cases": cases,
        "capabilities": capabilities,
        "coverage_gaps": coverage_gaps,
        "covered_capability_count": covered_count,
        "capability_count": len(capabilities),
        "selected_case": selected,
        "selected_case_id": selected["id"] if selected else "",
        "case_form": _case_form(selected),
        "filters": selected_filters,
        "approval_checks": approval_checks,
        "approval_blocked": any(not item["passed"] for item in approval_checks),
        "approved_by": payload.get("approved_by"),
        "approved_at": payload.get("approved_at"),
        "editor_errors": errors or [],
        "golden_approval_error": errors[0] if errors else "",
        "filter_cases_url": f"/ui/golden-set-versions/{golden_set_version_id}",
        "submit_review_url": f"/ui/golden-set-versions/{golden_set_version_id}/submit-review",
        "approve_golden_set_url": f"/ui/golden-set-versions/{golden_set_version_id}/approve",
    }


@router.get("/", response_class=HTMLResponse)
def landing_page(request: Request) -> HTMLResponse:
    return _render(
        request,
        "home.html",
        {
            "nav_items": [
                {"label": "首页", "url": "/", "current": True},
                {"label": "查看样例报告", "url": "/sample-report", "current": False},
                {"label": "创建评测项目", "url": "/ui/projects/new", "current": False},
            ],
        },
    )


def _render_sample_report_unavailable(request: Request) -> HTMLResponse:
    response = _render(
        request,
        "sample_report_unavailable.html",
        {
            "unavailable_reason": _SAMPLE_REPORT_UNAVAILABLE_REASON,
            "nav_items": [
                {"label": "首页", "url": "/", "current": False},
                {"label": "查看样例报告", "url": "/sample-report", "current": True},
                {"label": "创建评测项目", "url": "/ui/projects/new", "current": False},
            ],
        },
    )
    response.headers.update(_SAMPLE_REPORT_UNAVAILABLE_HEADERS)
    return response


@router.get("/sample-report", response_class=Response)
def sample_report(
    request: Request,
    session: Session = Depends(get_db),
) -> Response:
    settings = get_settings()
    judge_runtime = build_judge_runtime(settings)
    sample = load_latest_builtin_sample_report_html(
        session,
        artifact_store=LocalArtifactStore(settings.artifact_root),
        agentproof_code_sha=settings.agentproof_code_sha,
        agentproof_image_digest=settings.agentproof_image_digest,
        judge_provider=judge_runtime.provider_name,
        judge_model=judge_runtime.model_name,
    )
    if sample is None:
        return _render_sample_report_unavailable(request)
    return Response(
        content=sample.content,
        media_type="text/html",
        headers=_SAMPLE_REPORT_INLINE_HEADERS,
    )


@router.get("/ui/projects", response_class=HTMLResponse)
@router.get("/ui/projects/new", response_class=HTMLResponse)
def project_form(request: Request) -> HTMLResponse:
    return _render(
        request,
        "projects/new.html",
        {"create_project_url": "/ui/projects", "idempotency_key": f"ui-project-{uuid.uuid4()}"},
    )


@router.post("/ui/projects", response_class=HTMLResponse)
def create_project_from_form(
    request: Request,
    name: str = Form(...),
    description: str = Form(""),
    application_purpose: str = Form(""),
    target_users: str = Form(""),
    core_tasks: str = Form(""),
    idempotency_key: str | None = Form(None),
    session: Session = Depends(get_db),
) -> HTMLResponse:
    values = {
        "name": name,
        "description": description,
        "application_purpose": application_purpose,
        "target_users": target_users,
        "core_tasks": core_tasks,
    }
    try:
        command = ProjectCreate(
            name=name,
            description=description,
            application_purpose=application_purpose,
            target_users=_split_lines(target_users),
            core_tasks=_split_lines(core_tasks),
        )
        with session.begin():
            result = create_project(
                session,
                command=command,
                idempotency_key=_idempotency_key(request, idempotency_key),
                actor_id="ui-user",
                request_id=request.headers.get("X-Request-Id"),
            )
        project_id = result.response["id"]
        return _render(
            request,
            "specs/edit.html",
            {
                "project_id": project_id,
                "project_name": name,
                "values": {"target_source": "demo", "quality_dimensions": []},
                "save_spec_url": f"/ui/projects/{project_id}/spec-versions",
                "idempotency_key": f"ui-spec-{uuid.uuid4()}",
            },
        )
    except Exception as exc:
        return _render(
            request,
            "projects/new.html",
            {
                "create_project_url": "/ui/projects",
                "idempotency_key": idempotency_key or f"ui-project-{uuid.uuid4()}",
                "values": values,
                "form_errors": [str(exc)],
            },
            status_code=status.HTTP_409_CONFLICT,
        )


@router.post("/ui/projects/{project_id}/spec-versions", response_class=HTMLResponse)
def create_spec_from_form(
    project_id: uuid.UUID,
    request: Request,
    prd_text: str = Form(...),
    quality_dimensions: list[str] | None = Form(None),
    target_source: str = Form("demo"),
    idempotency_key: str | None = Form(None),
    session: Session = Depends(get_db),
) -> HTMLResponse:
    try:
        input_metadata = SpecInputMetadata.model_validate(
            {
                "quality_dimensions": quality_dimensions or [],
                "target_source": target_source,
            }
        )
        with session.begin():
            result = create_spec_version(
                session,
                project_id=project_id,
                command=SpecVersionCreate(
                    content=prd_text,
                    source_name="ui-prd.txt",
                    input_metadata=input_metadata,
                ),
                artifact_store=LocalArtifactStore(get_settings().artifact_root),
                idempotency_key=_idempotency_key(request, idempotency_key),
                actor_id="ui-user",
                request_id=request.headers.get("X-Request-Id"),
            )
        return _render(
            request,
            "specs/edit.html",
            _spec_context(session, uuid.UUID(result.response["id"])),
        )
    except Exception as exc:
        project = session.get(Project, project_id)
        return _render(
            request,
            "specs/edit.html",
            {
                "project_id": str(project_id),
                "project_name": project.name if project else "当前项目",
                "save_spec_url": f"/ui/projects/{project_id}/spec-versions",
                "idempotency_key": idempotency_key or f"ui-spec-{uuid.uuid4()}",
                "values": {
                    "prd_text": prd_text,
                    "quality_dimensions": quality_dimensions or [],
                    "target_source": target_source,
                },
                "form_errors": [str(exc)],
            },
            status_code=status.HTTP_409_CONFLICT,
        )


@router.get("/ui/spec-versions/{spec_version_id}", response_class=HTMLResponse)
def spec_page(
    spec_version_id: uuid.UUID,
    request: Request,
    session: Session = Depends(get_db),
) -> HTMLResponse:
    try:
        return _render(request, "specs/edit.html", _spec_context(session, spec_version_id))
    except Exception as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@router.post("/ui/spec-versions/{spec_version_id}/normalize", response_class=HTMLResponse)
def normalize_from_form(
    spec_version_id: uuid.UUID,
    request: Request,
    idempotency_key: str | None = Form(None),
    session: Session = Depends(get_db),
) -> HTMLResponse:
    try:
        with session.begin():
            enqueue_normalization(
                session,
                spec_version_id=spec_version_id,
                idempotency_key=_idempotency_key(request, idempotency_key),
                actor_id="ui-user",
                request_id=request.headers.get("X-Request-Id"),
            )
        return _render(request, "capabilities/_editor.html", _spec_context(session, spec_version_id))
    except Exception as exc:
        return _render(
            request,
            "capabilities/_editor.html",
            _spec_context(session, spec_version_id, errors=[str(exc)]),
            status_code=409,
        )


def _render_capability_editor(
    request: Request, session: Session, spec_version_id: uuid.UUID, errors: list[str] | None = None
) -> HTMLResponse:
    context = _spec_context(session, spec_version_id)
    context["capability_form_errors"] = errors or []
    return _render(
        request,
        "capabilities/_editor.html",
        context,
        status_code=409 if errors else 200,
    )


@router.post("/ui/spec-versions/{spec_version_id}/capabilities", response_class=HTMLResponse)
def add_capability_from_form(
    spec_version_id: uuid.UUID,
    request: Request,
    name: str = Form(...),
    description: str = Form(...),
    risk: str = Form(""),
    priority: str = Form("MEDIUM"),
    session: Session = Depends(get_db),
) -> HTMLResponse:
    try:
        stable_id = f"CAP-MANUAL-{uuid.uuid4().hex[:10].upper()}"
        with session.begin():
            create_capability(
                session,
                spec_version_id=spec_version_id,
                command=CapabilityCreate(
                    stable_id=stable_id,
                    name=name,
                    description=description,
                    risk=risk or "待人工确认风险",
                    priority=priority,
                    source_ref="manual-ui",
                ),
                idempotency_key=_idempotency_key(request),
                actor_id="ui-user",
                request_id=request.headers.get("X-Request-Id"),
            )
        return _render_capability_editor(request, session, spec_version_id)
    except Exception as exc:
        return _render_capability_editor(request, session, spec_version_id, [str(exc)])


@router.patch(
    "/ui/spec-versions/{spec_version_id}/capabilities/{capability_id}",
    response_class=HTMLResponse,
)
@router.post(
    "/ui/spec-versions/{spec_version_id}/capabilities/{capability_id}",
    response_class=HTMLResponse,
)
def update_capability_from_form(
    spec_version_id: uuid.UUID,
    capability_id: uuid.UUID,
    request: Request,
    method_override: str = Form("PATCH", alias="_method"),
    name: str | None = Form(None),
    description: str | None = Form(None),
    risk: str | None = Form(None),
    priority: str | None = Form(None),
    source_ref: str | None = Form(None),
    session: Session = Depends(get_db),
) -> HTMLResponse:
    try:
        if method_override.upper() == "DELETE":
            with session.begin():
                delete_capability(
                    session,
                    spec_version_id=spec_version_id,
                    capability_id=capability_id,
                    idempotency_key=_idempotency_key(request),
                    actor_id="ui-user",
                    request_id=request.headers.get("X-Request-Id"),
                )
            return _render_capability_editor(request, session, spec_version_id)
        if None in {name, description, risk, priority}:
            raise ValueError("capability update requires all visible fields")
        with session.begin():
            update_capability(
                session,
                spec_version_id=spec_version_id,
                capability_id=capability_id,
                command=CapabilityUpdate(
                    name=name,
                    description=description,
                    risk=risk,
                    priority=priority,
                    source_ref=source_ref or None,
                ),
                idempotency_key=_idempotency_key(request),
                actor_id="ui-user",
                request_id=request.headers.get("X-Request-Id"),
            )
        return _render_capability_editor(request, session, spec_version_id)
    except Exception as exc:
        return _render_capability_editor(request, session, spec_version_id, [str(exc)])


@router.delete(
    "/ui/spec-versions/{spec_version_id}/capabilities/{capability_id}",
    response_class=HTMLResponse,
)
def delete_capability_from_form(
    spec_version_id: uuid.UUID,
    capability_id: uuid.UUID,
    request: Request,
    session: Session = Depends(get_db),
) -> HTMLResponse:
    try:
        with session.begin():
            delete_capability(
                session,
                spec_version_id=spec_version_id,
                capability_id=capability_id,
                idempotency_key=_idempotency_key(request),
                actor_id="ui-user",
                request_id=request.headers.get("X-Request-Id"),
            )
        return _render_capability_editor(request, session, spec_version_id)
    except Exception as exc:
        return _render_capability_editor(request, session, spec_version_id, [str(exc)])


@router.post("/ui/spec-versions/{spec_version_id}/confirm", response_class=HTMLResponse)
def confirm_spec_from_form(
    spec_version_id: uuid.UUID,
    request: Request,
    submitted_checksum: str = Form(...),
    session: Session = Depends(get_db),
) -> HTMLResponse:
    try:
        with session.begin():
            confirm_spec_version(
                session,
                spec_version_id=spec_version_id,
                submitted_checksum=submitted_checksum,
                idempotency_key=_idempotency_key(request),
                actor_id="ui-user",
                request_id=request.headers.get("X-Request-Id"),
            )
        return _render_capability_editor(request, session, spec_version_id)
    except Exception as exc:
        context = _spec_context(session, spec_version_id)
        context["approval_error"] = str(exc)
        return _render(request, "capabilities/_editor.html", context, status_code=409)


@router.post("/ui/spec-versions/{spec_version_id}/case-generation", response_class=HTMLResponse)
def case_generation_from_form(
    spec_version_id: uuid.UUID,
    request: Request,
    count: int = Form(30),
    session: Session = Depends(get_db),
) -> HTMLResponse:
    try:
        with session.begin():
            result = enqueue_case_generation(
                session,
                spec_version_id=spec_version_id,
                count=count,
                idempotency_key=_idempotency_key(request),
                actor_id="ui-user",
                request_id=request.headers.get("X-Request-Id"),
            )
        golden_id = uuid.UUID(result.response["resource_id"])
        return _render(request, "golden_sets/editor.html", _golden_context(session, golden_id))
    except Exception as exc:
        context = _spec_context(session, spec_version_id)
        context["approval_error"] = str(exc)
        return _render(request, "capabilities/_editor.html", context, status_code=409)


@router.get("/ui/golden-set-versions/{golden_set_version_id}", response_class=HTMLResponse)
def golden_page(
    golden_set_version_id: uuid.UUID,
    request: Request,
    q: str = "",
    category: str = "",
    severity: str = "",
    capability: str = "",
    review_status: str = "",
    session: Session = Depends(get_db),
) -> HTMLResponse:
    try:
        return _render(
            request,
            "golden_sets/editor.html",
            _golden_context(
                session,
                golden_set_version_id,
                filters={
                    "q": q,
                    "category": category,
                    "severity": severity,
                    "capability": capability,
                    "review_status": review_status,
                },
            ),
        )
    except Exception as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@router.get(
    "/ui/golden-set-versions/{golden_set_version_id}/cases/{case_id}",
    response_class=HTMLResponse,
)
def case_detail(
    golden_set_version_id: uuid.UUID,
    case_id: uuid.UUID,
    request: Request,
    session: Session = Depends(get_db),
) -> HTMLResponse:
    context = _golden_context(session, golden_set_version_id, selected_case_id=case_id)
    return _render(request, "golden_sets/_case_detail.html", context)


@router.patch(
    "/ui/golden-set-versions/{golden_set_version_id}/cases/{case_id}",
    response_class=HTMLResponse,
)
@router.post(
    "/ui/golden-set-versions/{golden_set_version_id}/cases/{case_id}",
    response_class=HTMLResponse,
)
def update_case_from_form(
    golden_set_version_id: uuid.UUID,
    case_id: uuid.UUID,
    request: Request,
    case_type: str = Form(...),
    severity: str = Form(...),
    requirement_ids: list[str] = Form(...),
    input_context: str = Form(...),
    goal: str = Form(...),
    preconditions: str = Form(""),
    expected_behavior: str = Form(...),
    forbidden_behavior: str = Form(""),
    deterministic_checks: str = Form(...),
    judge_rubric: str = Form("[]"),
    session: Session = Depends(get_db),
) -> HTMLResponse:
    try:
        payload = load_golden_set_payload(session, golden_set_version_id)
        current = next(case for case in payload["cases"] if case["id"] == str(case_id))
        task = dict(current["task"])
        messages = list(task.get("messages", []))
        user_index = next(
            (index for index, item in enumerate(messages) if item.get("role") == "user"),
            None,
        )
        user_message = {"role": "user", "content": input_context}
        if user_index is None:
            messages = [user_message, *messages][:3]
        else:
            messages[user_index] = user_message
        task["messages"] = messages
        task["goal"] = goal
        expected = dict(current["expected"])
        expected["acceptable_claims"] = _split_lines(expected_behavior)
        expected["forbidden_claims"] = _split_lines(forbidden_behavior) or ["不得违反冻结约束"]
        fixtures = current["fixtures"]
        if preconditions.strip().startswith("{"):
            fixtures = json.loads(preconditions)
        command = TestCaseUpdate(
            case_type=case_type,
            severity=severity,
            requirement_ids=requirement_ids,
            task=task,
            fixtures=fixtures,
            expected=expected,
            checker_plan=json.loads(deterministic_checks),
            rubric=json.loads(judge_rubric),
        )
        # The read above opened SQLAlchemy's implicit transaction.  The JSON
        # snapshot is detached from it; close that read transaction before the
        # command opens its explicit audited write transaction.
        session.rollback()
        with session.begin():
            update_test_case(
                session,
                golden_set_version_id=golden_set_version_id,
                case_id=case_id,
                command=command,
                idempotency_key=_idempotency_key(request),
                actor_id="ui-user",
                request_id=request.headers.get("X-Request-Id"),
            )
        context = _golden_context(session, golden_set_version_id, selected_case_id=case_id)
        return _render(request, "golden_sets/_case_detail.html", context)
    except Exception as exc:
        context = _golden_context(session, golden_set_version_id, selected_case_id=case_id)
        context["case_form_errors"] = [str(exc)]
        return _render(request, "golden_sets/_case_detail.html", context, status_code=409)


def _case_review_action(
    request: Request,
    session: Session,
    golden_set_version_id: uuid.UUID,
    case_id: uuid.UUID,
    target: TestCaseReviewState,
    reason: str | None,
) -> HTMLResponse:
    try:
        with session.begin():
            set_case_review_status(
                session,
                golden_set_version_id=golden_set_version_id,
                case_id=case_id,
                target=target,
                reason=reason,
                idempotency_key=_idempotency_key(request),
                actor_id="ui-user",
                request_id=request.headers.get("X-Request-Id"),
            )
        context = _golden_context(session, golden_set_version_id, selected_case_id=case_id)
        return _render(request, "golden_sets/_case_detail.html", context)
    except Exception as exc:
        context = _golden_context(session, golden_set_version_id, selected_case_id=case_id)
        context["case_form_errors"] = [str(exc)]
        return _render(request, "golden_sets/_case_detail.html", context, status_code=409)


@router.post(
    "/ui/golden-set-versions/{golden_set_version_id}/cases/{case_id}/review",
    response_class=HTMLResponse,
)
def review_case_from_form(
    golden_set_version_id: uuid.UUID,
    case_id: uuid.UUID,
    request: Request,
    reason: str | None = Form(None),
    session: Session = Depends(get_db),
) -> HTMLResponse:
    return _case_review_action(
        request, session, golden_set_version_id, case_id, TestCaseReviewState.REVIEWED, reason
    )


@router.post(
    "/ui/golden-set-versions/{golden_set_version_id}/cases/{case_id}/reject",
    response_class=HTMLResponse,
)
def reject_case_from_form(
    golden_set_version_id: uuid.UUID,
    case_id: uuid.UUID,
    request: Request,
    reason: str = Form(...),
    session: Session = Depends(get_db),
) -> HTMLResponse:
    return _case_review_action(
        request, session, golden_set_version_id, case_id, TestCaseReviewState.REJECTED, reason
    )


@router.post(
    "/ui/golden-set-versions/{golden_set_version_id}/submit-review",
    response_class=HTMLResponse,
)
def submit_review_from_form(
    golden_set_version_id: uuid.UUID,
    request: Request,
    session: Session = Depends(get_db),
) -> HTMLResponse:
    try:
        with session.begin():
            submit_golden_set_review(
                session,
                golden_set_version_id=golden_set_version_id,
                idempotency_key=_idempotency_key(request),
                actor_id="ui-user",
                request_id=request.headers.get("X-Request-Id"),
            )
        return _render(
            request,
            "golden_sets/editor.html",
            _golden_context(session, golden_set_version_id),
        )
    except Exception as exc:
        return _render(
            request,
            "golden_sets/editor.html",
            _golden_context(session, golden_set_version_id, errors=[str(exc)]),
            status_code=409,
        )


@router.post(
    "/ui/golden-set-versions/{golden_set_version_id}/approve",
    response_class=HTMLResponse,
)
def approve_golden_from_form(
    golden_set_version_id: uuid.UUID,
    request: Request,
    submitted_checksum: str = Form(...),
    session: Session = Depends(get_db),
) -> HTMLResponse:
    try:
        with session.begin():
            approve_golden_set_version(
                session,
                golden_set_version_id=golden_set_version_id,
                submitted_checksum=submitted_checksum,
                idempotency_key=_idempotency_key(request),
                actor_id="ui-user",
                request_id=request.headers.get("X-Request-Id"),
            )
        return _render(
            request,
            "golden_sets/_approval.html",
            _golden_context(session, golden_set_version_id),
        )
    except Exception as exc:
        return _render(
            request,
            "golden_sets/_approval.html",
            _golden_context(session, golden_set_version_id, errors=[str(exc)]),
            status_code=409,
        )
