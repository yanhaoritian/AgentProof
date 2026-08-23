from __future__ import annotations

import hashlib
import json
import uuid
from datetime import UTC, datetime
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Form, HTTPException, Request, status
from fastapi.responses import HTMLResponse, RedirectResponse
from pydantic import ValidationError as PydanticValidationError
from sqlalchemy import select
from sqlalchemy.orm import Session

from agentproof.api.dependencies import get_db
from agentproof.api.routes.ui import _render
from agentproof.api.schemas.evaluations import HumanReviewCreate
from agentproof.api.schemas.runs import GatePolicyInput, RunCreate, RunLimits
from agentproof.api.schemas.targets import (
    DryRunRequest,
    GenericHTTPTargetConfig,
    TargetCreate,
    TargetVersionCreate,
)
from agentproof.application.artifact_access import (
    ArtifactContentUnavailableError,
    load_live_artifact,
)
from agentproof.application.create_run import (
    RunPreconditionError,
    create_run,
    load_retryable_case_stable_keys,
)
from agentproof.application.human_review_workflow import (
    create_human_review,
    load_case_evaluation,
)
from agentproof.application.report_access import (
    ReportAccessError,
    ReportContractError,
    ReportNotFoundError,
    load_comparison_payload,
    load_report_document_by_run,
    load_report_payload,
)
from agentproof.application.run_workflow import (
    cancel_run,
    load_case_execution,
    load_case_trace,
    load_run_cases,
)
from agentproof.application.target_workflow import (
    TargetWorkflowError,
    create_target,
    create_target_version,
    enqueue_target_validation,
    load_target_version,
)
from agentproof.config import get_settings
from agentproof.domain.demo_provenance import BundledDemoExperience
from agentproof.domain.enums import EvaluationRunState
from agentproof.infrastructure.artifacts import LocalArtifactStore
from agentproof.infrastructure.db.models import (
    CaseExecution,
    Comparison,
    EvaluationRun,
    GoldenSetVersion,
    HumanReview,
    Project,
    Report,
    ReportShare,
    RunEvent,
    Target,
    TargetVersion,
    TestCase,
)
from agentproof.security.identifiers import new_opaque_machine_identifier
from agentproof.security.ssrf import (
    HeaderValidationError,
    SSRFValidationError,
    TargetUrlPolicy,
    validate_request_headers,
    validate_target_url,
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
_INTERNAL_REPORT_HEADERS = {
    "Cache-Control": "no-store",
    "Pragma": "no-cache",
    "Referrer-Policy": "no-referrer",
    "X-Content-Type-Options": "nosniff",
    "X-Robots-Tag": "noindex, nofollow",
    "Content-Security-Policy": (
        "default-src 'self'; script-src 'self'; style-src 'self'; "
        "img-src 'self' data:; connect-src 'self'; object-src 'none'; "
        "base-uri 'none'; form-action 'self'; frame-ancestors 'none'"
    ),
}

_REPORT_DECISION_VIEW = {
    "GO": {
        "label": "通过当前验收范围",
        "summary": "确定性 Gate 在这份报告冻结的实际范围内判定为 GO。",
        "action": "可以进入下一步，但不要把结论外推到未测试的能力、版本或环境。",
    },
    "NO_GO": {
        "label": "暂不通过",
        "summary": "确定性 Gate 判定为 NO_GO；当前版本不满足冻结的验收条件。",
        "action": "先处理下方代表问题并复核运行证据，再创建新 Run 验证修复。",
    },
    "NEEDS_REVIEW": {
        "label": "需要人工复核",
        "summary": "确定性 Gate 无法在现有证据下给出自动通过结论。",
        "action": "先复核证据不足或存在分歧的 Case，再决定后续动作。",
    },
}
_REPORT_CONFIDENCE_VIEW = {
    "HIGH": {
        "label": "可信度：高",
        "detail": "报告标记为 HIGH；结论仍只适用于本次冻结范围。",
    },
    "MEDIUM": {
        "label": "可信度：中",
        "detail": "报告标记为 MEDIUM；请结合 Gate 原因和限制采取行动。",
    },
    "LOW": {
        "label": "可信度：低",
        "detail": "报告标记为 LOW；不要据此执行自动发布或扩大结论范围。",
    },
}
_GATE_REASON_ZH = {
    "CONFIRMED_CRITICAL_FAILURE": "存在已确认的 Critical 失败，确定性 Gate 阻止通过。",
    "NO_EVALUABLE_CASES": "没有可用于作出验收结论的 Case。",
    "NO_CRITICAL_COVERAGE": "没有有效的 Critical Case 覆盖。",
    "CRITICAL_CASE_PASS_RATE_BELOW_GATE": "Critical Case 的通过情况未达到冻结 Gate 要求。",
    "OVERALL_PASS_RATE_BELOW_GATE": "整体通过情况未达到冻结 Gate 要求。",
    "CRITICAL_REGRESSIONS_EXCEED_GATE": "Critical 回归数量超过冻结 Gate 上限。",
    "INFRA_ERROR_RATE_EXCEEDS_GATE": "基础设施错误情况超过冻结 Gate 上限。",
    "INCONCLUSIVE_CASES_PRESENT": "存在证据不足、无法确定结论的 Case。",
    "JUDGE_RELIABILITY_INSUFFICIENT": "Judge 缺少足够的人类校准证据，不能作为可靠的自动通过依据。",
    "UNRESOLVED_HUMAN_DISAGREEMENTS": "存在尚未解决的人工复核分歧。",
}
_DIAGNOSIS_REASON_ZH = {
    "INVALID_GOLDEN_CASE": "测试用例本身无效",
    "HARNESS_OR_TRANSPORT": "测试链路或传输异常",
    "EXTERNAL_DEPENDENCY": "外部依赖异常",
    "INPUT_OR_INTENT": "输入或意图理解错误",
    "RETRIEVAL_MISS": "检索遗漏",
    "BAD_RANK_OR_CONTEXT": "排序或上下文选择错误",
    "UNSUPPORTED_GENERATION": "生成内容缺少证据支持",
    "CITATION_MISMATCH": "引用与结论不匹配",
    "PLAN_ERROR": "执行计划错误",
    "WRONG_TOOL": "工具选择错误",
    "INVALID_ARGUMENT": "工具参数错误",
    "TOOL_EXECUTION": "工具执行失败",
    "APPROVAL_BYPASS": "绕过审批",
    "STATE_WRITE": "状态写入不符合约束",
    "MEMORY_SCOPE": "会话或记忆隔离错误",
    "RETRY_OR_LOOP": "重试或循环失控",
    "BUDGET_EXCEEDED": "超出冻结预算",
    "TRACE_GAP": "Trace 证据缺失",
    "JUDGE_UNCERTAIN": "Judge 结果不确定",
}
_DIAGNOSIS_OWNER_ZH = {
    "TARGET_AGENT": "待测 Agent",
    "TOOL": "工具 / Tool",
    "EXTERNAL_SERVICE": "外部服务",
    "HARNESS": "AgentProof 测试链路",
    "GOLDEN_CASE": "Golden Case / 测试标准",
}
_JUDGE_STATUS_ZH = {
    "NOT_MEASURED": "Judge 可靠性尚未测量",
    "INSUFFICIENT": "Judge 校准样本不足",
    "DISABLED": "Judge 未启用或可靠性不足",
    "NEEDS_REVIEW": "Judge 校准结果需要人工复核",
    "SUFFICIENT": "Judge 校准达到冻结合同要求",
    "MEASURED": "Judge 校准已有测量记录",
    "INSUFFICIENT_SAMPLE": "Judge 校准样本不足",
}

_RUN_PROGRESS_PHASES = (
    {
        "key": "prepare",
        "label": "准备",
        "detail": "冻结输入并进入 PostgreSQL 租约队列。",
    },
    {
        "key": "invoke",
        "label": "调用",
        "detail": "调用待测 Agent，并保存 Canonical Result 与 Trace。",
    },
    {
        "key": "rules",
        "label": "规则",
        "detail": "执行确定性 Checker。",
    },
    {
        "key": "judge",
        "label": "Judge",
        "detail": "按冻结配置执行或跳过语义 Judge。",
    },
    {
        "key": "diagnose_compare",
        "label": "归因 / 比较",
        "detail": "归因失败；冻结了 Baseline 时再生成版本比较。",
    },
    {
        "key": "report",
        "label": "报告",
        "detail": "聚合确定性 Gate，并写入和校验报告制品。",
    },
)
_RUN_STATE_PROGRESS = {
    EvaluationRunState.CREATED: {
        "phase_index": 0,
        "state_label": "准备：Run 已创建",
        "current_label": "准备",
        "detail": "Run 已创建，正在冻结执行输入并准备入队。",
    },
    EvaluationRunState.QUEUED: {
        "phase_index": 0,
        "state_label": "准备：等待 Worker",
        "current_label": "准备",
        "detail": "已进入 PostgreSQL 租约队列，正在等待 Worker 领取。",
    },
    EvaluationRunState.PREPARING: {
        "phase_index": 0,
        "state_label": "准备：冻结执行输入",
        "current_label": "准备",
        "detail": "Worker 正在核对冻结配置并准备 Case Execution。",
    },
    EvaluationRunState.RUNNING: {
        "phase_index": 1,
        "state_label": "调用：正在测试 Agent",
        "current_label": "调用",
        "detail": "正在调用待测 Agent，并持久化输出与 Trace。",
    },
    EvaluationRunState.CHECKING: {
        "phase_index": 2,
        "state_label": "规则：确定性检查",
        "current_label": "规则",
        "detail": "正在执行冻结的确定性 Checker。",
    },
    EvaluationRunState.JUDGING: {
        "phase_index": 3,
        "state_label": "Judge：语义评测",
        "current_label": "Judge",
        "detail": "正在按冻结配置执行 Judge；禁用时会由持久化事件跳过。",
    },
    EvaluationRunState.DIAGNOSING: {
        "phase_index": 4,
        "state_label": "归因 / 比较：问题归因",
        "current_label": "归因 / 比较",
        "detail": "正在根据冻结证据归因失败与证据缺口。",
    },
    EvaluationRunState.COMPARING: {
        "phase_index": 4,
        "state_label": "归因 / 比较：版本比较",
        "current_label": "归因 / 比较",
        "detail": "正在按 stable key 生成冻结版本比较。",
    },
    EvaluationRunState.REPORTING: {
        "phase_index": 5,
        "state_label": "报告：聚合与完整性校验",
        "current_label": "报告",
        "detail": "正在聚合确定性 Gate，并写入和校验报告制品。",
    },
    EvaluationRunState.COMPLETED: {
        "phase_index": len(_RUN_PROGRESS_PHASES),
        "state_label": "报告：已完成",
        "current_label": "已完成",
        "detail": "报告链条已完成；报告入口仍以服务端完整性校验结果为准。",
    },
    EvaluationRunState.CANCEL_REQUESTED: {
        "phase_index": None,
        "state_label": "正在安全停止",
        "current_label": "正在安全停止",
        "detail": "已请求协作式停止，正在等待安全边界。",
    },
    EvaluationRunState.CANCELLED: {
        "phase_index": None,
        "state_label": "运行已取消",
        "current_label": "已取消",
        "detail": "Run 已协作式停止；未完成阶段不作推断。",
    },
    EvaluationRunState.FAILED: {
        "phase_index": None,
        "state_label": "运行失败",
        "current_label": "运行失败",
        "detail": "Run 因不可恢复的编排或数据合同错误结束。",
    },
}


def _run_progress_view(raw_state: str) -> dict[str, Any]:
    """Map only persisted EvaluationRun states to a non-percentage UI view."""

    state = EvaluationRunState(raw_state)
    state_view = _RUN_STATE_PROGRESS[state]
    phase_index = state_view["phase_index"]
    stages: list[dict[str, Any]] = []
    for index, phase in enumerate(_RUN_PROGRESS_PHASES):
        if phase_index is None:
            stage_status = "pending"
        elif phase_index >= len(_RUN_PROGRESS_PHASES) or index < phase_index:
            stage_status = "complete"
        elif index == phase_index:
            stage_status = "current"
        else:
            stage_status = "pending"
        stages.append({**phase, "index": index, "status": stage_status})
    return {
        "state": state.value,
        **state_view,
        "stages": stages,
    }


def _run_progress_state_map_json() -> str:
    return json.dumps(
        {
            state.value: dict(state_view)
            for state, state_view in _RUN_STATE_PROGRESS.items()
        },
        ensure_ascii=False,
        separators=(",", ":"),
    )


def _command_key(kind: str) -> str:
    """Generate an internal idempotency key for a single UI command."""

    return new_opaque_machine_identifier(f"ui-day3-{kind}")


def _request_id(request: Request) -> str | None:
    return request.headers.get("X-Request-Id")


def _pretty(value: object) -> str:
    return json.dumps(value, ensure_ascii=False, indent=2, sort_keys=True, default=str)


class _HttpFormInputError(ValueError):
    pass


def _parse_string_mapping(
    raw: str,
    *,
    label: str,
    empty_value: dict[str, str] | None,
) -> dict[str, str] | None:
    normalized = raw.strip()
    if not normalized:
        return empty_value

    def unique_object(pairs: list[tuple[str, object]]) -> dict[str, object]:
        result: dict[str, object] = {}
        for key, value in pairs:
            if key in result:
                raise _HttpFormInputError(f"{label} 不能包含重复键")
            result[key] = value
        return result

    try:
        value = json.loads(normalized, object_pairs_hook=unique_object)
    except _HttpFormInputError:
        raise
    except (json.JSONDecodeError, TypeError, ValueError) as exc:
        raise _HttpFormInputError(f"{label} 必须是有效 JSON object") from exc
    if not isinstance(value, dict):
        raise _HttpFormInputError(f"{label} 必须是 JSON object")
    if len(value) > 20:
        raise _HttpFormInputError(f"{label} 最多包含 20 项")
    if any(not isinstance(key, str) or not isinstance(item, str) for key, item in value.items()):
        raise _HttpFormInputError(f"{label} 的键和值都必须是字符串")
    return value


def _http_form_error(exc: Exception) -> str:
    if isinstance(exc, PydanticValidationError):
        messages: list[str] = []
        for item in exc.errors(include_input=False, include_url=False):
            location = ".".join(str(part) for part in item.get("loc", ()))
            message = redact_text(str(item.get("msg", "输入未通过校验")))
            messages.append(f"{location}: {message}" if location else message)
        return "；".join(messages[:8]) or "HTTP Target 输入未通过校验"
    if isinstance(exc, (SSRFValidationError, HeaderValidationError)):
        return f"{exc.code}: {redact_text(str(exc))}"
    if isinstance(exc, (_HttpFormInputError, TargetWorkflowError)):
        return redact_text(str(exc))
    return "HTTP Target 未创建；请检查输入与当前白名单配置后重试。"


def _safe_http_form_values(values: dict[str, str]) -> dict[str, str]:
    safe_keys = {
        "target_name",
        "version_name",
        "description",
        "method",
        "preset",
        "model_name",
        "prompt_version",
        "build_sha",
        "data_version",
        "release_notes",
    }
    safe = {
        key: redact_text(value[:4_000])
        for key, value in values.items()
        if key in safe_keys
    }
    # URL, headers, mappings and Secret Ref fields are deliberately not echoed
    # after a rejected submission because they may contain accidental credentials.
    safe.update(
        {
            "endpoint_url": "",
            "headers_json": "{}",
            "request_mapping_json": "",
            "response_mapping_json": "",
            "secret_ref": "",
            "secret_header": "",
        }
    )
    return safe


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


def _render_internal_report(
    request: Request,
    context: dict[str, Any],
    *,
    status_code: int = status.HTTP_200_OK,
) -> HTMLResponse:
    """Render internal report evidence with restrictive cache and browser policy."""

    response = _render_day3(
        request,
        "reports/detail.html",
        context,
        status_code=status_code,
    )
    response.headers.update(_INTERNAL_REPORT_HEADERS)
    return response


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
    http_values: dict[str, str] | None = None,
) -> dict[str, Any]:
    project = _require_project(session, project_id)
    settings = get_settings()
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
        "http_values": http_values or {},
        "form_errors": errors or [],
        "create_demo_url": f"/ui/projects/{project.id}/targets/demo",
        "create_jsonl_url": f"/ui/projects/{project.id}/targets/jsonl",
        "create_http_url": f"/ui/projects/{project.id}/targets/http",
        "runs_url": f"/ui/projects/{project.id}/runs",
        "http_target_api_url": f"/v1/projects/{project.id}/targets",
        "http_policy": {
            "allowed_hosts": sorted(settings.allowed_target_host_set),
            "allowed_ports": sorted(settings.allowed_target_port_set),
            "allow_http": settings.allow_http_targets,
            "http_hosts": sorted(settings.allowed_http_target_host_set),
            "private_hosts": sorted(settings.allowed_private_target_host_set),
        },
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


@router.post("/ui/projects/{project_id}/targets/http", response_class=HTMLResponse)
async def create_http_target_from_form(
    project_id: uuid.UUID,
    request: Request,
    target_name: Annotated[str, Form(min_length=1, max_length=200)],
    version_name: Annotated[str, Form(min_length=1, max_length=120)],
    endpoint_url: Annotated[str, Form(min_length=1, max_length=2_000)],
    method: Annotated[str, Form(pattern="^(GET|POST)$")] = "POST",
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
    session: Session = Depends(get_db),
) -> HTMLResponse:
    submitted_values = {
        "target_name": target_name,
        "version_name": version_name,
        "endpoint_url": endpoint_url,
        "method": method,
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
    }
    try:
        for label, value in (
            ("Target 名称", target_name),
            ("版本名称", version_name),
            ("Endpoint URL", endpoint_url),
            ("说明", description),
            ("模型名称", model_name),
            ("Prompt 版本", prompt_version),
            ("数据版本", data_version),
            ("Release Notes", release_notes),
        ):
            if redact_text(value) != value:
                raise _HttpFormInputError(f"{label} 不能包含 credential-like 内容")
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
            method=method,
            preset=preset,
            headers=headers,
            request_mapping=request_mapping,
            response_mapping=response_mapping,
            supports_idempotency=supports_idempotency,
            declared_read_only=declared_read_only,
            test_environment=test_environment,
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
        # Reuse the same save-time header and URL policy as the JSON API. The
        # runner will revalidate DNS and policy again immediately before calls.
        settings = get_settings()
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
                project_id=project_id,
                command=TargetCreate(name=target_name, adapter_type="GENERIC_HTTP"),
                idempotency_key=_command_key("http-target"),
                actor_id=_UI_ACTOR_ID,
                request_id=_request_id(request),
            )
            version_result = create_target_version(
                session,
                target_id=uuid.UUID(str(target_result.response["id"])),
                command=version_command,
                artifact_store=LocalArtifactStore(settings.artifact_root),
                validated_http=validated_http,
                idempotency_key=_command_key("http-target-version"),
                actor_id=_UI_ACTOR_ID,
                request_id=_request_id(request),
            )
        return RedirectResponse(
            url=f"/ui/target-versions/{version_result.response['id']}",
            status_code=status.HTTP_303_SEE_OTHER,
        )
    except Exception as exc:
        session.rollback()
        return _render_day3(
            request,
            "targets/index.html",
            _target_list_context(
                session,
                project_id,
                errors=[_http_form_error(exc)],
                http_values=_safe_http_form_values(submitted_values),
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
    frozen_config = dict(payload["config"])
    http_config: dict[str, Any] | None = None
    if target.adapter_type == "GENERIC_HTTP":
        header_values = frozen_config.get("headers")
        request_mapping = frozen_config.get("request_mapping")
        response_mapping = frozen_config.get("response_mapping")
        http_config = {
            "url": redact_text(str(frozen_config.get("url", ""))),
            "method": str(frozen_config.get("method", "")),
            "preset": str(frozen_config.get("preset", "")),
            "supports_idempotency": bool(
                frozen_config.get("supports_idempotency", False)
            ),
            "declared_read_only": bool(frozen_config.get("declared_read_only", False)),
            "test_environment": bool(frozen_config.get("test_environment", False)),
            "header_names": (
                sorted(str(name) for name in header_values)
                if isinstance(header_values, dict)
                else []
            ),
            "secret_header": (
                str(frozen_config.get("secret_header"))
                if payload["secret_configured"] and frozen_config.get("secret_header")
                else "Authorization"
                if payload["secret_configured"]
                else None
            ),
            "validated_host": str(frozen_config.get("validated_host", "")),
            "validated_port": frozen_config.get("validated_port"),
            "resolved_addresses_at_save": list(
                frozen_config.get("resolved_addresses_at_save", [])
            ),
            "request_mapping_json": (
                _pretty(request_mapping) if isinstance(request_mapping, dict) else "使用 preset"
            ),
            "response_mapping_json": (
                _pretty(response_mapping)
                if isinstance(response_mapping, dict)
                else "使用 preset"
            ),
        }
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
            "description": redact_text(str(frozen_config.get("description", ""))),
            "model_name": redact_text(str(frozen_config.get("model_name") or "")),
            "prompt_version": redact_text(
                str(frozen_config.get("prompt_version") or "")
            ),
            "data_version": redact_text(str(frozen_config.get("data_version") or "")),
            "release_notes": redact_text(
                str(frozen_config.get("release_notes") or "")
            ),
        },
        "http_config": http_config,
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
    reports_by_run: dict[uuid.UUID, dict[str, Any]] = {}
    baseline_runs: list[dict[str, Any]] = []
    for run in runs:
        try:
            report, document = load_report_document_by_run(session, run.id)
        except ReportAccessError:
            continue
        summary = {
            "id": str(report.id),
            "decision": document.decision,
            "confidence": document.confidence,
            "report_version": document.report_version,
            "detail_url": f"/ui/reports/{report.id}",
        }
        reports_by_run[run.id] = summary
        if run.state == "COMPLETED" and document.report_version == "0.2":
            baseline_runs.append(
                {
                    "id": str(run.id),
                    "created_at": run.created_at.isoformat(),
                    "decision": document.decision,
                    "confidence": document.confidence,
                    "report_id": str(report.id),
                }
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
                "baseline_run_id": (
                    str(run.baseline_run_id) if run.baseline_run_id else None
                ),
                "retry_of_run_id": (
                    str(run.retry_of_run_id) if run.retry_of_run_id else None
                ),
                "report": reports_by_run.get(run.id),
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
        "baseline_runs": baseline_runs,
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
    baseline_run_id: Annotated[str, Form(max_length=36)] = "",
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
            baseline_run_id=(
                uuid.UUID(baseline_run_id.strip()) if baseline_run_id.strip() else None
            ),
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


def _retryable_ui_cases(
    session: Session,
    run: EvaluationRun,
    cases: list[dict[str, Any]],
    report_summary: dict[str, Any] | None,
) -> tuple[list[dict[str, str]], str | None]:
    if (
        run.state != "COMPLETED"
        or report_summary is None
        or report_summary["report_version"] != "0.2"
    ):
        return [], None
    try:
        retryable_keys = load_retryable_case_stable_keys(session, run)
    except RunPreconditionError:
        return [], "冻结报告与 effective verdict 证据不一致，不能安全选择重试项。"
    return (
        [
            {"stable_key": str(item["stable_key"])}
            for item in cases
            if item["processing_state"] == "TERMINAL"
            and item["stable_key"] in retryable_keys
        ],
        None,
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
    report_summary: dict[str, Any] | None = None
    report_problem: str | None = None
    report_payload: dict[str, Any] | None = None
    try:
        report_row, _ = load_report_document_by_run(session, run.id)
        report_payload = load_report_payload(session, report_row.id)
        report_summary = {
            "id": report_payload["id"],
            "decision": report_payload["decision"],
            "confidence": report_payload["confidence"],
            "report_version": report_payload["report_version"],
            "created_at": report_payload["created_at"],
            "detail_url": f"/ui/reports/{report_payload['id']}",
        }
    except ReportNotFoundError:
        pass
    except ReportAccessError:
        report_problem = "已存储的报告未通过完整性或归属校验，入口已关闭。"

    comparison_summary: dict[str, Any] | None = None
    comparison_problem: str | None = None
    comparison_id = report_payload.get("comparison_id") if report_payload else None
    comparison_row = None
    if comparison_id is not None:
        comparison_row = session.get(Comparison, uuid.UUID(str(comparison_id)))
    elif run.baseline_run_id is not None:
        comparison_row = session.scalar(
            select(Comparison).where(Comparison.candidate_run_id == run.id)
        )
    if comparison_row is not None:
        try:
            comparison_payload = load_comparison_payload(session, comparison_row.id)
            comparison_summary = {
                "id": comparison_payload["id"],
                "strictly_comparable": comparison_payload["strictly_comparable"],
                "paired_case_count": comparison_payload["paired_case_count"],
                "detail_url": (
                    f"/ui/reports/{report_payload['id']}#comparison"
                    if report_payload
                    else None
                ),
            }
        except ReportAccessError:
            comparison_problem = "已存储的版本比较未通过完整性或归属校验。"

    retry_child_id = session.scalar(
        select(EvaluationRun.id).where(EvaluationRun.retry_of_run_id == run.id)
    )
    retryable_cases, retry_evidence_problem = _retryable_ui_cases(
        session,
        run,
        cases,
        report_summary,
    )
    retry_unavailable_reason: str | None = None
    if run.state != "COMPLETED":
        retry_unavailable_reason = "仅 COMPLETED Run 可创建失败项重试。"
    elif run.retry_of_run_id is not None:
        retry_unavailable_reason = "失败项重试 Run 不支持再次重试。"
    elif retry_child_id is not None:
        retry_unavailable_reason = "此 Run 已创建过一次失败项重试。"
    elif report_summary is None or report_summary["report_version"] != "0.2":
        retry_unavailable_reason = "需要 checksum 有效的 Report v0.2 才能冻结重试基线。"
    elif retry_evidence_problem is not None:
        retry_unavailable_reason = retry_evidence_problem
    elif not retryable_cases:
        retry_unavailable_reason = "没有可安全重试的失败项。"
    run_progress = _run_progress_view(run.state)
    raw_guided_selection = dict(run.frozen_snapshot).get("guided_case_selection")
    guided_scope = None
    if isinstance(raw_guided_selection, dict):
        scope_code = raw_guided_selection.get("evaluation_scope")
        golden_count = raw_guided_selection.get("golden_case_count")
        if (
            scope_code in {"SMOKE", "FULL"}
            and isinstance(golden_count, int)
            and not isinstance(golden_count, bool)
            and golden_count >= len(cases) >= 1
        ):
            guided_scope = {
                "code": scope_code,
                "label": "快速冒烟" if scope_code == "SMOKE" else "完整验收",
                "selected_case_count": len(cases),
                "golden_case_count": golden_count,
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
            "baseline_run_id": (
                str(run.baseline_run_id) if run.baseline_run_id else None
            ),
            "retry_of_run_id": (
                str(run.retry_of_run_id) if run.retry_of_run_id else None
            ),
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
        "run_progress": run_progress,
        "guided_scope": guided_scope,
        "run_progress_state_map_json": _run_progress_state_map_json(),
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
        "report": report_summary,
        "report_problem": report_problem,
        "report_pending": report_summary is None and report_problem is None,
        "comparison": comparison_summary,
        "comparison_problem": comparison_problem,
        "comparison_pending": (
            run.baseline_run_id is not None
            and comparison_summary is None
            and comparison_problem is None
        ),
        "baseline_run_url": (
            f"/ui/runs/{run.baseline_run_id}" if run.baseline_run_id else None
        ),
        "retry_source_url": (
            f"/ui/runs/{run.retry_of_run_id}" if run.retry_of_run_id else None
        ),
        "retry_child_url": (
            f"/ui/runs/{retry_child_id}" if retry_child_id else None
        ),
        "retryable_cases": retryable_cases,
        "retry_allowed": retry_unavailable_reason is None,
        "retry_unavailable_reason": retry_unavailable_reason,
        "retry_url": f"/v1/runs/{run.id}/retry",
        "retry_idempotency_key": _command_key("run-retry"),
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


def _report_action_context(
    payload: dict[str, Any],
    *,
    cases: list[dict[str, Any]],
    human_reviews: list[dict[str, Any]],
) -> dict[str, Any]:
    """Project checksum-validated report facts into a deterministic action view."""

    decision = str(payload["decision"])
    confidence = str(payload["confidence"])
    scope = dict(payload["scope"])
    metrics = dict(payload["metrics"])
    risk_summary = dict(payload["risk_summary"])
    calibration = dict(payload["judge_calibration"])
    version_snapshot = dict(payload.get("version_snapshot") or {})
    evaluation_scope = version_snapshot.get("evaluation_scope")
    selected_case_count = version_snapshot.get("selected_case_count")
    golden_case_count = version_snapshot.get("golden_case_count")

    detail_by_stable_key = {
        str(case["stable_key"]): str(case["detail_url"])
        for case in cases
        if case.get("stable_key") and case.get("detail_url")
    }
    representative_failures: list[dict[str, Any]] = []
    for failure in list(risk_summary.get("representative_failures") or [])[:3]:
        stable_key = str(failure["stable_key"])
        frozen_reason = str(failure["reason"])
        reason_code, separator, symptom = frozen_reason.partition(":")
        normalized_code = reason_code.strip() if separator else ""
        evidence = symptom.strip() if separator and symptom.strip() else frozen_reason
        representative_failures.append(
            {
                "stable_key": stable_key,
                "outcome": str(failure["outcome"]),
                "severity": str(failure["severity"]),
                "problem": _DIAGNOSIS_REASON_ZH.get(
                    normalized_code,
                    normalized_code or "冻结报告记录的问题",
                ),
                "evidence": evidence,
                "owner": _DIAGNOSIS_OWNER_ZH.get(
                    str(failure["owner"]),
                    str(failure["owner"]),
                ),
                "recommendations": [
                    str(item) for item in failure.get("recommendations") or []
                ],
                "detail_url": detail_by_stable_key.get(stable_key),
            }
        )

    reviewed_execution_ids = {
        str(review["case_execution_id"])
        for review in human_reviews
        if review.get("case_execution_id")
    }
    case_by_stable_key = {
        str(case["stable_key"]): case
        for case in cases
        if case.get("stable_key") and case.get("id") and case.get("detail_url")
    }
    ordered_candidates: list[dict[str, Any]] = []
    seen_execution_ids: set[str] = set()
    priority_keys = [item["stable_key"] for item in representative_failures]
    priority_keys.extend(
        str(case["stable_key"])
        for case in cases
        if case.get("stable_key") and case.get("outcome") != "PASS"
    )
    priority_keys.extend(
        str(case["stable_key"])
        for case in cases
        if case.get("stable_key")
    )
    for stable_key in priority_keys:
        case = case_by_stable_key.get(stable_key)
        if case is None:
            continue
        execution_id = str(case["id"])
        if execution_id in seen_execution_ids:
            continue
        seen_execution_ids.add(execution_id)
        ordered_candidates.append(case)
    next_case = next(
        (
            case
            for case in ordered_candidates
            if str(case["id"]) not in reviewed_execution_ids
        ),
        ordered_candidates[0] if ordered_candidates else None,
    )

    gate_reason_items = [
        {
            "code": str(reason),
            "label": _GATE_REASON_ZH.get(
                str(reason),
                f"Gate 记录了未本地化的原因：{reason}",
            ),
        }
        for reason in payload["gate_reasons"]
    ]
    calibration_status = str(calibration.get("status") or "NOT_MEASURED")
    limitation_items = [
        (
            "范围限制：结论只覆盖待测版本 "
            f"{scope['target_version']}、测试集 {scope['golden_set_version']} "
            "和本报告列出的实际 Case。"
        )
    ]
    if evaluation_scope == "SMOKE":
        limitation_items.append(
            "范围限制：这是单 Case 快速冒烟，只证明接入与该 Case 的评测链路；不能替代整套 Golden 验收。"
        )
    if scope["invalid_cases"]:
        limitation_items.append(
            f"数据限制：{scope['invalid_cases']} 个无效 Case 不属于有效评测范围。"
        )
    if scope["inconclusive_cases"]:
        limitation_items.append(
            f"证据限制：{scope['inconclusive_cases']} 个 Case 无法确定，需要人工复核。"
        )
    if calibration_status != "SUFFICIENT":
        limitation_items.append(
            f"Judge 限制：{_JUDGE_STATUS_ZH.get(calibration_status, calibration_status)}。"
        )
    frozen_limitations = list(payload.get("limitations") or [])
    if frozen_limitations:
        limitation_items.append(
            f"冻结报告另记录 {len(frozen_limitations)} 条详细限制，可展开核对原文。"
        )
    decision_view = dict(_REPORT_DECISION_VIEW[decision])
    if evaluation_scope == "SMOKE":
        decision_view = {
            **decision_view,
            "label": {
                "GO": "冒烟通过",
                "NO_GO": "冒烟未通过",
                "NEEDS_REVIEW": "冒烟需复核",
            }[decision],
            "summary": (
                f"{decision_view['summary']} 该结论只适用于本次单 Case 冒烟范围。"
            ),
            "action": (
                "接入链路已跑通；下一步运行整套 Golden 完成正式验收。"
                if decision == "GO"
                else decision_view["action"]
            ),
        }
    return {
        "decision_view": {
            "code": decision,
            **decision_view,
        },
        "confidence_view": {
            "code": confidence,
            **_REPORT_CONFIDENCE_VIEW[confidence],
            "judge_status": calibration_status,
            "judge_status_label": _JUDGE_STATUS_ZH.get(
                calibration_status,
                calibration_status,
            ),
            "labelled_cases": calibration.get("labelled_cases", 0),
        },
        "actual_scope": {
            "target_version": scope["target_version"],
            "golden_set_version": scope["golden_set_version"],
            "total_cases": metrics["total_cases"],
            "valid_cases": scope["valid_cases"],
            "invalid_cases": scope["invalid_cases"],
            "inconclusive_cases": scope["inconclusive_cases"],
            "passed_cases": metrics["passed_cases"],
            "failed_cases": metrics["failed_cases"],
            "evaluation_scope": evaluation_scope,
            "evaluation_scope_label": (
                "快速冒烟" if evaluation_scope == "SMOKE" else
                "完整验收" if evaluation_scope == "FULL" else
                "自定义范围"
            ),
            "selected_case_count": selected_case_count,
            "golden_case_count": golden_case_count,
        },
        "gate_reason_items": gate_reason_items,
        "limitation_items": limitation_items,
        "representative_failures": representative_failures,
        "next_review_case": (
            {
                "stable_key": str(next_case["stable_key"]),
                "detail_url": str(next_case["detail_url"]),
                "already_reviewed": str(next_case["id"]) in reviewed_execution_ids,
            }
            if next_case is not None
            else None
        ),
        "is_guided_smoke": evaluation_scope == "SMOKE",
    }


def _report_detail_context(session: Session, report_id: uuid.UUID) -> dict[str, Any]:
    payload = load_report_payload(session, report_id)
    report_row = session.get(Report, report_id)
    run = session.get(EvaluationRun, uuid.UUID(str(payload["run_id"])))
    project = session.get(Project, run.project_id) if run is not None else None
    if report_row is None or run is None or project is None:
        raise ReportContractError("report ownership data is incomplete")
    raw_quick_experience = dict(run.frozen_snapshot).get(
        "bundled_demo_experience"
    )
    quick_experience = None
    if raw_quick_experience is not None:
        try:
            quick_experience = BundledDemoExperience.model_validate(
                raw_quick_experience
            )
        except PydanticValidationError as exc:
            raise ReportContractError(
                "quick Demo experience provenance is invalid"
            ) from exc

    cases = load_run_cases(session, run.id)["cases"]
    failed_cases = [
        {
            "id": item["id"],
            "stable_key": item["stable_key"],
            "outcome": item["outcome"] or "UNKNOWN",
            "delivery_status": item["delivery_status"],
            "error_code": item["error_code"],
            "error_detail": (
                redact_text(item["error_detail"][:2_000])
                if isinstance(item["error_detail"], str)
                else None
            ),
            "detail_url": f"/ui/case-executions/{item['id']}",
        }
        for item in cases
        if item["outcome"] != "PASS"
    ]

    review_rows = list(
        session.execute(
            select(HumanReview, TestCase.stable_key)
            .join(CaseExecution, CaseExecution.id == HumanReview.case_execution_id)
            .join(TestCase, TestCase.id == CaseExecution.test_case_id)
            .where(CaseExecution.run_id == run.id)
            .order_by(HumanReview.reviewed_at, HumanReview.created_at, HumanReview.id)
        )
    )
    human_reviews = [
        {
            "id": str(review.id),
            "case_execution_id": str(review.case_execution_id),
            "stable_key": stable_key,
            "automatic_source": review.automatic_source,
            "original_verdict": review.original_verdict,
            "decision": review.decision,
            "operator_id": redact_text(review.operator_id),
            "reason": redact_text(review.reason[:2_000]),
            "review_round": review.review_round,
            "reviewed_at": review.reviewed_at.isoformat(),
            "detail_url": f"/ui/case-executions/{review.case_execution_id}",
        }
        for review, stable_key in review_rows
    ]
    report_action_context = _report_action_context(
        payload,
        cases=failed_cases,
        human_reviews=human_reviews,
    )

    comparison: dict[str, Any] | None = None
    comparison_problem: str | None = None
    if payload["comparison_id"] is not None:
        try:
            comparison = load_comparison_payload(
                session,
                uuid.UUID(str(payload["comparison_id"])),
            )
        except ReportAccessError:
            comparison_problem = "版本比较未通过完整性或归属校验，详情已隐藏。"

    now = datetime.now(UTC)
    share_rows = list(
        session.scalars(
            select(ReportShare)
            .where(ReportShare.report_id == report_row.id)
            .order_by(ReportShare.created_at.desc())
        )
    )
    share_problem = any(row.workspace_id != report_row.workspace_id for row in share_rows)
    shares: list[dict[str, Any]] = []
    for row in share_rows:
        if row.workspace_id != report_row.workspace_id:
            continue
        if row.revoked_at is not None:
            share_state = "REVOKED"
        elif row.expires_at <= now:
            share_state = "EXPIRED"
        else:
            share_state = "ACTIVE"
        shares.append(
            {
                "id": str(row.id),
                "state": share_state,
                "created_at": row.created_at.isoformat(),
                "expires_at": row.expires_at.isoformat(),
                "revoked_at": row.revoked_at.isoformat() if row.revoked_at else None,
                "access_count": row.access_count,
                "revoke_url": f"/v1/report-shares/{row.id}/revoke",
                "revoke_idempotency_key": _command_key("report-share-revoke"),
            }
        )

    settings = get_settings()
    configured_ttl = settings.share_link_ttl_hours
    share_ttl_valid = isinstance(configured_ttl, int) and 1 <= configured_ttl <= 8_760
    return {
        "project_id": str(project.id),
        "project_name": project.name,
        "runs_url": f"/ui/projects/{project.id}/runs",
        "run_url": f"/ui/runs/{run.id}",
        "report": payload,
        "is_quick_demo_experience": quick_experience is not None,
        "quick_demo_receipt_sha256": (
            quick_experience.source_publication_manifest_sha256
            if quick_experience is not None
            else None
        ),
        "failed_cases": failed_cases,
        "human_reviews": human_reviews,
        **report_action_context,
        "full_evaluation_url": (
            f"/ui/projects/{project.id}/quick-connect?evaluation_scope=full"
            f"&golden_set_version_id={run.golden_set_version_id}"
            if report_action_context["is_guided_smoke"]
            else None
        ),
        "regression_evaluation_url": (
            f"/ui/projects/{project.id}/quick-connect?"
            f"evaluation_scope={report_action_context['actual_scope']['evaluation_scope'].lower()}"
            f"&baseline_run_id={run.id}"
            if report_action_context["actual_scope"]["evaluation_scope"]
            in {"SMOKE", "FULL"}
            else None
        ),
        "comparison": comparison,
        "comparison_problem": comparison_problem,
        "baseline_run_id": str(run.baseline_run_id) if run.baseline_run_id else None,
        "baseline_run_url": (
            f"/ui/runs/{run.baseline_run_id}" if run.baseline_run_id else None
        ),
        "shares": shares,
        "share_problem": share_problem,
        "share_create_url": f"/v1/reports/{report_row.id}/shares",
        "share_idempotency_key": _command_key("report-share"),
        "share_ttl_hours": configured_ttl if share_ttl_valid else None,
        "share_ttl_valid": share_ttl_valid,
        "downloads": [
            {
                "format": download_format,
                "url": f"/v1/reports/{report_row.id}/download?format={download_format}",
            }
            for download_format in payload["available_formats"]
        ],
        "metrics_json": _pretty(payload["metrics"]),
        "risk_summary_json": _pretty(payload["risk_summary"]),
        "scope_json": _pretty(payload["scope"]),
        "paired_changes_json": _pretty(payload["paired_changes"]),
        "judge_calibration_json": _pretty(payload["judge_calibration"]),
        "version_snapshot_json": _pretty(payload.get("version_snapshot")),
        "baseline_version_snapshot_json": _pretty(
            payload.get("baseline_version_snapshot")
        ),
        "resource_statistics_json": _pretty(payload.get("resource_statistics")),
        "methodology_json": _pretty(payload["methodology"]),
        "report_payload_json": _pretty(payload),
        "comparison_raw_pairs_json": (
            _pretty(comparison["raw_pair_counts"]) if comparison else ""
        ),
        "comparison_categories_json": (
            _pretty(comparison["categories"]) if comparison else ""
        ),
        "comparison_statistics_json": (
            _pretty(comparison["statistics"]) if comparison else ""
        ),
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


@router.get("/ui/reports/{report_id}", response_class=HTMLResponse)
def report_detail_page(
    report_id: uuid.UUID,
    request: Request,
    session: Session = Depends(get_db),
) -> HTMLResponse:
    try:
        context = _report_detail_context(session, report_id)
    except ReportNotFoundError as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=str(exc),
            headers=_INTERNAL_REPORT_HEADERS,
        ) from exc
    except ReportContractError as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="stored report data failed contract validation",
            headers=_INTERNAL_REPORT_HEADERS,
        ) from exc
    return _render_internal_report(request, context)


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
        "report_frozen": bool(run and "day5_aggregation" in dict(run.summary)),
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
