from __future__ import annotations

import hashlib
import json
import uuid
from typing import Annotated, Any
from urllib.parse import urlsplit

from fastapi import APIRouter, Depends, Form, HTTPException, Query, Request, status
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from pydantic import ValidationError as PydanticValidationError
from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from agentproof.adapters.judges import (
    JudgeConfigurationError,
    build_judge_descriptor,
)
from agentproof.adapters.targets.generic_http import GenericHttpConfig
from agentproof.api.dependencies import get_db
from agentproof.api.routes.ui import _render
from agentproof.api.routes.ui_day3 import (
    _HttpFormInputError,
    _http_form_error,
    _parse_string_mapping,
)
from agentproof.api.schemas.targets import (
    DryRunRequest,
    GenericHTTPTargetConfig,
    TargetCreate,
    TargetVersionCreate,
)
from agentproof.application.guided_http_run import (
    GuidedHttpBaseline,
    GuidedHttpRetryContext,
    GuidedHttpRunError,
    GuidedHttpRunIntent,
    load_guided_http_baseline,
    load_guided_http_retry_context,
    load_guided_http_run_progress,
)
from agentproof.application.target_workflow import (
    TargetWorkflowError,
    create_target,
    create_target_version,
    enqueue_target_validation,
)
from agentproof.config import get_settings
from agentproof.infrastructure.artifacts import LocalArtifactStore
from agentproof.infrastructure.audit import append_audit
from agentproof.infrastructure.db.models import (
    GoldenSetVersion,
    Project,
    SpecVersion,
    Target,
    TargetVersion,
    TestCase,
)
from agentproof.infrastructure.runtime_presence import (
    RuntimePresenceError,
    RuntimePresenceStatus,
    RuntimeRole,
    read_runtime_readiness,
)
from agentproof.security.identifiers import (
    OpaqueIdentifierError,
    encode_opaque_machine_hex,
    new_opaque_uuid,
    validate_opaque_identifier,
)
from agentproof.security.ssrf import (
    HeaderValidationError,
    SSRFValidationError,
    TargetUrlPolicy,
    validate_request_headers,
    validate_target_url,
)
from agentproof.services.generic_http_evaluability import (
    GenericHttpCaseEvaluability,
    analyze_generic_http_case_evaluability,
)
from agentproof.services.traces import redact_text


router = APIRouter(tags=["ui-guided-http"])

_UI_ACTOR_ID = "guided-http-ui"
_NO_STORE_HEADERS = {
    "Cache-Control": "no-store",
    "Pragma": "no-cache",
    "Referrer-Policy": "no-referrer",
    "X-Content-Type-Options": "nosniff",
    "X-Robots-Tag": "noindex, nofollow",
}
_SEVERITY_ORDER = {"CRITICAL": 0, "HIGH": 1, "MEDIUM": 2, "LOW": 3}


def _derived_key(operation_id: str, stage: str) -> str:
    digest = hashlib.sha256(
        f"agentproof:guided-http:{operation_id}:{stage}".encode("utf-8")
    ).hexdigest()
    return encode_opaque_machine_hex(digest)


def _request_id(request: Request) -> str | None:
    return request.headers.get("X-Request-Id")


def _http_policy() -> dict[str, Any]:
    settings = get_settings()
    return {
        "allowed_hosts": sorted(settings.allowed_target_host_set),
        "allowed_ports": sorted(settings.allowed_target_port_set),
        "allow_http": settings.allow_http_targets,
        "http_hosts": sorted(settings.allowed_http_target_host_set),
        "private_hosts": sorted(settings.allowed_private_target_host_set),
    }


def _case_supports_binary_result(
    profile: GenericHttpCaseEvaluability,
    *,
    judge_enabled: bool,
) -> bool:
    return (
        profile.contract_valid
        and profile.binary_rule_conclusion
        and (not judge_enabled or profile.binary_judge_conclusion is not False)
    )


def _select_smoke_case(
    cases: list[TestCase],
    *,
    judge_enabled: bool,
) -> tuple[TestCase | None, Any]:
    """Choose one deterministic Case whose frozen evidence contract is satisfiable.

    This is a static, no-network preflight.  It does not predict the Agent's
    answer; it only prevents the one-Case convenience path from selecting a
    Trace-dependent Case that Generic HTTP can never grade conclusively.
    """

    analysis = analyze_generic_http_case_evaluability(cases)
    candidates = [
        (case, profile)
        for case, profile in zip(cases, analysis.cases, strict=True)
        if _case_supports_binary_result(profile, judge_enabled=judge_enabled)
    ]
    selected_pair = min(
        candidates,
        key=lambda item: (
            # When Judge is enabled, exercise that path in the one-Case smoke
            # whenever an evidence-compatible semantic criterion exists.
            0 if judge_enabled and item[1].judge_required else 1,
            _SEVERITY_ORDER.get(str(item[0].severity), len(_SEVERITY_ORDER)),
            item[0].stable_key,
        ),
        default=None,
    )
    selected = selected_pair[0] if selected_pair is not None else None
    return selected, analysis


def _eligible_suites(session: Session) -> list[dict[str, Any]]:
    rows = list(
        session.execute(
            select(GoldenSetVersion, Project, SpecVersion)
            .join(Project, Project.id == GoldenSetVersion.project_id)
            .join(SpecVersion, SpecVersion.id == GoldenSetVersion.spec_version_id)
            .where(GoldenSetVersion.state == "APPROVED")
            .order_by(GoldenSetVersion.created_at.desc())
        )
    )
    suites: list[dict[str, Any]] = []
    for golden, project, spec in rows:
        if (spec.input_metadata or {}).get("target_source") != "http_allowlisted":
            continue
        cases = list(
            session.scalars(
                select(TestCase)
                .where(TestCase.golden_set_version_id == golden.id)
                .order_by(TestCase.stable_key)
            )
        )
        if not cases:
            continue
        dry_run_case, analysis = _select_smoke_case(cases, judge_enabled=True)
        rule_evaluable_count = sum(
            item.contract_valid and item.binary_rule_conclusion
            for item in analysis.cases
        )
        suites.append(
            {
                "id": str(golden.id),
                "project_id": str(project.id),
                "project_name": project.name,
                "name": golden.name,
                "version_no": golden.version_no,
                "checksum": golden.checksum,
                "case_count": len(cases),
                "evaluable_case_count": analysis.summary.evaluable_case_count,
                "rule_evaluable_case_count": rule_evaluable_count,
                "non_evaluable_case_count": analysis.summary.non_evaluable_case_count,
                "evidence_reason_case_counts": analysis.summary.reason_case_counts,
                "dry_run_case_id": str(dry_run_case.id) if dry_run_case else None,
                "dry_run_case_key": dry_run_case.stable_key if dry_run_case else None,
                "dry_run_case_severity": dry_run_case.severity if dry_run_case else None,
            }
        )
    return suites


def _page_context(
    session: Session,
    *,
    values: dict[str, Any] | None = None,
    errors: list[str] | None = None,
    operation_id: str | None = None,
    baseline: GuidedHttpBaseline | None = None,
) -> dict[str, Any]:
    settings = get_settings()
    evaluator_error: str | None = None
    try:
        evaluator = build_judge_descriptor(settings)
        evaluator_label = f"{evaluator.provider_name} / {evaluator.model_name}"
    except JudgeConfigurationError as exc:
        evaluator_label = "配置不可用"
        evaluator_error = redact_text(str(exc))
    suites = _eligible_suites(session)
    rendered_values = dict(values or {})
    baseline_view: dict[str, Any] | None = None
    if baseline is not None:
        baseline_values = {
            "baseline_run_id": str(baseline.run.id),
            "golden_set_version_id": str(baseline.run.golden_set_version_id),
            "evaluation_scope": baseline.evaluation_scope.lower(),
            "max_concurrency": baseline.limits.max_concurrency,
            "case_timeout_ms": baseline.limits.case_timeout_ms,
            "budget_units": baseline.limits.budget_units,
            "judge_mode": "enabled" if baseline.enable_judge else "disabled",
            **baseline.gate_policy.model_dump(mode="json"),
        }
        # The baseline owns every comparison-relevant value.  Submitted form
        # data may never override the locked Golden/scope/harness on rerender.
        rendered_values = {**rendered_values, **baseline_values}
        baseline_view = {
            "run_id": str(baseline.run.id),
            "report_checksum": baseline.report_checksum,
            "evaluation_scope": baseline.evaluation_scope,
            "evaluation_scope_label": (
                "快速冒烟（1 条）"
                if baseline.evaluation_scope == "SMOKE"
                else f"完整验收（{len(baseline.selected_case_ids)} 条）"
            ),
            "selected_case_count": len(baseline.selected_case_ids),
            "golden_case_count": baseline.golden_case_count,
            "golden_set_version_id": str(baseline.run.golden_set_version_id),
            "budget_metric": baseline.limits.budget_metric,
        }
    selected_id = str(rendered_values.get("golden_set_version_id", ""))
    selected = next((item for item in suites if item["id"] == selected_id), None)
    if selected is None and suites:
        selected = suites[0]
    return {
        "suites": suites,
        "selected_suite": selected,
        "values": rendered_values,
        "baseline": baseline_view,
        "form_errors": [*(errors or []), *([evaluator_error] if evaluator_error else [])],
        # The durable continuation contract stores this value as a UUID.  Keep
        # the browser command stable across validation errors, but generate an
        # exact UUID so the first successful POST cannot fail at intent parsing.
        "operation_id": operation_id or new_opaque_uuid(),
        "http_policy": _http_policy(),
        "default_budget_units": settings.run_budget_units,
        "max_budget_units": settings.run_budget_units,
        "control_evaluator_mode": settings.control_evaluator_mode,
        "control_evaluator_label": evaluator_label,
        "create_url": "/ui/test-my-agent",
        "projects_url": "/ui/projects",
        "new_project_url": (
            "/ui/projects/new?flow=http&return_to=quick-connect"
        ),
        "nav_items": [
            {"label": "首页", "url": "/", "current": False},
            {"label": "测试我的 Agent", "url": "/ui/test-my-agent", "current": True},
            {"label": "项目", "url": "/ui/projects", "current": False},
        ],
    }


def _safe_values(values: dict[str, Any]) -> dict[str, Any]:
    safe_names = {
        "golden_set_version_id",
        "target_name",
        "version_name",
        "preset",
        "description",
        "model_name",
        "prompt_version",
        "build_sha",
        "data_version",
        "release_notes",
        "evaluation_scope",
        "max_concurrency",
        "case_timeout_ms",
        "budget_units",
        "judge_mode",
        "critical_case_pass_rate",
        "overall_pass_rate",
        "max_critical_regressions",
        "max_infra_error_rate",
    }
    safe: dict[str, Any] = {}
    for key, value in values.items():
        if key not in safe_names:
            continue
        rendered = str(value)[:4_000]
        # Dropping the whole field is safer than reflecting a partially
        # redacted credential back into a form control.
        if redact_text(rendered) == rendered:
            safe[key] = rendered

    raw_baseline_id = values.get("baseline_run_id")
    if raw_baseline_id:
        try:
            safe["baseline_run_id"] = str(uuid.UUID(str(raw_baseline_id)))
        except ValueError:
            pass

    endpoint = _safe_retry_endpoint(values.get("endpoint_url"))
    if endpoint is not None:
        safe["endpoint_url"] = endpoint

    preset = str(values.get("preset", "agentproof_canonical"))
    if preset not in {"generic_answer", "openai_chat", "agentproof_canonical"}:
        preset = "agentproof_canonical"
        safe.pop("preset", None)
    for form_name, config_name, label in (
        ("request_mapping_json", "request_mapping", "Request Mapping"),
        ("response_mapping_json", "response_mapping", "Response Mapping"),
    ):
        mapping = _safe_retry_mapping(
            values.get(form_name),
            preset=preset,
            config_name=config_name,
            label=label,
        )
        if mapping is not None:
            safe[form_name] = mapping
    return safe


def _safe_retry_operation_id(raw: Any) -> str | None:
    if not isinstance(raw, str) or redact_text(raw) != raw:
        return None
    try:
        return validate_opaque_identifier(raw, label="guided HTTP operation ID")
    except OpaqueIdentifierError:
        return None


def _safe_retry_endpoint(raw: Any) -> str | None:
    """Return only a structurally safe, credential-free retry URL.

    This is deliberately not an authorization check.  The normal unified
    SSRF validator still owns allowlist, DNS and address policy immediately
    before persistence and again before invocation.
    """

    if not isinstance(raw, str):
        return None
    value = raw.strip()
    if not value or len(value) > 2_000 or redact_text(value) != value:
        return None
    if (
        "\\" in value
        or any(ord(char) < 32 for char in value)
        or any(char.isspace() for char in value)
    ):
        return None
    try:
        parsed = urlsplit(value)
        _ = parsed.port
    except ValueError:
        return None
    if parsed.scheme.lower() not in {"http", "https"}:
        return None
    if not parsed.netloc or parsed.hostname is None:
        return None
    if parsed.username is not None or parsed.password is not None:
        return None
    if parsed.query or parsed.fragment:
        return None
    host = parsed.hostname
    if "%" in host or host != host.strip():
        return None
    try:
        host.encode("idna")
    except UnicodeError:
        return None
    return value


def _safe_retry_mapping(
    raw: Any,
    *,
    preset: str,
    config_name: str,
    label: str,
) -> str | None:
    """Keep a declarative mapping only after its real P0 parser accepts it."""

    if not isinstance(raw, str):
        return None
    value = raw.strip()
    if not value:
        return None
    if len(raw) > 20_000 or redact_text(raw) != raw:
        return None
    try:
        parsed = _parse_string_mapping(raw, label=label, empty_value=None)
        assert parsed is not None
        GenericHttpConfig.model_validate(
            {
                "url": "https://retry-validation.invalid/invoke",
                "method": "POST",
                "preset": preset,
                config_name: parsed,
            }
        )
    except (AssertionError, PydanticValidationError, ValueError):
        return None
    return raw


def _guided_error(exc: Exception) -> str:
    if isinstance(exc, GuidedHttpRunError):
        return redact_text(str(exc))
    if isinstance(
        exc,
        (
            PydanticValidationError,
            SSRFValidationError,
            HeaderValidationError,
            _HttpFormInputError,
            TargetWorkflowError,
        ),
    ):
        return _http_form_error(exc)
    if isinstance(exc, OpaqueIdentifierError):
        return redact_text(str(exc))
    if isinstance(exc, JudgeConfigurationError):
        return redact_text(str(exc))
    return "快速接入尚未创建；请检查测试集、白名单、Mapping 与冻结运行配置后重试。"


@router.get("/ui/test-my-agent", response_class=HTMLResponse)
def guided_http_page(
    request: Request,
    session: Session = Depends(get_db),
) -> HTMLResponse:
    response = _render(
        request,
        "guided_http/setup.html",
        _page_context(session),
    )
    response.headers.update(_NO_STORE_HEADERS)
    return response


@router.get(
    "/ui/projects/{project_id}/quick-connect",
    response_class=HTMLResponse,
)
def project_guided_http_page(
    project_id: uuid.UUID,
    request: Request,
    evaluation_scope: Annotated[
        str,
        Query(pattern="^(smoke|full)$"),
    ] = "smoke",
    baseline_run_id: uuid.UUID | None = None,
    golden_set_version_id: uuid.UUID | None = None,
    session: Session = Depends(get_db),
) -> HTMLResponse:
    suites = [
        item for item in _eligible_suites(session) if item["project_id"] == str(project_id)
    ]

    def reject_exact(message: str) -> HTMLResponse:
        context = _page_context(session, errors=[message])
        context["suites"] = []
        context["selected_suite"] = None
        response = _render(
            request,
            "guided_http/setup.html",
            context,
            status_code=status.HTTP_409_CONFLICT,
        )
        response.headers.update(_NO_STORE_HEADERS)
        return response

    baseline: GuidedHttpBaseline | None = None
    if baseline_run_id is not None:
        try:
            baseline = load_guided_http_baseline(
                session,
                project_id=project_id,
                baseline_run_id=baseline_run_id,
            )
        except GuidedHttpRunError as exc:
            return reject_exact(_guided_error(exc))
        if (
            golden_set_version_id is not None
            and golden_set_version_id != baseline.run.golden_set_version_id
        ):
            return reject_exact(
                "请求的 Golden Set 与回归基线冻结的版本不一致。"
            )
        suites = [
            item
            for item in suites
            if item["id"] == str(baseline.run.golden_set_version_id)
        ]
        if not suites:
            return reject_exact(
                "基线的同一份 Golden Set 已不再满足白名单 HTTP 回归条件。"
            )
    elif golden_set_version_id is not None:
        suites = [
            item for item in suites if item["id"] == str(golden_set_version_id)
        ]
        if not suites:
            return reject_exact(
                "请求的同一份 Golden Set 不存在、不属于当前项目，或已不满足白名单 HTTP 条件。"
            )
    elif not suites:
        return RedirectResponse("/ui/test-my-agent", status_code=status.HTTP_303_SEE_OTHER)
    context = _page_context(
        session,
        values={
            "golden_set_version_id": suites[0]["id"],
            "evaluation_scope": (
                baseline.evaluation_scope.lower() if baseline else evaluation_scope
            ),
        },
        baseline=baseline,
    )
    context["suites"] = suites
    context["selected_suite"] = suites[0]
    response = _render(request, "guided_http/setup.html", context)
    response.headers.update(_NO_STORE_HEADERS)
    return response


@router.post("/ui/test-my-agent", response_class=Response)
async def create_guided_http_evaluation(
    request: Request,
    golden_set_version_id: Annotated[uuid.UUID, Form()],
    operation_id: Annotated[str, Form(min_length=8, max_length=180)],
    target_name: Annotated[str, Form(min_length=1, max_length=200)],
    version_name: Annotated[str, Form(min_length=1, max_length=120)],
    endpoint_url: Annotated[str, Form(min_length=1, max_length=2_000)],
    baseline_run_id: Annotated[str, Form(max_length=36)] = "",
    preset: Annotated[
        str,
        Form(pattern="^(generic_answer|openai_chat|agentproof_canonical)$"),
    ] = "agentproof_canonical",
    description: Annotated[str, Form(max_length=2_000)] = "",
    model_name: Annotated[str, Form(max_length=200)] = "",
    prompt_version: Annotated[str, Form(max_length=200)] = "",
    build_sha: Annotated[str, Form(max_length=64)] = "",
    data_version: Annotated[str, Form(max_length=200)] = "",
    release_notes: Annotated[str, Form(max_length=4_000)] = "",
    secret_ref: Annotated[str, Form(max_length=200)] = "",
    secret_header: Annotated[str, Form(max_length=100)] = "",
    headers_json: Annotated[str, Form(max_length=20_000)] = "{}",
    request_mapping_json: Annotated[str, Form(max_length=20_000)] = "",
    response_mapping_json: Annotated[str, Form(max_length=20_000)] = "",
    supports_idempotency: Annotated[bool, Form()] = False,
    declared_read_only: Annotated[bool, Form()] = False,
    test_environment: Annotated[bool, Form()] = False,
    auto_run_authorized: Annotated[bool, Form()] = False,
    evaluation_scope: Annotated[str, Form(pattern="^(smoke|full)$")] = "smoke",
    max_cases: Annotated[int, Form(ge=1, le=50)] = 1,
    max_concurrency: Annotated[int, Form(ge=1, le=1)] = 1,
    case_timeout_ms: Annotated[int, Form(ge=100, le=300_000)] = 20_000,
    budget_units: Annotated[int, Form(ge=1)] = 200_000,
    judge_mode: Annotated[str, Form(pattern="^(enabled|disabled)$")] = "enabled",
    critical_case_pass_rate: Annotated[float, Form(ge=0, le=1)] = 1.0,
    overall_pass_rate: Annotated[float, Form(ge=0, le=1)] = 0.9,
    max_critical_regressions: Annotated[int, Form(ge=0)] = 0,
    max_infra_error_rate: Annotated[float, Form(ge=0, le=1)] = 0.02,
    session: Session = Depends(get_db),
) -> Response:
    baseline_context: GuidedHttpBaseline | None = None
    submitted = {
        "golden_set_version_id": str(golden_set_version_id),
        "baseline_run_id": baseline_run_id,
        "target_name": target_name,
        "version_name": version_name,
        "endpoint_url": endpoint_url,
        "preset": preset,
        "description": description,
        "model_name": model_name,
        "prompt_version": prompt_version,
        "build_sha": build_sha,
        "data_version": data_version,
        "release_notes": release_notes,
        "secret_ref": secret_ref,
        "secret_header": secret_header,
        "headers_json": headers_json,
        "request_mapping_json": request_mapping_json,
        "response_mapping_json": response_mapping_json,
        "evaluation_scope": evaluation_scope,
        "max_concurrency": max_concurrency,
        "case_timeout_ms": case_timeout_ms,
        "budget_units": budget_units,
        "judge_mode": judge_mode,
        "critical_case_pass_rate": critical_case_pass_rate,
        "overall_pass_rate": overall_pass_rate,
        "max_critical_regressions": max_critical_regressions,
        "max_infra_error_rate": max_infra_error_rate,
    }
    try:
        normalized_operation_id = validate_opaque_identifier(
            operation_id,
            label="guided HTTP operation ID",
        )
        if not auto_run_authorized:
            raise _HttpFormInputError(
                "必须明确授权：仅在 Dry Run 合同成功后，按本页冻结配置启动正式 Run"
            )
        if not declared_read_only or not test_environment:
            raise _HttpFormInputError("快速接入只允许已授权、只读或 Mock 的测试环境")
        for label, value in (
            ("Target 名称", target_name),
            ("版本名称", version_name),
            ("Endpoint URL", endpoint_url),
            ("说明", description),
            ("Model", model_name),
            ("Prompt version", prompt_version),
            ("Data version", data_version),
            ("Release notes", release_notes),
        ):
            if redact_text(value) != value:
                raise _HttpFormInputError(f"{label} 不能包含 credential-like 内容")

        golden = session.get(GoldenSetVersion, golden_set_version_id)
        project = session.get(Project, golden.project_id) if golden else None
        spec = session.get(SpecVersion, golden.spec_version_id) if golden else None
        if golden is None or project is None or spec is None:
            raise _HttpFormInputError("所选 Golden Set 不存在")
        if golden.state != "APPROVED":
            raise _HttpFormInputError("快速接入只能使用已通过 Human Gate 的 Golden Set")
        if (spec.input_metadata or {}).get("target_source") != "http_allowlisted":
            raise _HttpFormInputError("所选 Spec 未声明白名单 HTTP Target 来源")
        cases = list(
            session.scalars(
                select(TestCase)
                .where(TestCase.golden_set_version_id == golden.id)
                .order_by(TestCase.stable_key)
            )
        )
        if not cases:
            raise _HttpFormInputError("已批准 Golden Set 不包含可执行用例")
        try:
            normalized_baseline_id = (
                uuid.UUID(baseline_run_id.strip()) if baseline_run_id.strip() else None
            )
        except ValueError as exc:
            raise _HttpFormInputError("回归基线 ID 格式无效") from exc
        if normalized_baseline_id is not None:
            baseline_context = load_guided_http_baseline(
                session,
                project_id=project.id,
                baseline_run_id=normalized_baseline_id,
                expected_golden_set_version_id=golden.id,
            )
            baseline_gate = baseline_context.gate_policy
            if (
                evaluation_scope.upper() != baseline_context.evaluation_scope
                or max_concurrency != baseline_context.limits.max_concurrency
                or case_timeout_ms != baseline_context.limits.case_timeout_ms
                or budget_units != baseline_context.limits.budget_units
                or (judge_mode == "enabled") != baseline_context.enable_judge
                or critical_case_pass_rate
                != baseline_gate.critical_case_pass_rate
                or overall_pass_rate != baseline_gate.overall_pass_rate
                or max_critical_regressions
                != baseline_gate.max_critical_regressions
                or max_infra_error_rate != baseline_gate.max_infra_error_rate
            ):
                raise _HttpFormInputError(
                    "回归范围、预算、Judge 或 Gate 已偏离基线；请从报告重新进入并使用锁定配置"
                )
            selected_ids = set(baseline_context.selected_case_ids)
            selected_cases = tuple(case for case in cases if case.id in selected_ids)
            if {case.id for case in selected_cases} != selected_ids:
                raise _HttpFormInputError(
                    "回归基线的精确 Case 选择与当前 Golden Set 不一致"
                )
            analysis_cases = list(selected_cases) if evaluation_scope == "smoke" else cases
            dry_run_case, analysis = _select_smoke_case(
                analysis_cases,
                judge_enabled=baseline_context.enable_judge,
            )
        else:
            dry_run_case, analysis = _select_smoke_case(
                cases,
                judge_enabled=judge_mode == "enabled",
            )
            if evaluation_scope == "smoke":
                selected_cases = (dry_run_case,) if dry_run_case is not None else ()
            else:
                selected_cases = tuple(cases)
        if dry_run_case is None:
            raise _HttpFormInputError(
                "当前 Golden Set 没有一条 Case 能在 Generic HTTP 的响应/Trace证据条件下形成二元结论；请先修正 Checker 或证据等级"
            )
        # The browser never chooses an arbitrary numeric subset.  Scope is a
        # semantic command and the server derives the exact immutable IDs.
        max_cases = len(selected_cases)
        session.rollback()

        headers = _parse_string_mapping(
            headers_json,
            label="非敏感 Headers",
            empty_value={},
        )
        request_mapping = _parse_string_mapping(
            request_mapping_json,
            label="Request Mapping",
            empty_value=None,
        )
        response_mapping = _parse_string_mapping(
            response_mapping_json,
            label="Response Mapping",
            empty_value=None,
        )
        assert headers is not None
        headers = dict(validate_request_headers(headers))
        config = GenericHTTPTargetConfig(
            adapter_type="GENERIC_HTTP",
            url=endpoint_url,
            method="POST",
            preset=preset,
            headers=headers,
            request_mapping=request_mapping,
            response_mapping=response_mapping,
            supports_idempotency=supports_idempotency,
            declared_read_only=True,
            test_environment=True,
            secret_header=secret_header.strip() or None,
        )
        version_command = TargetVersionCreate(
            name=version_name,
            description=description,
            model_name=model_name.strip() or None,
            prompt_version=prompt_version.strip() or None,
            data_version=data_version.strip() or None,
            build_sha=build_sha.strip() or None,
            release_notes=release_notes,
            secret_ref=secret_ref.strip() or None,
            config=config,
        )
        settings = get_settings()
        if budget_units > settings.run_budget_units:
            raise _HttpFormInputError(
                "Run 预算不能超过当前部署的 RUN_BUDGET_UNITS 上限"
            )
        effective_judge_enabled = (
            baseline_context.enable_judge
            if baseline_context is not None
            else judge_mode == "enabled"
        )
        judge_descriptor = (
            build_judge_descriptor(settings) if effective_judge_enabled else None
        )
        checked = await validate_target_url(
            config.url,
            TargetUrlPolicy(
                allowed_hosts=settings.allowed_target_host_set,
                allowed_ports=settings.allowed_target_port_set,
                allow_http=settings.allow_http_targets,
                allowed_http_hosts=settings.allowed_http_target_host_set,
                allowed_private_hosts=settings.allowed_private_target_host_set,
            ),
        )
        validated_http = {
            "normalized_url": checked.normalized_url,
            "host": checked.host,
            "port": checked.port,
            "resolved_addresses": list(checked.resolved_addresses),
        }

        with session.begin():
            target_result = create_target(
                session,
                project_id=project.id,
                command=TargetCreate(name=target_name, adapter_type="GENERIC_HTTP"),
                idempotency_key=_derived_key(normalized_operation_id, "target"),
                actor_id=_UI_ACTOR_ID,
                request_id=_request_id(request),
            )
            target_id = uuid.UUID(str(target_result.response["id"]))
            version_result = create_target_version(
                session,
                target_id=target_id,
                command=version_command,
                artifact_store=LocalArtifactStore(settings.artifact_root),
                validated_http=validated_http,
                idempotency_key=_derived_key(normalized_operation_id, "target-version"),
                actor_id=_UI_ACTOR_ID,
                request_id=_request_id(request),
            )
            target_version_id = uuid.UUID(str(version_result.response["id"]))
            target_version = session.get(TargetVersion, target_version_id)
            if target_version is None or target_version.endpoint_fingerprint is None:
                raise TargetWorkflowError("HTTP Target fingerprint is unavailable")
            intent = GuidedHttpRunIntent.model_validate(
                {
                    "schema_version": "agentproof.guided-http-run-intent.v1",
                    "operation_id": normalized_operation_id,
                    "project_id": project.id,
                    "golden_set_version_id": golden.id,
                    "target_version_id": target_version.id,
                    "golden_set_checksum": golden.checksum,
                    "target_endpoint_fingerprint": target_version.endpoint_fingerprint,
                    "baseline_run_id": normalized_baseline_id,
                    "evaluation_scope": evaluation_scope.upper(),
                    "selected_case_ids": [case.id for case in selected_cases],
                    "limits": {
                        "max_cases": max_cases,
                        "max_concurrency": max_concurrency,
                        "case_timeout_ms": case_timeout_ms,
                        "budget_units": budget_units,
                        **(
                            {"budget_metric": baseline_context.limits.budget_metric}
                            if baseline_context is not None
                            else {}
                        ),
                    },
                    "gate_policy": {
                        "critical_case_pass_rate": critical_case_pass_rate,
                        "overall_pass_rate": overall_pass_rate,
                        "max_critical_regressions": max_critical_regressions,
                        "max_infra_error_rate": max_infra_error_rate,
                    },
                    "enable_judge": effective_judge_enabled,
                }
            )
            validation_result = enqueue_target_validation(
                session,
                target_version_id=target_version.id,
                command=DryRunRequest(test_case_id=dry_run_case.id),
                guided_run_intent=intent,
                idempotency_key=_derived_key(normalized_operation_id, "dry-run"),
                actor_id=_UI_ACTOR_ID,
                request_id=_request_id(request),
            )
            if not validation_result.replayed:
                append_audit(
                    session,
                    workspace_id=project.workspace_id,
                    actor_type="USER",
                    actor_id=_UI_ACTOR_ID,
                    action="guided_http.run_authorized",
                    entity_type="target_version",
                    entity_id=target_version.id,
                    request_id=_request_id(request),
                    details={
                        "operation_id": normalized_operation_id,
                        "golden_set_version_id": str(golden.id),
                        "golden_set_checksum": golden.checksum,
                        "baseline_run_id": (
                            str(normalized_baseline_id)
                            if normalized_baseline_id is not None
                            else None
                        ),
                        "target_endpoint_fingerprint": target_version.endpoint_fingerprint,
                        "dry_run_case_id": str(dry_run_case.id),
                        "evaluation_scope": evaluation_scope.upper(),
                        "selected_case_ids": [str(case.id) for case in selected_cases],
                        "golden_case_count": len(cases),
                        "statically_evaluable_case_count": (
                            analysis.summary.evaluable_case_count
                            if judge_mode == "enabled"
                            else sum(
                                item.contract_valid and item.binary_rule_conclusion
                                for item in analysis.cases
                            )
                        ),
                        "run_limits": intent.limits.model_dump(mode="json"),
                        "gate_policy": intent.gate_policy.model_dump(mode="json"),
                        "enable_judge": intent.enable_judge,
                        "judge_evaluator": (
                            judge_descriptor.snapshot_fields()
                            if judge_descriptor is not None
                            else None
                        ),
                    },
                )
        return RedirectResponse(
            url=f"/ui/guided-http/{target_version_id}",
            status_code=status.HTTP_303_SEE_OTHER,
        )
    except Exception as exc:
        session.rollback()
        context_kwargs: dict[str, Any] = {
            "values": _safe_values(submitted),
            "errors": [_guided_error(exc)],
            "operation_id": _safe_retry_operation_id(operation_id),
        }
        if baseline_context is not None:
            context_kwargs["baseline"] = baseline_context
        context = _page_context(session, **context_kwargs)
        response = _render(
            request,
            "guided_http/setup.html",
            context,
            status_code=status.HTTP_409_CONFLICT,
        )
        response.headers.update(_NO_STORE_HEADERS)
        return response


def _retry_values_from_context(context: GuidedHttpRetryContext) -> dict[str, Any]:
    source = context.safe_target_fields
    values: dict[str, Any] = {
        "version_name": source.version_name or "v-next",
        "endpoint_url": source.endpoint_url or "",
        "preset": source.preset,
        "description": source.description or "",
        "model_name": source.model_name or "",
        "prompt_version": source.prompt_version or "",
        "build_sha": source.build_sha or "",
        "data_version": source.data_version or "",
        "release_notes": source.release_notes or "",
    }
    if source.request_mapping is not None:
        values["request_mapping_json"] = json.dumps(
            source.request_mapping,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        )
    if source.response_mapping is not None:
        values["response_mapping_json"] = json.dumps(
            source.response_mapping,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        )
    return values


def _retry_page_context(
    *,
    source_target_version_id: uuid.UUID,
    retry_context: GuidedHttpRetryContext | None,
    values: dict[str, Any] | None = None,
    errors: list[str] | None = None,
    operation_id: str | None = None,
) -> dict[str, Any]:
    settings = get_settings()
    evaluator_label = "已禁用，仅规则"
    rendered_errors = list(errors or [])
    if retry_context is not None and retry_context.intent.enable_judge:
        try:
            descriptor = build_judge_descriptor(settings)
            evaluator_label = f"{descriptor.provider_name} / {descriptor.model_name}"
        except JudgeConfigurationError as exc:
            evaluator_label = "配置不可用"
            rendered_errors.append(redact_text(str(exc)))
    if values is None and retry_context is not None:
        rendered_values = _retry_values_from_context(retry_context)
    else:
        rendered_values = dict(values or {})
    locked: dict[str, Any] | None = None
    if retry_context is not None:
        intent = retry_context.intent
        locked = {
            "source_target_id": str(retry_context.source_target_id),
            "source_target_version_id": str(retry_context.source_target_version_id),
            "source_job_id": str(retry_context.source_job_id),
            "dry_run_case_id": str(retry_context.dry_run_case_id),
            "failure_stage": retry_context.failure_stage,
            "error_code": retry_context.error_code,
            "target_name": retry_context.safe_target_fields.target_name or "当前 Agent",
            "golden_set_version_id": str(intent.golden_set_version_id),
            "golden_set_checksum": intent.golden_set_checksum,
            "baseline_run_id": (
                str(intent.baseline_run_id) if intent.baseline_run_id else None
            ),
            "evaluation_scope": intent.evaluation_scope,
            "selected_case_count": len(intent.selected_case_ids),
            "budget_metric": intent.limits.budget_metric,
            "budget_units": intent.limits.budget_units,
            "case_timeout_ms": intent.limits.case_timeout_ms,
            "max_concurrency": intent.limits.max_concurrency,
            "enable_judge": intent.enable_judge,
            "evaluator_label": evaluator_label,
            "gate_policy": intent.gate_policy.model_dump(mode="json"),
            "harness_binding": retry_context.harness_binding,
            "intent_sha256": retry_context.intent_sha256,
        }
        if intent.limits.budget_units > settings.run_budget_units:
            rendered_errors.append(
                "原任务冻结的预算高于当前部署上限；请从测试入口创建新的评测计划。"
            )
    return {
        "source_target_version_id": str(source_target_version_id),
        "retry_context": locked,
        "values": rendered_values,
        "form_errors": rendered_errors,
        "operation_id": operation_id or new_opaque_uuid(),
        "http_policy": _http_policy(),
        "retry_url": f"/ui/guided-http/{source_target_version_id}/retry",
        "progress_url": f"/ui/guided-http/{source_target_version_id}",
        "fresh_start_url": "/ui/test-my-agent",
        "nav_items": [
            {"label": "测试我的 Agent", "url": "/ui/test-my-agent", "current": False},
            {
                "label": "失败任务",
                "url": f"/ui/guided-http/{source_target_version_id}",
                "current": False,
            },
            {
                "label": "创建修正版本",
                "url": f"/ui/guided-http/{source_target_version_id}/retry",
                "current": True,
            },
        ],
    }


@router.get(
    "/ui/guided-http/{source_target_version_id}/retry",
    response_class=HTMLResponse,
)
def guided_http_retry_page(
    source_target_version_id: uuid.UUID,
    request: Request,
    session: Session = Depends(get_db),
) -> HTMLResponse:
    try:
        retry_context = load_guided_http_retry_context(
            session,
            source_target_version_id,
        )
        context = _retry_page_context(
            source_target_version_id=source_target_version_id,
            retry_context=retry_context,
        )
        status_code = status.HTTP_200_OK
    except Exception as exc:
        session.rollback()
        context = _retry_page_context(
            source_target_version_id=source_target_version_id,
            retry_context=None,
            errors=[_guided_error(exc)],
        )
        status_code = status.HTTP_409_CONFLICT
    response = _render(
        request,
        "guided_http/retry.html",
        context,
        status_code=status_code,
    )
    response.headers.update(_NO_STORE_HEADERS)
    return response


@router.post(
    "/ui/guided-http/{source_target_version_id}/retry",
    response_class=Response,
)
async def retry_guided_http_evaluation(
    source_target_version_id: uuid.UUID,
    request: Request,
    operation_id: Annotated[str, Form(min_length=8, max_length=180)],
    version_name: Annotated[str, Form(min_length=1, max_length=120)],
    endpoint_url: Annotated[str, Form(min_length=1, max_length=2_000)],
    preset: Annotated[
        str,
        Form(pattern="^(generic_answer|openai_chat|agentproof_canonical)$"),
    ] = "agentproof_canonical",
    description: Annotated[str, Form(max_length=2_000)] = "",
    model_name: Annotated[str, Form(max_length=200)] = "",
    prompt_version: Annotated[str, Form(max_length=200)] = "",
    build_sha: Annotated[str, Form(max_length=64)] = "",
    data_version: Annotated[str, Form(max_length=200)] = "",
    release_notes: Annotated[str, Form(max_length=4_000)] = "",
    secret_ref: Annotated[str, Form(max_length=200)] = "",
    secret_header: Annotated[str, Form(max_length=100)] = "",
    headers_json: Annotated[str, Form(max_length=20_000)] = "{}",
    request_mapping_json: Annotated[str, Form(max_length=20_000)] = "",
    response_mapping_json: Annotated[str, Form(max_length=20_000)] = "",
    supports_idempotency: Annotated[bool, Form()] = False,
    declared_read_only: Annotated[bool, Form()] = False,
    test_environment: Annotated[bool, Form()] = False,
    auto_run_authorized: Annotated[bool, Form()] = False,
    session: Session = Depends(get_db),
) -> Response:
    retry_context: GuidedHttpRetryContext | None = None
    submitted = {
        "version_name": version_name,
        "endpoint_url": endpoint_url,
        "preset": preset,
        "description": description,
        "model_name": model_name,
        "prompt_version": prompt_version,
        "build_sha": build_sha,
        "data_version": data_version,
        "release_notes": release_notes,
        "request_mapping_json": request_mapping_json,
        "response_mapping_json": response_mapping_json,
    }
    try:
        normalized_operation_id = validate_opaque_identifier(
            operation_id,
            label="guided HTTP retry operation ID",
        )
        retry_context = load_guided_http_retry_context(
            session,
            source_target_version_id,
        )
        if not auto_run_authorized:
            raise _HttpFormInputError(
                "必须重新明确授权：仅在新版本 Dry Run 成功后启动原冻结范围"
            )
        if not declared_read_only or not test_environment:
            raise _HttpFormInputError("重试仍只允许已授权、只读或 Mock 的测试环境")
        settings = get_settings()
        if retry_context.intent.limits.budget_units > settings.run_budget_units:
            raise _HttpFormInputError(
                "原任务冻结的预算高于当前部署上限；请创建新的评测计划"
            )
        judge_descriptor = (
            build_judge_descriptor(settings)
            if retry_context.intent.enable_judge
            else None
        )
        headers = _parse_string_mapping(
            headers_json,
            label="非敏感 Headers",
            empty_value={},
        )
        request_mapping = _parse_string_mapping(
            request_mapping_json,
            label="Request Mapping",
            empty_value=None,
        )
        response_mapping = _parse_string_mapping(
            response_mapping_json,
            label="Response Mapping",
            empty_value=None,
        )
        assert headers is not None
        headers = dict(validate_request_headers(headers))
        config = GenericHTTPTargetConfig(
            adapter_type="GENERIC_HTTP",
            url=endpoint_url,
            method="POST",
            preset=preset,
            headers=headers,
            request_mapping=request_mapping,
            response_mapping=response_mapping,
            supports_idempotency=supports_idempotency,
            declared_read_only=True,
            test_environment=True,
            secret_header=secret_header.strip() or None,
        )
        version_command = TargetVersionCreate(
            name=version_name,
            description=description,
            model_name=model_name.strip() or None,
            prompt_version=prompt_version.strip() or None,
            data_version=data_version.strip() or None,
            build_sha=build_sha.strip() or None,
            release_notes=release_notes,
            secret_ref=secret_ref.strip() or None,
            config=config,
        )
        # DNS resolution must never be held inside a database transaction.
        session.rollback()
        checked = await validate_target_url(
            config.url,
            TargetUrlPolicy(
                allowed_hosts=settings.allowed_target_host_set,
                allowed_ports=settings.allowed_target_port_set,
                allow_http=settings.allow_http_targets,
                allowed_http_hosts=settings.allowed_http_target_host_set,
                allowed_private_hosts=settings.allowed_private_target_host_set,
            ),
        )
        validated_http = {
            "normalized_url": checked.normalized_url,
            "host": checked.host,
            "port": checked.port,
            "resolved_addresses": list(checked.resolved_addresses),
        }

        with session.begin():
            locked_context = load_guided_http_retry_context(
                session,
                source_target_version_id,
                lock=True,
            )
            if (
                locked_context.source_target_id != retry_context.source_target_id
                or locked_context.intent_sha256 != retry_context.intent_sha256
                or locked_context.dry_run_case_id != retry_context.dry_run_case_id
            ):
                raise GuidedHttpRunError(
                    "GUIDED_RETRY_SOURCE_CHANGED",
                    "guided HTTP retry source changed during authorization",
                )
            project = session.get(Project, locked_context.intent.project_id)
            if project is None:
                raise GuidedHttpRunError(
                    "GUIDED_RETRY_PROJECT_MISSING",
                    "guided HTTP retry project is missing",
                )
            version_result = create_target_version(
                session,
                target_id=locked_context.source_target_id,
                command=version_command,
                artifact_store=LocalArtifactStore(settings.artifact_root),
                validated_http=validated_http,
                idempotency_key=_derived_key(
                    normalized_operation_id,
                    "retry-target-version",
                ),
                actor_id=_UI_ACTOR_ID,
                request_id=_request_id(request),
            )
            target_version_id = uuid.UUID(str(version_result.response["id"]))
            target_version = session.get(TargetVersion, target_version_id)
            if target_version is None or target_version.endpoint_fingerprint is None:
                raise TargetWorkflowError("HTTP Target fingerprint is unavailable")
            new_intent_payload = locked_context.intent.model_dump(mode="json")
            new_intent_payload.update(
                {
                    "operation_id": normalized_operation_id,
                    "target_version_id": str(target_version.id),
                    "target_endpoint_fingerprint": target_version.endpoint_fingerprint,
                }
            )
            new_intent = GuidedHttpRunIntent.model_validate(new_intent_payload)
            validation_result = enqueue_target_validation(
                session,
                target_version_id=target_version.id,
                command=DryRunRequest(test_case_id=locked_context.dry_run_case_id),
                guided_run_intent=new_intent,
                idempotency_key=_derived_key(normalized_operation_id, "retry-dry-run"),
                actor_id=_UI_ACTOR_ID,
                request_id=_request_id(request),
            )
            if not validation_result.replayed:
                append_audit(
                    session,
                    workspace_id=project.workspace_id,
                    actor_type="USER",
                    actor_id=_UI_ACTOR_ID,
                    action="guided_http.retry_authorized",
                    entity_type="target_version",
                    entity_id=target_version.id,
                    request_id=_request_id(request),
                    details={
                        "operation_id": normalized_operation_id,
                        "source_target_version_id": str(
                            locked_context.source_target_version_id
                        ),
                        "source_job_id": str(locked_context.source_job_id),
                        "source_error_code": locked_context.error_code,
                        "source_intent_sha256": locked_context.intent_sha256,
                        "golden_set_version_id": str(new_intent.golden_set_version_id),
                        "golden_set_checksum": new_intent.golden_set_checksum,
                        "baseline_run_id": (
                            str(new_intent.baseline_run_id)
                            if new_intent.baseline_run_id
                            else None
                        ),
                        "dry_run_case_id": str(locked_context.dry_run_case_id),
                        "evaluation_scope": new_intent.evaluation_scope,
                        "selected_case_ids": [
                            str(case_id) for case_id in new_intent.selected_case_ids
                        ],
                        "run_limits": new_intent.limits.model_dump(mode="json"),
                        "gate_policy": new_intent.gate_policy.model_dump(mode="json"),
                        "enable_judge": new_intent.enable_judge,
                        "harness_binding": locked_context.harness_binding,
                        "judge_evaluator": (
                            judge_descriptor.snapshot_fields()
                            if judge_descriptor is not None
                            else None
                        ),
                    },
                )
        return RedirectResponse(
            url=f"/ui/guided-http/{target_version_id}",
            status_code=status.HTTP_303_SEE_OTHER,
        )
    except Exception as exc:
        session.rollback()
        if retry_context is None:
            try:
                retry_context = load_guided_http_retry_context(
                    session,
                    source_target_version_id,
                )
            except Exception:
                retry_context = None
                session.rollback()
        context = _retry_page_context(
            source_target_version_id=source_target_version_id,
            retry_context=retry_context,
            values=_safe_values(submitted),
            errors=[_guided_error(exc)],
            operation_id=_safe_retry_operation_id(operation_id),
        )
        response = _render(
            request,
            "guided_http/retry.html",
            context,
            status_code=status.HTTP_409_CONFLICT,
        )
        response.headers.update(_NO_STORE_HEADERS)
        return response


_GUIDED_FAILURE_GUIDANCE: dict[str, dict[str, Any]] = {
    "GUIDED_RUN_TOKEN_TELEMETRY_REQUIRED": {
        "title": "响应缺少 Token 用量",
        "explanation": (
            "当前评测按 total_tokens 冻结预算，但 Dry Run 响应没有同时提供"
            " usage.input_tokens 与 usage.output_tokens。"
        ),
        "next_step": "修正响应 Mapping 或 Agent 响应后，创建新的 TargetVersion 重试。",
        "required_fields": ("usage.input_tokens", "usage.output_tokens"),
    },
    "GUIDED_RUN_COST_TELEMETRY_REQUIRED": {
        "title": "响应缺少成本用量",
        "explanation": (
            "当前评测按 cost_units 冻结预算，但 Dry Run 响应没有提供"
            " usage.cost_units。"
        ),
        "next_step": "修正响应 Mapping 或 Agent 响应后，创建新的 TargetVersion 重试。",
        "required_fields": ("usage.cost_units",),
    },
    "GUIDED_RUN_DRY_RUN_NOT_TRUSTED": {
        "title": "Dry Run 证据不完整",
        "explanation": "连通性、响应合同、只读声明或送达状态未同时通过。",
        "next_step": "核对 Endpoint、JSON 形状和 Mapping，再创建新版本重试。",
        "required_fields": (),
    },
    "GUIDED_RUN_GOLDEN_CHECKSUM_MISMATCH": {
        "title": "测试标准已经变化",
        "explanation": "原任务冻结的 Golden Set checksum 与当前批准版本不再一致。",
        "next_step": "返回项目确认当前测试标准，再发起一次新的评测。",
        "required_fields": (),
    },
    "GUIDED_RUN_CREATE_PRECONDITION_FAILED": {
        "title": "正式评测前置条件未通过",
        "explanation": "Dry Run 已完成，但冻结版本、预算、Gate 或 Judge 配置未通过复核。",
        "next_step": "保留当前证据，检查冻结设置后创建新版本重试。",
        "required_fields": (),
    },
    "RUNNER_JOB_DEAD": {
        "title": "后台 Runner 未完成任务",
        "explanation": "任务已达到有界重试上限，正式 Run 没有被静默重复创建。",
        "next_step": "确认 Runner 已恢复，再从本页创建修正版本。",
        "required_fields": (),
    },
}


def _failure_guidance(
    *,
    validation: dict[str, Any],
    guided: dict[str, Any],
) -> dict[str, Any] | None:
    error_code = guided.get("error_code")
    validation_error = validation.get("error")
    if not isinstance(error_code, str) and isinstance(validation_error, dict):
        candidate = validation_error.get("code")
        error_code = candidate if isinstance(candidate, str) else None
    failed = guided.get("status") == "FAILED" or validation.get("status") == "FAILED"
    if not failed and error_code is None:
        return None
    normalized_code = error_code or "GUIDED_RUN_NOT_STARTED"
    guidance = _GUIDED_FAILURE_GUIDANCE.get(
        normalized_code,
        {
            "title": "后台任务未能完成",
            "explanation": "系统已停止后续写入，并保留当前版本与安全错误码。",
            "next_step": "创建新的 TargetVersion；失败版本不会被原位修改。",
            "required_fields": (),
        },
    )
    return {"error_code": normalized_code, **guidance}


def _guided_progress_context(
    session: Session,
    target_version_id: uuid.UUID,
) -> dict[str, Any]:
    version = session.get(TargetVersion, target_version_id)
    target = session.get(Target, version.target_id) if version else None
    project = session.get(Project, target.project_id) if target else None
    if version is None or target is None or project is None:
        raise HTTPException(status_code=404, detail="guided HTTP target not found")
    validation = dict(version.last_validation or {})
    try:
        progress = load_guided_http_run_progress(session, version)
    except GuidedHttpRunError:
        progress = None
    if (
        progress is not None
        and progress.project_id == project.id
        and progress.target_version_id == version.id
    ):
        guided = progress.model_dump(mode="json")
        run_id = progress.run_id
    else:
        raw_guided = validation.get("guided_run")
        guided = dict(raw_guided) if isinstance(raw_guided, dict) else {}
        guided = {
            **guided,
            "status": "FAILED",
            "error_code": "GUIDED_RUN_PROGRESS_INVALID",
        }
        run_id = None
    domain_pending = version.state == "VALIDATING" or guided.get("status") in {
        "VALIDATING",
        "QUEUED",
    }
    runtime_pause: dict[str, str] | None = None
    if domain_pending:
        try:
            runtime = read_runtime_readiness(session, get_settings())
        except (SQLAlchemyError, RuntimePresenceError, ValueError):
            runtime = None
            runtime_pause = {
                "code": "RUNTIME_READINESS_UNAVAILABLE",
                "title": "暂时无法确认后台执行服务",
                "explanation": (
                    "任务、冻结口径和已有证据仍保存在 PostgreSQL；"
                    "请不要重复提交，待本地服务恢复后重新检查。"
                ),
            }
        if runtime is not None and not runtime.ready:
            role_labels = {
                RuntimeRole.WORKER_CONTROL: "规则、Judge 与报告服务",
                RuntimeRole.WORKER_RUNNER: "Agent 调用服务",
                RuntimeRole.SCHEDULER: "租约恢复服务",
            }
            role_codes = {
                RuntimeRole.WORKER_CONTROL: "RUNTIME_WORKER_CONTROL_UNAVAILABLE",
                RuntimeRole.WORKER_RUNNER: "RUNTIME_WORKER_RUNNER_UNAVAILABLE",
                RuntimeRole.SCHEDULER: "RUNTIME_SCHEDULER_UNAVAILABLE",
            }
            blocked = next(
                (
                    item
                    for item in runtime.roles
                    if item.status is not RuntimePresenceStatus.READY
                ),
                None,
            )
            if blocked is None:
                runtime_pause = {
                    "code": "RUNTIME_PRESENCE_INVALID",
                    "title": "后台执行服务身份不完整",
                    "explanation": (
                        "任务、冻结口径和已有证据仍保存在 PostgreSQL；"
                        "请不要重复提交，待本地服务恢复后重新检查。"
                    ),
                }
            else:
                runtime_pause = {
                    "code": role_codes[blocked.role],
                    "title": f"{role_labels[blocked.role]}暂未就绪",
                    "explanation": (
                        "任务、冻结口径和已有证据仍保存在 PostgreSQL；"
                        "请不要重复提交，待本地服务恢复后重新检查。"
                    ),
                }
    pending = domain_pending and runtime_pause is None
    failed = version.state == "VALIDATION_FAILED" or guided.get("status") == "FAILED"
    retry_available = False
    retry_url = "/ui/test-my-agent"
    if failed:
        try:
            retry_context = load_guided_http_retry_context(session, version.id)
            retry_available = (
                retry_context.source_target_version_id == version.id
                and retry_context.intent.project_id == project.id
            )
        except GuidedHttpRunError:
            retry_available = False
        if retry_available:
            retry_url = f"/ui/guided-http/{version.id}/retry"
    return {
        "project_name": project.name,
        "target_name": target.name,
        "target_version_name": version.name,
        "target_version_id": str(version.id),
        "target_state": version.state,
        "validation": validation,
        "guided_run": guided,
        "pending": pending,
        "runtime_pause": runtime_pause,
        "run_id": str(run_id) if run_id else None,
        "run_url": f"/ui/runs/{run_id}" if run_id else None,
        "failure_guidance": _failure_guidance(
            validation=validation,
            guided=guided,
        ),
        "refresh_url": f"/ui/guided-http/{version.id}",
        "retry_available": retry_available,
        "retry_url": retry_url,
        "nav_items": [
            {"label": "测试我的 Agent", "url": "/ui/test-my-agent", "current": False},
            {"label": "接入进度", "url": f"/ui/guided-http/{version.id}", "current": True},
        ],
    }


@router.get("/ui/guided-http/{target_version_id}", response_class=Response)
def guided_http_progress(
    target_version_id: uuid.UUID,
    request: Request,
    session: Session = Depends(get_db),
) -> Response:
    context = _guided_progress_context(session, target_version_id)
    if context["run_url"] and request.headers.get("HX-Request") == "true":
        return Response(status_code=204, headers={"HX-Redirect": context["run_url"]})
    if context["run_url"] and request.headers.get("HX-Request") != "true":
        return RedirectResponse(context["run_url"], status_code=status.HTTP_303_SEE_OTHER)
    response = _render(request, "guided_http/progress.html", context)
    response.headers.update(_NO_STORE_HEADERS)
    return response


__all__ = ["router"]
