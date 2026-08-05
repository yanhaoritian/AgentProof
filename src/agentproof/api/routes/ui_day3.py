from __future__ import annotations

import hashlib
import json
import uuid
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Form, HTTPException, Request, status
from fastapi.responses import HTMLResponse, RedirectResponse
from sqlalchemy import select
from sqlalchemy.orm import Session

from agentproof.api.dependencies import get_db
from agentproof.api.routes.ui import _render
from agentproof.api.schemas.evaluations import HumanReviewCreate
from agentproof.api.schemas.runs import GatePolicyInput, RunCreate, RunLimits
from agentproof.api.schemas.targets import DryRunRequest, TargetCreate, TargetVersionCreate
from agentproof.application.artifact_access import (
    ArtifactContentUnavailableError,
    load_live_artifact,
)
from agentproof.application.create_run import create_run
from agentproof.application.human_review_workflow import (
    create_human_review,
    load_case_evaluation,
)
from agentproof.application.run_workflow import (
    cancel_run,
    load_case_execution,
    load_case_trace,
    load_run_cases,
)
from agentproof.application.target_workflow import (
    create_target,
    create_target_version,
    enqueue_target_validation,
    load_target_version,
)
from agentproof.config import get_settings
from agentproof.infrastructure.artifacts import LocalArtifactStore
from agentproof.infrastructure.db.models import (
    EvaluationRun,
    GoldenSetVersion,
    Project,
    RunEvent,
    Target,
    TargetVersion,
    TestCase,
)
from agentproof.services.traces import redact_sensitive_data, redact_text


router = APIRouter(tags=["ui-day3"])

_UI_ACTOR_ID = "ui-day3-user"
_RAW_OUTPUT_PREVIEW_BYTES = 64 * 1024
_RAW_OUTPUT_UNAVAILABLE = (
    "Raw output 预览不可用；Artifact 缺失、损坏或不属于当前项目。"
)
_MODE_BY_ADAPTER = {
    "DEMO": "DEMO",
    "JSONL_REPLAY": "JSONL_REPLAY",
    "GENERIC_HTTP": "LIVE_HTTP",
}


def _command_key(kind: str) -> str:
    """Generate an internal idempotency key for a single UI command."""

    return f"ui-day3-{kind}-{uuid.uuid4()}"


def _request_id(request: Request) -> str | None:
    return request.headers.get("X-Request-Id")


def _pretty(value: object) -> str:
    return json.dumps(value, ensure_ascii=False, indent=2, sort_keys=True, default=str)


def _render_day3(
    request: Request,
    name: str,
    context: dict[str, Any],
    *,
    status_code: int = status.HTTP_200_OK,
) -> HTMLResponse:
    context.setdefault(
        "nav_items",
        [
            {"label": "项目设置", "url": "/ui/projects", "current": False},
        ],
    )
    return _render(request, name, context, status_code=status_code)


def _require_project(session: Session, project_id: uuid.UUID) -> Project:
    project = session.get(Project, project_id)
    if project is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="project not found")
    return project


def _target_list_context(
    session: Session,
    project_id: uuid.UUID,
    *,
    errors: list[str] | None = None,
    values: dict[str, str] | None = None,
) -> dict[str, Any]:
    project = _require_project(session, project_id)
    targets = list(
        session.scalars(
            select(Target)
            .where(Target.project_id == project.id)
            .order_by(Target.created_at.desc(), Target.name)
        )
    )
    versions = (
        list(
            session.scalars(
                select(TargetVersion)
                .where(TargetVersion.target_id.in_([item.id for item in targets]))
                .order_by(TargetVersion.target_id, TargetVersion.version_no.desc())
            )
        )
        if targets
        else []
    )
    versions_by_target: dict[uuid.UUID, list[dict[str, Any]]] = {}
    for version in versions:
        versions_by_target.setdefault(version.target_id, []).append(
            {
                "id": str(version.id),
                "version_no": version.version_no,
                "name": version.name,
                "state": version.state,
                "validated_at": version.validated_at.isoformat() if version.validated_at else None,
                "detail_url": f"/ui/target-versions/{version.id}",
            }
        )
    cards = [
        {
            "id": str(target.id),
            "name": target.name,
            "adapter_type": target.adapter_type,
            "versions": versions_by_target.get(target.id, []),
        }
        for target in targets
    ]
    return {
        "project_id": str(project.id),
        "project_name": project.name,
        "project_url": f"/ui/projects/{project.id}/targets",
        "targets": cards,
        "values": values or {},
        "form_errors": errors or [],
        "create_demo_url": f"/ui/projects/{project.id}/targets/demo",
        "create_jsonl_url": f"/ui/projects/{project.id}/targets/jsonl",
        "runs_url": f"/ui/projects/{project.id}/runs",
        "http_target_api_url": f"/v1/projects/{project.id}/targets",
        "nav_items": [
            {
                "label": "Targets",
                "url": f"/ui/projects/{project.id}/targets",
                "current": True,
            },
            {
                "label": "Runs",
                "url": f"/ui/projects/{project.id}/runs",
                "current": False,
            },
        ],
    }


@router.get("/ui/projects/{project_id}/targets", response_class=HTMLResponse)
def target_list_page(
    project_id: uuid.UUID,
    request: Request,
    session: Session = Depends(get_db),
) -> HTMLResponse:
    return _render_day3(
        request,
        "targets/index.html",
        _target_list_context(session, project_id),
    )


@router.post("/ui/projects/{project_id}/targets/demo", response_class=HTMLResponse)
def create_demo_target_from_form(
    project_id: uuid.UUID,
    request: Request,
    target_name: Annotated[str, Form(min_length=1, max_length=200)],
    version_name: Annotated[str, Form(min_length=1, max_length=120)],
    variant: Annotated[str, Form(pattern="^(good|faulty)$")],
    fault_flags: Annotated[list[str] | None, Form()] = None,
    description: Annotated[str, Form(max_length=2_000)] = "",
    session: Session = Depends(get_db),
) -> HTMLResponse:
    try:
        target_command = TargetCreate(name=target_name, adapter_type="DEMO")
        version_command = TargetVersionCreate(
            name=version_name,
            description=description,
            model_name="bundled-supportdesk-demo",
            data_version="supportdesk-synthetic-v1",
            release_notes="由 Day 3 UI 创建；只使用内置虚构数据。",
            config={
                "adapter_type": "DEMO",
                "variant": variant,
                "fault_flags": fault_flags or [],
            },
        )
        with session.begin():
            target_result = create_target(
                session,
                project_id=project_id,
                command=target_command,
                idempotency_key=_command_key("target"),
                actor_id=_UI_ACTOR_ID,
                request_id=_request_id(request),
            )
            version_result = create_target_version(
                session,
                target_id=uuid.UUID(target_result.response["id"]),
                command=version_command,
                artifact_store=LocalArtifactStore(get_settings().artifact_root),
                validated_http=None,
                idempotency_key=_command_key("target-version"),
                actor_id=_UI_ACTOR_ID,
                request_id=_request_id(request),
            )
        return RedirectResponse(
            url=f"/ui/target-versions/{version_result.response['id']}",
            status_code=status.HTTP_303_SEE_OTHER,
        )
    except Exception as exc:
        return _render_day3(
            request,
            "targets/index.html",
            _target_list_context(
                session,
                project_id,
                errors=[str(exc)],
                values={
                    "target_name": target_name,
                    "version_name": version_name,
                    "variant": variant,
                    "description": description,
                },
            ),
            status_code=status.HTTP_409_CONFLICT,
        )


@router.post("/ui/projects/{project_id}/targets/jsonl", response_class=HTMLResponse)
def create_jsonl_target_from_form(
    project_id: uuid.UUID,
    request: Request,
    target_name: Annotated[str, Form(min_length=1, max_length=200)],
    version_name: Annotated[str, Form(min_length=1, max_length=120)],
    jsonl_content: Annotated[str, Form(min_length=2, max_length=52_428_800)],
    description: Annotated[str, Form(max_length=2_000)] = "",
    synthetic_acknowledged: Annotated[bool, Form()] = False,
    session: Session = Depends(get_db),
) -> HTMLResponse:
    try:
        if not synthetic_acknowledged:
            raise ValueError("必须确认 JSONL 内容完全为合成数据")
        checksum = hashlib.sha256(jsonl_content.encode("utf-8")).hexdigest()
        target_command = TargetCreate(name=target_name, adapter_type="JSONL_REPLAY")
        version_command = TargetVersionCreate(
            name=version_name,
            description=description,
            data_version=f"sha256:{checksum}",
            release_notes="由 Day 3 UI 导入；提交者声明内容完全为合成数据。",
            config={
                "adapter_type": "JSONL_REPLAY",
                "jsonl_content": jsonl_content,
                "expected_sha256": checksum,
                "data_classification": "fully_synthetic",
            },
        )
        with session.begin():
            target_result = create_target(
                session,
                project_id=project_id,
                command=target_command,
                idempotency_key=_command_key("target"),
                actor_id=_UI_ACTOR_ID,
                request_id=_request_id(request),
            )
            version_result = create_target_version(
                session,
                target_id=uuid.UUID(target_result.response["id"]),
                command=version_command,
                artifact_store=LocalArtifactStore(get_settings().artifact_root),
                validated_http=None,
                idempotency_key=_command_key("target-version"),
                actor_id=_UI_ACTOR_ID,
                request_id=_request_id(request),
            )
        return RedirectResponse(
            url=f"/ui/target-versions/{version_result.response['id']}",
            status_code=status.HTTP_303_SEE_OTHER,
        )
    except Exception as exc:
        return _render_day3(
            request,
            "targets/index.html",
            _target_list_context(
                session,
                project_id,
                errors=[str(exc)],
                values={
                    "target_name": target_name,
                    "version_name": version_name,
                    "jsonl_content": jsonl_content,
                    "description": description,
                },
            ),
            status_code=status.HTTP_409_CONFLICT,
        )


def _target_version_context(session: Session, target_version_id: uuid.UUID) -> dict[str, Any]:
    payload = load_target_version(session, target_version_id)
    version = session.get(TargetVersion, target_version_id)
    target = session.get(Target, version.target_id) if version else None
    project = session.get(Project, target.project_id) if target else None
    if version is None or target is None or project is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="target version not found",
        )
    dry_run_cases = list(
        session.scalars(
            select(TestCase)
            .join(
                GoldenSetVersion,
                GoldenSetVersion.id == TestCase.golden_set_version_id,
            )
            .where(
                GoldenSetVersion.project_id == project.id,
                GoldenSetVersion.state == "APPROVED",
            )
            .order_by(TestCase.stable_key)
            .limit(50)
        )
    )
    validation = dict(payload["last_validation"])
    sample = validation.get("sample") if isinstance(validation.get("sample"), dict) else {}
    return {
        "project_id": str(project.id),
        "project_name": project.name,
        "targets_url": f"/ui/projects/{project.id}/targets",
        "runs_url": f"/ui/projects/{project.id}/runs",
        "target": {"id": str(target.id), "name": target.name, "adapter_type": target.adapter_type},
        "version": {
            "id": payload["id"],
            "name": payload["name"],
            "version_no": payload["version_no"],
            "state": payload["state"],
            "build_sha": payload["build_sha"],
            "secret_configured": payload["secret_configured"],
            "endpoint_fingerprint": payload["endpoint_fingerprint"],
            "validated_at": payload["validated_at"],
        },
        "validation": validation,
        "validation_json": _pretty(validation),
        "sample_final_text": sample.get("final_text", ""),
        "sample_tool_calls": list(sample.get("tool_calls", [])),
        "sample_retrieved_documents": list(sample.get("retrieved_documents", [])),
        "sample_trace": list(sample.get("trace", [])),
        "dry_run_cases": [
            {"id": str(case.id), "stable_key": case.stable_key, "severity": case.severity}
            for case in dry_run_cases
        ],
        "validate_url": f"/ui/target-versions/{version.id}/validate",
        "refresh_url": f"/ui/target-versions/{version.id}",
        "nav_items": [
            {
                "label": "Targets",
                "url": f"/ui/projects/{project.id}/targets",
                "current": True,
            },
            {
                "label": "Runs",
                "url": f"/ui/projects/{project.id}/runs",
                "current": False,
            },
        ],
    }


@router.get("/ui/target-versions/{target_version_id}", response_class=HTMLResponse)
def target_version_page(
    target_version_id: uuid.UUID,
    request: Request,
    session: Session = Depends(get_db),
) -> HTMLResponse:
    try:
        return _render_day3(
            request,
            "targets/version.html",
            _target_version_context(session, target_version_id),
        )
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc


@router.post("/ui/target-versions/{target_version_id}/validate", response_class=HTMLResponse)
def validate_target_version_from_form(
    target_version_id: uuid.UUID,
    request: Request,
    test_case_id: Annotated[uuid.UUID, Form()],
    session: Session = Depends(get_db),
) -> HTMLResponse:
    try:
        with session.begin():
            enqueue_target_validation(
                session,
                target_version_id=target_version_id,
                command=DryRunRequest(test_case_id=test_case_id),
                idempotency_key=_command_key("dry-run"),
                actor_id=_UI_ACTOR_ID,
                request_id=_request_id(request),
            )
        return RedirectResponse(
            url=f"/ui/target-versions/{target_version_id}",
            status_code=status.HTTP_303_SEE_OTHER,
        )
    except Exception as exc:
        context = _target_version_context(session, target_version_id)
        context["form_errors"] = [str(exc)]
        return _render_day3(
            request,
            "targets/version.html",
            context,
            status_code=status.HTTP_409_CONFLICT,
        )


def _run_list_context(
    session: Session,
    project_id: uuid.UUID,
    *,
    errors: list[str] | None = None,
) -> dict[str, Any]:
    project = _require_project(session, project_id)
    runs = list(
        session.scalars(
            select(EvaluationRun)
            .where(EvaluationRun.project_id == project.id)
            .order_by(EvaluationRun.created_at.desc())
        )
    )
    ready_rows = list(
        session.execute(
            select(TargetVersion, Target)
            .join(Target, Target.id == TargetVersion.target_id)
            .where(Target.project_id == project.id, TargetVersion.state == "READY")
            .order_by(Target.name, TargetVersion.version_no.desc())
        )
    )
    golden_sets = list(
        session.scalars(
            select(GoldenSetVersion)
            .where(
                GoldenSetVersion.project_id == project.id,
                GoldenSetVersion.state == "APPROVED",
            )
            .order_by(GoldenSetVersion.version_no.desc())
        )
    )
    return {
        "project_id": str(project.id),
        "project_name": project.name,
        "targets_url": f"/ui/projects/{project.id}/targets",
        "create_run_url": f"/ui/projects/{project.id}/runs",
        "runs": [
            {
                "id": str(run.id),
                "state": run.state,
                "mode": run.mode,
                "created_at": run.created_at.isoformat(),
                "detail_url": f"/ui/runs/{run.id}",
            }
            for run in runs
        ],
        "golden_sets": [
            {
                "id": str(golden.id),
                "name": golden.name,
                "version_no": golden.version_no,
                "checksum": golden.checksum,
            }
            for golden in golden_sets
        ],
        "target_versions": [
            {
                "id": str(version.id),
                "name": f"{target.name} · {version.name}",
                "adapter_type": target.adapter_type,
                "mode": _MODE_BY_ADAPTER[target.adapter_type],
            }
            for version, target in ready_rows
        ],
        "form_errors": errors or [],
        "nav_items": [
            {
                "label": "Targets",
                "url": f"/ui/projects/{project.id}/targets",
                "current": False,
            },
            {
                "label": "Runs",
                "url": f"/ui/projects/{project.id}/runs",
                "current": True,
            },
        ],
    }


@router.get("/ui/projects/{project_id}/runs", response_class=HTMLResponse)
def run_list_page(
    project_id: uuid.UUID,
    request: Request,
    session: Session = Depends(get_db),
) -> HTMLResponse:
    return _render_day3(
        request,
        "runs/index.html",
        _run_list_context(session, project_id),
    )


@router.post("/ui/projects/{project_id}/runs", response_class=HTMLResponse)
def create_run_from_form(
    project_id: uuid.UUID,
    request: Request,
    golden_set_version_id: Annotated[uuid.UUID, Form()],
    target_version_id: Annotated[uuid.UUID, Form()],
    max_cases: Annotated[int, Form(ge=1, le=50)] = 50,
    max_concurrency: Annotated[int, Form(ge=1, le=5)] = 5,
    case_timeout_ms: Annotated[int, Form(ge=100, le=300_000)] = 20_000,
    budget_units: Annotated[int, Form(ge=1)] = 200_000,
    judge_mode: Annotated[str, Form(pattern="^(enabled|disabled)$")] = "enabled",
    critical_case_pass_rate: Annotated[float, Form(ge=0, le=1)] = 1.0,
    overall_pass_rate: Annotated[float, Form(ge=0, le=1)] = 0.9,
    max_critical_regressions: Annotated[int, Form(ge=0)] = 0,
    max_infra_error_rate: Annotated[float, Form(ge=0, le=1)] = 0.02,
    session: Session = Depends(get_db),
) -> HTMLResponse:
    try:
        target_version = session.get(TargetVersion, target_version_id)
        target = session.get(Target, target_version.target_id) if target_version else None
        if target is None:
            raise ValueError("target version not found")
        mode = _MODE_BY_ADAPTER[target.adapter_type]
        session.rollback()
        command = RunCreate(
            golden_set_version_id=golden_set_version_id,
            target_version_id=target_version_id,
            mode=mode,
            enable_judge=judge_mode == "enabled",
            limits=RunLimits(
                max_cases=max_cases,
                max_concurrency=max_concurrency,
                case_timeout_ms=case_timeout_ms,
                budget_units=budget_units,
            ),
            gate_policy=GatePolicyInput(
                critical_case_pass_rate=critical_case_pass_rate,
                overall_pass_rate=overall_pass_rate,
                max_critical_regressions=max_critical_regressions,
                max_infra_error_rate=max_infra_error_rate,
            ),
        )
        with session.begin():
            result = create_run(
                session,
                project_id=project_id,
                command=command,
                idempotency_key=_command_key("run"),
                actor_id=_UI_ACTOR_ID,
                request_id=_request_id(request),
            )
        return RedirectResponse(
            url=f"/ui/runs/{result.response['id']}",
            status_code=status.HTTP_303_SEE_OTHER,
        )
    except Exception as exc:
        session.rollback()
        return _render_day3(
            request,
            "runs/index.html",
            _run_list_context(session, project_id, errors=[str(exc)]),
            status_code=status.HTTP_409_CONFLICT,
        )


def _run_detail_context(session: Session, run_id: uuid.UUID) -> dict[str, Any]:
    run = session.get(EvaluationRun, run_id)
    if run is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="run not found")
    project = session.get(Project, run.project_id)
    target_version = session.get(TargetVersion, run.target_version_id)
    target = session.get(Target, target_version.target_id) if target_version else None
    golden = session.get(GoldenSetVersion, run.golden_set_version_id)
    cases = load_run_cases(session, run.id)["cases"]
    captured_count = sum(
        item["processing_state"] in {"CAPTURED", "EVALUATING", "TERMINAL"}
        for item in cases
    )
    event_rows = list(
        session.scalars(
            select(RunEvent)
            .where(RunEvent.run_id == run.id)
            .order_by(RunEvent.event_no.desc())
            .limit(50)
        )
    )
    event_rows.reverse()
    cancel_allowed = run.state in {
        "CREATED",
        "QUEUED",
        "PREPARING",
        "RUNNING",
        "CHECKING",
        "JUDGING",
    }
    return {
        "project_id": str(run.project_id),
        "project_name": project.name if project else "当前项目",
        "runs_url": f"/ui/projects/{run.project_id}/runs",
        "targets_url": f"/ui/projects/{run.project_id}/targets",
        "run": {
            "id": str(run.id),
            "state": run.state,
            "mode": run.mode,
            "created_at": run.created_at.isoformat(),
            "updated_at": run.updated_at.isoformat(),
            "limits": dict(run.limits),
            "gate_policy": dict(run.gate_policy),
            "frozen_snapshot": dict(run.frozen_snapshot),
            "summary": dict(run.summary),
        },
        "target_name": target.name if target else "未知 Target",
        "target_version_name": target_version.name if target_version else "未知版本",
        "golden_set_name": golden.name if golden else "未知 Golden Set",
        "cases": [
            {
                **item,
                "detail_url": f"/ui/case-executions/{item['id']}",
            }
            for item in cases
        ],
        "total_case_count": len(cases),
        "captured_case_count": captured_count,
        "events": [
            {
                "event_no": event.event_no,
                "event_type": event.event_type,
                "data_json": _pretty(event.data),
                "created_at": event.created_at.isoformat(),
            }
            for event in event_rows
        ],
        "events_url": f"/v1/runs/{run.id}/events",
        "cancel_url": f"/ui/runs/{run.id}/cancel",
        "cancel_allowed": cancel_allowed,
        "limits_json": _pretty(run.limits),
        "gate_policy_json": _pretty(run.gate_policy),
        "snapshot_json": _pretty(run.frozen_snapshot),
        "summary_json": _pretty(run.summary),
        "nav_items": [
            {
                "label": "Targets",
                "url": f"/ui/projects/{run.project_id}/targets",
                "current": False,
            },
            {
                "label": "Runs",
                "url": f"/ui/projects/{run.project_id}/runs",
                "current": True,
            },
        ],
    }


@router.get("/ui/runs/{run_id}", response_class=HTMLResponse)
def run_detail_page(
    run_id: uuid.UUID,
    request: Request,
    session: Session = Depends(get_db),
) -> HTMLResponse:
    return _render_day3(
        request,
        "runs/detail.html",
        _run_detail_context(session, run_id),
    )


@router.post("/ui/runs/{run_id}/cancel", response_class=HTMLResponse)
def cancel_run_from_form(
    run_id: uuid.UUID,
    request: Request,
    session: Session = Depends(get_db),
) -> HTMLResponse:
    try:
        with session.begin():
            cancel_run(
                session,
                run_id=run_id,
                idempotency_key=_command_key("cancel"),
                actor_id=_UI_ACTOR_ID,
                request_id=_request_id(request),
            )
        return RedirectResponse(
            url=f"/ui/runs/{run_id}",
            status_code=status.HTTP_303_SEE_OTHER,
        )
    except Exception as exc:
        context = _run_detail_context(session, run_id)
        context["form_errors"] = [str(exc)]
        return _render_day3(
            request,
            "runs/detail.html",
            context,
            status_code=status.HTTP_409_CONFLICT,
        )


def _raw_output_preview(
    session: Session,
    *,
    artifact_id: str | uuid.UUID | None,
    workspace_id: uuid.UUID | None,
) -> dict[str, Any]:
    unavailable = {
        "available": False,
        "text": "",
        "error": _RAW_OUTPUT_UNAVAILABLE,
        "truncated": False,
        "preview_bytes": 0,
        "size_bytes": None,
    }
    if artifact_id is None or workspace_id is None:
        return unavailable
    try:
        artifact_uuid = uuid.UUID(str(artifact_id))
    except (TypeError, ValueError, AttributeError):
        return unavailable
    try:
        artifact = load_live_artifact(session, artifact_uuid)
    except ArtifactContentUnavailableError:
        return unavailable
    if artifact.workspace_id != workspace_id:
        return unavailable

    try:
        content = LocalArtifactStore(get_settings().artifact_root).read_bytes(
            artifact.storage_uri,
            expected_sha256=artifact.sha256,
        )
        if len(content) != artifact.size_bytes:
            return unavailable
        decoded = content.decode("utf-8", errors="replace")
        try:
            parsed = json.loads(decoded)
        except (json.JSONDecodeError, TypeError, ValueError):
            safe_text = redact_text(decoded)
        else:
            safe_value, _ = redact_sensitive_data(parsed)
            safe_text = json.dumps(
                safe_value,
                ensure_ascii=False,
                sort_keys=True,
                separators=(",", ":"),
            )
        safe_bytes = safe_text.encode("utf-8")
    except (OSError, RuntimeError, UnicodeError, TypeError, ValueError, RecursionError):
        return unavailable

    truncated = len(safe_bytes) > _RAW_OUTPUT_PREVIEW_BYTES
    preview = safe_bytes[:_RAW_OUTPUT_PREVIEW_BYTES].decode("utf-8", errors="ignore")
    return {
        "available": True,
        "text": preview,
        "error": "",
        "truncated": truncated,
        "preview_bytes": len(preview.encode("utf-8")),
        "size_bytes": len(content),
    }


def _case_execution_context(session: Session, execution_id: uuid.UUID) -> dict[str, Any]:
    execution = load_case_execution(session, execution_id)
    trace = load_case_trace(session, execution_id)
    evaluation = load_case_evaluation(session, execution_id)
    run = session.get(EvaluationRun, uuid.UUID(execution["run_id"]))
    project = session.get(Project, run.project_id) if run else None
    canonical = dict(execution["canonical_result"])
    raw_output = _raw_output_preview(
        session,
        artifact_id=execution["raw_response_artifact_id"],
        workspace_id=project.workspace_id if project else None,
    )

    tool_calls = []
    for index, item in enumerate(execution["tool_calls"], start=1):
        value = item if isinstance(item, dict) else {"value": item}
        tool_calls.append(
            {
                "index": index,
                "name": value.get("name", "未命名工具"),
                "status": value.get("status", "未知"),
                "json": _pretty(value),
            }
        )
    retrieved_documents = []
    for index, item in enumerate(execution["retrieved_documents"], start=1):
        value = item if isinstance(item, dict) else {"value": item}
        retrieved_documents.append(
            {
                "index": index,
                "doc_id": value.get("doc_id", ""),
                "chunk_id": value.get("chunk_id", ""),
                "json": _pretty(value),
            }
        )
    events = [
        {
            **event,
            "payload_json": _pretty(event["payload"]),
        }
        for event in trace["events"]
    ]
    return {
        "project_name": project.name if project else "当前项目",
        "runs_url": f"/ui/projects/{run.project_id}/runs" if run else "/ui/projects",
        "run_url": f"/ui/runs/{execution['run_id']}",
        "execution": execution,
        "evaluation": evaluation,
        "checker_results_json": _pretty(evaluation["checker_results"]),
        "judge_results_json": _pretty(evaluation["judge_results"]),
        "human_reviews_json": _pretty(evaluation["human_reviews"]),
        "review_url": f"/ui/case-executions/{execution_id}/reviews",
        "review_allowed": execution["processing_state"] == "TERMINAL",
        "canonical_result_json": _pretty(canonical),
        "canonical_artifact_id": canonical.get("raw_response_artifact_id"),
        "raw_artifact_id": execution["raw_response_artifact_id"],
        "raw_output": raw_output,
        "tool_calls": tool_calls,
        "retrieved_documents": retrieved_documents,
        "trace_id": trace["trace_id"],
        "trace_events": events,
        "usage_json": _pretty(execution["usage"]),
        "structured_output_json": _pretty(execution["structured_output"]),
        "nav_items": [
            {
                "label": "Run",
                "url": f"/ui/runs/{execution['run_id']}",
                "current": True,
            }
        ],
    }


@router.get("/ui/case-executions/{execution_id}", response_class=HTMLResponse)
def case_execution_page(
    execution_id: uuid.UUID,
    request: Request,
    session: Session = Depends(get_db),
) -> HTMLResponse:
    try:
        return _render_day3(
            request,
            "runs/case_execution.html",
            _case_execution_context(session, execution_id),
        )
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc


@router.post("/ui/case-executions/{execution_id}/reviews", response_class=HTMLResponse)
def create_human_review_from_form(
    execution_id: uuid.UUID,
    request: Request,
    decision: Annotated[str, Form(pattern="^(AGREE|OVERRIDE_PASS|OVERRIDE_FAIL|UNCERTAIN)$")],
    reason: Annotated[str, Form(min_length=3, max_length=4_000)],
    session: Session = Depends(get_db),
) -> HTMLResponse:
    try:
        command = HumanReviewCreate(decision=decision, reason=reason)
        with session.begin():
            create_human_review(
                session,
                execution_id=execution_id,
                command=command,
                idempotency_key=_command_key("human-review"),
                operator_id=_UI_ACTOR_ID,
                request_id=_request_id(request),
            )
        return RedirectResponse(
            url=f"/ui/case-executions/{execution_id}",
            status_code=status.HTTP_303_SEE_OTHER,
        )
    except Exception as exc:
        session.rollback()
        context = _case_execution_context(session, execution_id)
        context["form_errors"] = [str(exc)]
        return _render_day3(
            request,
            "runs/case_execution.html",
            context,
            status_code=status.HTTP_409_CONFLICT,
        )
