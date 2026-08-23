from __future__ import annotations

import hashlib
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

from agentproof.adapters.judges import (
    JUDGE_PROMPT_VERSION,
    JudgeEvaluatorDescriptor,
    TemplateJudgeProvider,
)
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
from agentproof.infrastructure.db.models import (
    Capability,
    EvaluationRun,
    GoldenSetVersion,
    Project,
    Report,
    SpecVersion,
    Target,
    TargetVersion,
)
from agentproof.security.identifiers import new_opaque_machine_identifier


router = APIRouter(tags=["ui"])
template_root = Path(__file__).resolve().parents[4] / "web" / "templates"
static_root = Path(__file__).resolve().parents[4] / "web" / "static"
templates = Jinja2Templates(directory=template_root)
templates.env.autoescape = select_autoescape(enabled_extensions=("html", "xml"), default=True)
templates.env.policies["json.dumps_kwargs"] = {
    **templates.env.policies.get("json.dumps_kwargs", {}),
    # Human Gate reviewers must be able to read Chinese case content directly.
    # Jinja's tojson filter still escapes HTML-significant characters.
    "ensure_ascii": False,
}
_static_hasher = hashlib.sha256()
for _static_name in ("app.css", "app.js"):
    _static_hasher.update(_static_name.encode("utf-8"))
    _static_hasher.update((static_root / _static_name).read_bytes())
_STATIC_ASSET_VERSION = _static_hasher.hexdigest()[:12]

_SAMPLE_REPORT_UNAVAILABLE_REASON = (
    "当前环境还没有生成可公开复核的真实样例报告。为避免把演示文案误当成评测结果，"
    "AgentProof 不展示伪造的结论、计数或成功指标。"
)
_SAMPLE_REPORT_TEMPLATE_PROVIDER = TemplateJudgeProvider()
_SAMPLE_REPORT_JUDGE_DESCRIPTOR = JudgeEvaluatorDescriptor(
    provider_name="template",
    model_name="offline-exact-evidence-v1",
    prompt_version=JUDGE_PROMPT_VERSION,
    prompt_sha256=_SAMPLE_REPORT_TEMPLATE_PROVIDER.prompt_sha256,
    evaluator_fingerprint=_SAMPLE_REPORT_TEMPLATE_PROVIDER.evaluator_fingerprint,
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
        "static_version": _STATIC_ASSET_VERSION,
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
        or new_opaque_machine_identifier("ui")
    )


def _split_lines(value: str) -> list[str]:
    return [
        item.strip()
        for item in re.split(r"[\r\n,，;；]+", value)
        if item.strip()
    ]


_HTTP_ONBOARDING_FLOW = "http"
_QUICK_CONNECT_RETURN_TO = "quick-connect"
_GUIDED_HTTP_RUN_RECEIPT_SCHEMA = "agentproof.guided-http-run-receipt.v1"
_GUIDED_HTTP_RESUMABLE_STATUSES = frozenset({"VALIDATING", "QUEUED", "FAILED"})


def _http_onboarding_context(
    flow: str | None,
    return_to: str | None,
) -> dict[str, str]:
    """Keep the browser continuation contract closed to one known-safe path."""

    if flow == _HTTP_ONBOARDING_FLOW and return_to == _QUICK_CONNECT_RETURN_TO:
        return {
            "flow": _HTTP_ONBOARDING_FLOW,
            "return_to": _QUICK_CONNECT_RETURN_TO,
        }
    return {"flow": "", "return_to": ""}


def _spec_target_source(spec: object | None) -> str | None:
    metadata = getattr(spec, "input_metadata", None)
    if not isinstance(metadata, dict):
        return None
    source = metadata.get("target_source")
    return source if isinstance(source, str) else None


def _target_setup_url(project_id: uuid.UUID | str, spec: object | None) -> str:
    if _spec_target_source(spec) == "http_allowlisted":
        return f"/ui/projects/{project_id}/quick-connect"
    return f"/ui/projects/{project_id}/targets"


def _entity_activity_at(entity: object | None) -> object | None:
    if entity is None:
        return None
    return getattr(entity, "updated_at", None) or getattr(entity, "created_at", None)


def _resumable_guided_http_version(
    target_versions: list[TargetVersion],
    run: EvaluationRun | None,
) -> tuple[TargetVersion, str] | None:
    """Resolve only the newest persisted guided attempt for project recovery.

    A completed older Run must not hide a newer Dry Run or launch failure.  In
    the opposite direction, the immutable guided receipt remains on the Target
    after launch, so a newer formal Run must take precedence over that receipt.
    """

    candidates: list[tuple[TargetVersion, str]] = []
    for version in target_versions:
        validation = getattr(version, "last_validation", None)
        if not isinstance(validation, dict):
            continue
        receipt = validation.get("guided_run")
        if not isinstance(receipt, dict):
            continue
        status_code = receipt.get("status")
        if (
            receipt.get("schema_version") == _GUIDED_HTTP_RUN_RECEIPT_SCHEMA
            and status_code in _GUIDED_HTTP_RESUMABLE_STATUSES
            and receipt.get("target_version_id") == str(version.id)
        ):
            candidates.append((version, str(status_code)))
    if not candidates:
        return None
    newest_version, status_code = max(
        candidates,
        key=lambda item: (
            _entity_activity_at(item[0]),
            str(item[0].id),
        ),
    )
    run_target_version_id = getattr(run, "target_version_id", None)
    if run_target_version_id == newest_version.id:
        return None
    if status_code in {"VALIDATING", "QUEUED"}:
        return newest_version, status_code

    run_activity_at = _entity_activity_at(run)
    version_activity_at = _entity_activity_at(newest_version)
    newer_target_activity = max(
        (
            activity
            for version in target_versions
            if version.id != newest_version.id
            for activity in (_entity_activity_at(version),)
            if activity is not None
        ),
        default=None,
    )
    if (
        version_activity_at is not None
        and (
            (run_activity_at is not None and run_activity_at >= version_activity_at)
            or (
                newer_target_activity is not None
                and newer_target_activity >= version_activity_at
            )
        )
    ):
        return None
    return newest_version, str(status_code)


def _guided_resume_has_priority(
    guided_resume: tuple[TargetVersion, str] | None,
    *,
    spec: SpecVersion | None,
    golden_set: GoldenSetVersion | None,
) -> bool:
    if guided_resume is None:
        return False
    version, status_code = guided_resume
    if status_code in {"VALIDATING", "QUEUED"}:
        return True
    guided_activity = _entity_activity_at(version)
    later_configuration = max(
        (
            activity
            for activity in (
                _entity_activity_at(spec),
                _entity_activity_at(golden_set),
            )
            if activity is not None
        ),
        default=None,
    )
    return later_configuration is None or guided_activity >= later_configuration


def _project_progress(
    project: Project,
    *,
    spec: SpecVersion | None,
    golden_set: GoldenSetVersion | None,
    targets: list[Target],
    target_versions: list[TargetVersion],
    run: EvaluationRun | None,
    report: Report | None,
) -> dict[str, Any]:
    """Return the single resumable P0 step for one project.

    This is navigation-only projection.  It never mutates persisted state and
    deliberately derives progress from the domain states already stored by the
    explicit state machines.
    """

    guided_resume = _resumable_guided_http_version(target_versions, run)
    guided_has_priority = _guided_resume_has_priority(
        guided_resume,
        spec=spec,
        golden_set=golden_set,
    )

    if spec is None:
        stage = "定义验收标准"
        stage_detail = "尚未录入 Spec"
        continue_label = "录入 Spec"
        continue_url = f"/ui/projects/{project.id}/spec-versions/new"
    elif guided_has_priority:
        assert guided_resume is not None
        guided_version, guided_status = guided_resume
        if guided_status == "VALIDATING":
            stage = "验证待测 Agent"
            stage_detail = "单例 Dry Run 正在后台执行"
            continue_label = "查看自动测试进度"
        elif guided_status == "QUEUED":
            stage = "启动评测"
            stage_detail = "Dry Run 已收敛，正式 Run 正在幂等创建"
            continue_label = "查看自动测试进度"
        else:
            stage = "修正接入配置"
            stage_detail = "自动测试已安全停止，等待修正后创建新版本"
            continue_label = "查看失败原因并重试"
        continue_url = f"/ui/guided-http/{guided_version.id}"
    elif spec.status != "CONFIRMED":
        stage = "定义验收标准"
        stage_detail = f"Spec v{spec.version_no} · {spec.status}"
        continue_label = "确认能力与风险"
        continue_url = f"/ui/spec-versions/{spec.id}"
    elif golden_set is None:
        stage = "形成 Golden Set"
        stage_detail = f"Spec v{spec.version_no} 已确认"
        continue_label = "生成 Golden Set"
        continue_url = f"/ui/spec-versions/{spec.id}"
    elif golden_set.state != "APPROVED":
        stage = "形成 Golden Set"
        stage_detail = f"Golden Set v{golden_set.version_no} · {golden_set.state}"
        continue_label = "审核 Golden Set"
        continue_url = f"/ui/golden-set-versions/{golden_set.id}"
    elif not targets:
        stage = "准备待测应用"
        stage_detail = "Golden Set 已批准，尚未配置 Target"
        if _spec_target_source(spec) == "http_allowlisted":
            continue_label = "快速接入 Agent"
        else:
            continue_label = "配置待测应用"
        continue_url = _target_setup_url(project.id, spec)
    elif not any(version.state == "READY" for version in target_versions):
        stage = "准备待测应用"
        stage_detail = "Target 尚未通过 Dry Run"
        continue_label = "完成 Target Dry Run"
        continue_url = f"/ui/projects/{project.id}/targets"
    elif run is None:
        stage = "运行评测"
        stage_detail = "Golden Set 与 Target 已就绪"
        continue_label = "创建评测 Run"
        continue_url = f"/ui/projects/{project.id}/runs"
    elif run.state not in {"COMPLETED", "CANCELLED", "FAILED"}:
        stage = "运行评测"
        stage_detail = f"最新 Run · {run.state}"
        continue_label = "查看运行进度"
        continue_url = f"/ui/runs/{run.id}"
    elif run.state == "COMPLETED" and report is not None:
        stage = "查看评测报告"
        stage_detail = f"最新报告 · {report.decision}"
        continue_label = "查看最新报告"
        continue_url = f"/ui/reports/{report.id}"
    elif run.state == "COMPLETED":
        stage = "查看评测结果"
        stage_detail = "Run 已完成，报告仍在生成或不可用"
        continue_label = "查看运行结果"
        continue_url = f"/ui/runs/{run.id}"
    else:
        stage = "运行评测"
        stage_detail = f"最新 Run · {run.state}"
        continue_label = "创建下一次 Run"
        continue_url = f"/ui/projects/{project.id}/runs"

    activity_candidates = [
        item.updated_at
        for item in (project, spec, golden_set, run, report)
        if item is not None and item.updated_at is not None
    ]
    activity_candidates.extend(
        item.updated_at
        for item in (*targets, *target_versions)
        if item.updated_at is not None
    )
    last_activity = max(activity_candidates) if activity_candidates else project.created_at
    return {
        "id": str(project.id),
        "name": project.name,
        "description": project.description,
        "stage": stage,
        "stage_detail": stage_detail,
        "continue_label": continue_label,
        "continue_url": continue_url,
        "last_activity_at": last_activity.isoformat(),
        "_last_activity": last_activity,
    }


def _project_list_context(session: Session) -> dict[str, Any]:
    projects = list(
        session.scalars(
            select(Project).order_by(Project.created_at.desc(), Project.name)
        )
    )
    project_ids = [project.id for project in projects]
    if not project_ids:
        return {
            "projects": [],
            "recent_project": None,
            "remaining_projects": [],
            "new_project_url": "/ui/projects/new",
        }

    specs = list(
        session.scalars(
            select(SpecVersion)
            .where(SpecVersion.project_id.in_(project_ids))
            .order_by(SpecVersion.project_id, SpecVersion.version_no.desc())
        )
    )
    latest_spec_by_project: dict[uuid.UUID, SpecVersion] = {}
    for spec in specs:
        latest_spec_by_project.setdefault(spec.project_id, spec)

    golden_sets = list(
        session.scalars(
            select(GoldenSetVersion)
            .where(GoldenSetVersion.project_id.in_(project_ids))
            .order_by(GoldenSetVersion.project_id, GoldenSetVersion.version_no.desc())
        )
    )
    latest_golden_by_project: dict[uuid.UUID, GoldenSetVersion] = {}
    for golden_set in golden_sets:
        latest_golden_by_project.setdefault(golden_set.project_id, golden_set)

    targets = list(
        session.scalars(
            select(Target)
            .where(Target.project_id.in_(project_ids))
            .order_by(Target.project_id, Target.created_at.desc())
        )
    )
    targets_by_project: dict[uuid.UUID, list[Target]] = {}
    target_project_by_id: dict[uuid.UUID, uuid.UUID] = {}
    for target in targets:
        targets_by_project.setdefault(target.project_id, []).append(target)
        target_project_by_id[target.id] = target.project_id

    target_versions = (
        list(
            session.scalars(
                select(TargetVersion)
                .where(TargetVersion.target_id.in_(list(target_project_by_id)))
                .order_by(TargetVersion.target_id, TargetVersion.version_no.desc())
            )
        )
        if target_project_by_id
        else []
    )
    versions_by_project: dict[uuid.UUID, list[TargetVersion]] = {}
    for version in target_versions:
        project_id = target_project_by_id[version.target_id]
        versions_by_project.setdefault(project_id, []).append(version)

    runs = list(
        session.scalars(
            select(EvaluationRun)
            .where(EvaluationRun.project_id.in_(project_ids))
            .order_by(EvaluationRun.project_id, EvaluationRun.created_at.desc())
        )
    )
    latest_run_by_project: dict[uuid.UUID, EvaluationRun] = {}
    for run in runs:
        latest_run_by_project.setdefault(run.project_id, run)

    latest_run_ids = [run.id for run in latest_run_by_project.values()]
    reports = (
        list(session.scalars(select(Report).where(Report.run_id.in_(latest_run_ids))))
        if latest_run_ids
        else []
    )
    report_by_run = {report.run_id: report for report in reports}

    cards = []
    for project in projects:
        run = latest_run_by_project.get(project.id)
        cards.append(
            _project_progress(
                project,
                spec=latest_spec_by_project.get(project.id),
                golden_set=latest_golden_by_project.get(project.id),
                targets=targets_by_project.get(project.id, []),
                target_versions=versions_by_project.get(project.id, []),
                run=run,
                report=report_by_run.get(run.id) if run is not None else None,
            )
        )
    cards.sort(key=lambda item: item["_last_activity"], reverse=True)
    for card in cards:
        card.pop("_last_activity")
    return {
        "projects": cards,
        "recent_project": cards[0],
        "remaining_projects": cards[1:],
        "new_project_url": "/ui/projects/new",
    }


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
    onboarding = (
        _http_onboarding_context(
            _HTTP_ONBOARDING_FLOW,
            _QUICK_CONNECT_RETURN_TO,
        )
        if input_metadata["target_source"] == "http_allowlisted"
        else _http_onboarding_context(None, None)
    )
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
        "idempotency_key": new_opaque_machine_identifier("ui-spec"),
        "form_errors": errors or [],
        **onboarding,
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
    spec = session.get(SpecVersion, uuid.UUID(payload["spec_version_id"]))
    target_setup_url = _target_setup_url(payload["project_id"], spec)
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
        "targets_url": target_setup_url,
        "targets_label": (
            "下一步：快速接入 Agent"
            if _spec_target_source(spec) == "http_allowlisted"
            else "下一步：配置待测应用"
        ),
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
            "quick_demo_generation_id": new_opaque_machine_identifier(
                "quick-demo-generation"
            ),
            "quick_demo_idempotency_key": new_opaque_machine_identifier(
                "quick-demo-ui"
            ),
            "nav_items": [
                {"label": "首页", "url": "/", "current": True},
                {"label": "快速体验", "url": "/ui/quick-demo", "current": False},
                {"label": "测试我的 Agent", "url": "/ui/test-my-agent", "current": False},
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
    sample = load_latest_builtin_sample_report_html(
        session,
        artifact_store=LocalArtifactStore(settings.artifact_root),
        agentproof_code_sha=settings.agentproof_code_sha,
        agentproof_image_digest=settings.agentproof_image_digest,
        judge_provider=_SAMPLE_REPORT_JUDGE_DESCRIPTOR.provider_name,
        judge_model=_SAMPLE_REPORT_JUDGE_DESCRIPTOR.model_name,
    )
    if sample is None:
        return _render_sample_report_unavailable(request)
    return Response(
        content=sample.content,
        media_type="text/html",
        headers=_SAMPLE_REPORT_INLINE_HEADERS,
    )


@router.get("/ui/projects/new", response_class=HTMLResponse)
def project_form(
    request: Request,
    flow: str | None = None,
    return_to: str | None = None,
) -> HTMLResponse:
    onboarding = _http_onboarding_context(flow, return_to)
    return _render(
        request,
        "projects/new.html",
        {
            "create_project_url": "/ui/projects",
            "idempotency_key": new_opaque_machine_identifier("ui-project"),
            **onboarding,
            "nav_items": [
                {"label": "项目", "url": "/ui/projects", "current": False},
                {"label": "新建验收项目", "url": "/ui/projects/new", "current": True},
            ],
        },
    )


@router.get("/ui/projects", response_class=HTMLResponse)
def project_list_page(
    request: Request,
    session: Session = Depends(get_db),
) -> HTMLResponse:
    context = _project_list_context(session)
    context["nav_items"] = [
        {"label": "项目", "url": "/ui/projects", "current": True},
        {"label": "新建验收项目", "url": "/ui/projects/new", "current": False},
    ]
    return _render(request, "projects/index.html", context)


@router.get("/ui/projects/{project_id}/spec-versions/new", response_class=HTMLResponse)
def new_spec_page(
    project_id: uuid.UUID,
    request: Request,
    flow: str | None = None,
    return_to: str | None = None,
    session: Session = Depends(get_db),
) -> HTMLResponse:
    project = session.get(Project, project_id)
    if project is None:
        raise HTTPException(status_code=404, detail="project not found")
    onboarding = _http_onboarding_context(flow, return_to)
    target_source = "http_allowlisted" if onboarding["flow"] else "demo"
    return _render(
        request,
        "specs/edit.html",
        {
            "project_id": str(project.id),
            "project_name": project.name,
            "project_url": "/ui/projects",
            "values": {"target_source": target_source, "quality_dimensions": []},
            "save_spec_url": f"/ui/projects/{project.id}/spec-versions",
            "idempotency_key": new_opaque_machine_identifier("ui-spec"),
            **onboarding,
        },
    )


@router.post("/ui/projects", response_class=HTMLResponse)
def create_project_from_form(
    request: Request,
    name: str = Form(...),
    description: str = Form(""),
    application_purpose: str = Form(""),
    target_users: str = Form(""),
    core_tasks: str = Form(""),
    flow: str | None = Form(None),
    return_to: str | None = Form(None),
    idempotency_key: str | None = Form(None),
    session: Session = Depends(get_db),
) -> HTMLResponse:
    onboarding = _http_onboarding_context(flow, return_to)
    target_source = "http_allowlisted" if onboarding["flow"] else "demo"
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
                "values": {
                    "target_source": target_source,
                    "quality_dimensions": [],
                },
                "save_spec_url": f"/ui/projects/{project_id}/spec-versions",
                "idempotency_key": new_opaque_machine_identifier("ui-spec"),
                **onboarding,
            },
        )
    except Exception as exc:
        return _render(
            request,
            "projects/new.html",
            {
                "create_project_url": "/ui/projects",
                "idempotency_key": idempotency_key
                or new_opaque_machine_identifier("ui-project"),
                "values": values,
                "form_errors": [str(exc)],
                **onboarding,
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
    flow: str | None = Form(None),
    return_to: str | None = Form(None),
    idempotency_key: str | None = Form(None),
    session: Session = Depends(get_db),
) -> HTMLResponse:
    onboarding = _http_onboarding_context(flow, return_to)
    if target_source != "http_allowlisted":
        onboarding = _http_onboarding_context(None, None)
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
                "idempotency_key": idempotency_key
                or new_opaque_machine_identifier("ui-spec"),
                "values": {
                    "prd_text": prd_text,
                    "quality_dimensions": quality_dimensions or [],
                    "target_source": target_source,
                },
                "form_errors": [str(exc)],
                **onboarding,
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
