from __future__ import annotations

import hashlib
import uuid
from dataclasses import dataclass
from hmac import compare_digest
from typing import Literal, Mapping, Self
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, Field, model_validator
from sqlalchemy import select
from sqlalchemy.orm import Session

from agentproof.adapters.targets.generic_http import GenericHttpConfig
from agentproof.api.schemas.runs import GatePolicyInput, RunCreate, RunLimits
from agentproof.application.create_run import (
    InternalRunCaseSelection,
    RunPreconditionError,
    create_run,
)
from agentproof.application.report_access import (
    ReportAccessError,
    load_report_document_by_run,
)
from agentproof.config import Settings
from agentproof.domain.checksums import canonical_sha256
from agentproof.domain.enums import (
    EvaluationRunState,
    GoldenSetState,
    GuidedHttpRunStatus,
    JobState,
    TargetVersionState,
)
from agentproof.domain.errors import InvalidStateTransition
from agentproof.domain.gate_policy import GatePolicy
from agentproof.domain.state_machines import transition_guided_http_run
from agentproof.infrastructure.audit import append_audit
from agentproof.infrastructure.db.models import (
    EvaluationRun,
    GoldenSetVersion,
    Job,
    Project,
    SpecVersion,
    Target,
    TargetVersion,
    TestCase,
)
from agentproof.services.reporting import ReportDocument
from agentproof.services.traces import redact_text


GUIDED_HTTP_RUN_INTENT_KEY = "guided_http_run_intent"
GUIDED_HTTP_RUN_RESULT_KEY = "guided_run_result"
GUIDED_HTTP_RUN_JOB_KIND = "execute_case"
GUIDED_HTTP_RUN_OPERATION = "launch_guided_run"
GUIDED_HTTP_RUN_IDEMPOTENCY_ROUTE = "INTERNAL launch_guided_http_run"
GUIDED_HTTP_RUN_ACTOR_ID = "guided-http-run-launcher"
_GUIDED_HTTP_DRY_RUN_STAGE_VERSION = "target-dry-run-day3-v1"
_GUIDED_HTTP_RETRY_TERMINAL_JOB_STATES = frozenset(
    {JobState.SUCCEEDED.value, JobState.DEAD.value}
)


class GuidedHttpRunError(ValueError):
    """A safe, deterministic blocker for the guided HTTP launch workflow."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


class _FrozenGuidedModel(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class GuidedRunLimits(_FrozenGuidedModel):
    max_cases: int = Field(default=50, ge=1, le=50)
    # P0 does not yet enforce concurrent dispatch. Do not expose an unmeasured
    # concurrency setting through the guided path.
    max_concurrency: Literal[1] = 1
    case_timeout_ms: int = Field(default=20_000, ge=100, le=300_000)
    budget_units: int = Field(default=200_000, ge=1)
    # Generic HTTP Agents commonly implement the Canonical token fields while
    # omitting provider-specific cost accounting.  Freeze that measurable unit
    # by default for the guided path.
    budget_metric: Literal["cost_units", "total_tokens"] = "total_tokens"


class GuidedHttpRunIntent(_FrozenGuidedModel):
    """Internal-only, checksum-bound authorization for post-Dry-Run launch."""

    schema_version: Literal["agentproof.guided-http-run-intent.v1"] = (
        "agentproof.guided-http-run-intent.v1"
    )
    operation_id: uuid.UUID
    project_id: uuid.UUID
    golden_set_version_id: uuid.UUID
    target_version_id: uuid.UUID
    golden_set_checksum: str = Field(pattern=r"^[0-9a-f]{64}$")
    target_endpoint_fingerprint: str = Field(pattern=r"^[0-9a-f]{64}$")
    baseline_run_id: uuid.UUID | None = None
    evaluation_scope: Literal["SMOKE", "FULL"]
    selected_case_ids: tuple[uuid.UUID, ...]
    limits: GuidedRunLimits
    gate_policy: GatePolicy
    enable_judge: bool = True

    @model_validator(mode="after")
    def validate_case_selection(self) -> Self:
        selected_count = len(self.selected_case_ids)
        if selected_count == 0:
            raise ValueError("guided HTTP Run Case selection cannot be empty")
        if len(set(self.selected_case_ids)) != selected_count:
            raise ValueError("guided HTTP Run selected Case IDs must be unique")
        if self.limits.max_cases != selected_count:
            raise ValueError(
                "guided HTTP Run max_cases must equal selected Case count"
            )
        if self.evaluation_scope == "SMOKE" and selected_count != 1:
            raise ValueError("guided HTTP SMOKE Run requires exactly one Case")
        return self


class GuidedHttpRunReceipt(_FrozenGuidedModel):
    """Immutable receipt frozen into TargetVersion.last_validation."""

    schema_version: Literal["agentproof.guided-http-run-receipt.v1"] = (
        "agentproof.guided-http-run-receipt.v1"
    )
    operation_id: uuid.UUID
    project_id: uuid.UUID
    golden_set_version_id: uuid.UUID
    target_version_id: uuid.UUID
    baseline_run_id: uuid.UUID | None = None
    intent_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    status: Literal[
        GuidedHttpRunStatus.VALIDATING,
        GuidedHttpRunStatus.QUEUED,
        GuidedHttpRunStatus.FAILED,
    ]
    launch_job_id: uuid.UUID | None = None
    error_code: str | None = Field(
        default=None,
        min_length=1,
        max_length=100,
        pattern=r"^[A-Z0-9_]+$",
    )

    @model_validator(mode="after")
    def validate_status_fields(self) -> Self:
        if self.status is GuidedHttpRunStatus.VALIDATING:
            valid = self.launch_job_id is None and self.error_code is None
        elif self.status is GuidedHttpRunStatus.QUEUED:
            valid = self.launch_job_id is not None and self.error_code is None
        else:
            valid = self.launch_job_id is None and self.error_code is not None
        if not valid:
            raise ValueError("guided HTTP Run receipt fields do not match status")
        return self


class GuidedHttpRunLaunchResult(_FrozenGuidedModel):
    """Mutable orchestration result stored only on the non-versioned launch Job."""

    schema_version: Literal["agentproof.guided-http-run-result.v1"] = (
        "agentproof.guided-http-run-result.v1"
    )
    operation_id: uuid.UUID
    project_id: uuid.UUID
    golden_set_version_id: uuid.UUID
    target_version_id: uuid.UUID
    baseline_run_id: uuid.UUID | None = None
    intent_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    status: Literal[
        GuidedHttpRunStatus.QUEUED,
        GuidedHttpRunStatus.RUN_CREATED,
        GuidedHttpRunStatus.FAILED,
    ]
    run_id: uuid.UUID | None = None
    error_code: str | None = Field(
        default=None,
        min_length=1,
        max_length=100,
        pattern=r"^[A-Z0-9_]+$",
    )

    @model_validator(mode="after")
    def validate_status_fields(self) -> Self:
        if self.status is GuidedHttpRunStatus.QUEUED:
            valid = self.run_id is None and self.error_code is None
        elif self.status is GuidedHttpRunStatus.RUN_CREATED:
            valid = self.run_id is not None and self.error_code is None
        else:
            valid = self.run_id is None and self.error_code is not None
        if not valid:
            raise ValueError("guided HTTP Run launch result fields do not match status")
        return self


class GuidedHttpRunProgress(_FrozenGuidedModel):
    operation_id: uuid.UUID
    project_id: uuid.UUID
    golden_set_version_id: uuid.UUID
    target_version_id: uuid.UUID
    baseline_run_id: uuid.UUID | None = None
    status: GuidedHttpRunStatus
    launch_job_id: uuid.UUID | None = None
    launch_job_state: JobState | None = None
    run_id: uuid.UUID | None = None
    error_code: str | None = None

    @model_validator(mode="after")
    def validate_status_fields(self) -> Self:
        if self.status is GuidedHttpRunStatus.VALIDATING:
            valid = (
                self.launch_job_id is None
                and self.launch_job_state is None
                and self.run_id is None
                and self.error_code is None
            )
        elif self.status is GuidedHttpRunStatus.QUEUED:
            valid = (
                self.launch_job_id is not None
                and self.launch_job_state
                in {JobState.READY, JobState.LEASED, JobState.RETRY_WAIT}
                and self.run_id is None
                and self.error_code is None
            )
        elif self.status is GuidedHttpRunStatus.RUN_CREATED:
            valid = (
                self.launch_job_id is not None
                and self.launch_job_state is JobState.SUCCEEDED
                and self.run_id is not None
                and self.error_code is None
            )
        else:
            valid = (
                self.run_id is None
                and self.error_code is not None
                and (
                    (
                        self.launch_job_id is None
                        and self.launch_job_state is None
                    )
                    or (
                        self.launch_job_id is not None
                        and self.launch_job_state
                        in {JobState.SUCCEEDED, JobState.DEAD}
                    )
                )
            )
        if not valid:
            raise ValueError("guided HTTP Run progress fields do not match status")
        return self


class GuidedHttpRetrySafeTargetFields(_FrozenGuidedModel):
    """Credential-free fields that a retry form may safely prefill.

    This is an allowlist rather than a redacted Target config.  In particular,
    headers, secret references, the secret header name, idempotency assertions,
    and every safety/authorization confirmation are intentionally absent from
    the schema, so callers cannot accidentally serialize them into HTML.
    """

    target_name: str | None = Field(default=None, max_length=200)
    version_name: str | None = Field(default=None, max_length=120)
    endpoint_url: str | None = Field(default=None, max_length=2_000)
    preset: Literal[
        "generic_answer",
        "openai_chat",
        "agentproof_canonical",
    ]
    description: str | None = Field(default=None, max_length=2_000)
    model_name: str | None = Field(default=None, max_length=200)
    prompt_version: str | None = Field(default=None, max_length=200)
    build_sha: str | None = Field(
        default=None,
        min_length=7,
        max_length=64,
        pattern=r"^[0-9a-f]{7,64}$",
    )
    data_version: str | None = Field(default=None, max_length=200)
    release_notes: str | None = Field(default=None, max_length=4_000)
    request_mapping: dict[str, str] | None = Field(default=None, max_length=20)
    response_mapping: dict[str, str] | None = Field(default=None, max_length=20)


class GuidedHttpRetryContext(_FrozenGuidedModel):
    """Verified FAILED orchestration context suitable for a new version.

    The source intent is safe orchestration metadata and remains checksum-bound
    to the failed Job.  ``LEGACY_UNBOUND`` is deliberately explicit: v1 intents
    without a report-backed baseline froze the user-visible evaluation knobs,
    but did not freeze a complete Judge/runtime harness identity.
    """

    source_target_id: uuid.UUID
    source_target_version_id: uuid.UUID
    source_job_id: uuid.UUID
    dry_run_case_id: uuid.UUID
    failure_stage: Literal["DRY_RUN", "LAUNCH"]
    error_code: str = Field(
        min_length=1,
        max_length=100,
        pattern=r"^[A-Z0-9_]+$",
    )
    intent: GuidedHttpRunIntent
    intent_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    harness_binding: Literal["BASELINE_REPORT_BOUND", "LEGACY_UNBOUND"]
    safe_target_fields: GuidedHttpRetrySafeTargetFields

    @model_validator(mode="after")
    def validate_source_binding(self) -> Self:
        if self.intent.target_version_id != self.source_target_version_id:
            raise ValueError("retry intent does not belong to its source TargetVersion")
        if self.dry_run_case_id not in self.intent.selected_case_ids:
            raise ValueError("retry Dry Run Case is outside the frozen intent scope")
        if not compare_digest(
            self.intent_sha256,
            guided_http_run_intent_sha256(self.intent),
        ):
            raise ValueError("retry intent checksum does not match its source Job")
        expected_binding = (
            "BASELINE_REPORT_BOUND"
            if self.intent.baseline_run_id is not None
            else "LEGACY_UNBOUND"
        )
        if self.harness_binding != expected_binding:
            raise ValueError("retry harness binding does not match baseline scope")
        return self


@dataclass(frozen=True, slots=True)
class GuidedHttpRunDependencies:
    project: Project
    golden: GoldenSetVersion
    target: Target
    target_version: TargetVersion
    spec: SpecVersion
    golden_case_count: int


@dataclass(frozen=True, slots=True)
class GuidedHttpBaseline:
    """Checksum-verified baseline context for the one-click regression path."""

    run: EvaluationRun
    report_checksum: str
    evaluation_scope: Literal["SMOKE", "FULL"]
    selected_case_ids: tuple[uuid.UUID, ...]
    selected_case_stable_keys: tuple[str, ...]
    golden_case_count: int
    limits: GuidedRunLimits
    gate_policy: GatePolicy
    enable_judge: bool


def _error(code: str, message: str) -> GuidedHttpRunError:
    return GuidedHttpRunError(code, message)


def _transition_status(
    current: GuidedHttpRunStatus,
    target: GuidedHttpRunStatus,
) -> GuidedHttpRunStatus:
    try:
        return transition_guided_http_run(current, target)
    except InvalidStateTransition as exc:
        raise _error(
            "GUIDED_RUN_RECEIPT_TRANSITION_INVALID",
            "guided HTTP Run orchestration transition is invalid",
        ) from exc


def guided_http_run_intent_sha256(intent: GuidedHttpRunIntent) -> str:
    return canonical_sha256(intent.model_dump(mode="json"))


def validating_guided_http_run_receipt(
    intent: GuidedHttpRunIntent,
) -> GuidedHttpRunReceipt:
    return GuidedHttpRunReceipt(
        operation_id=intent.operation_id,
        project_id=intent.project_id,
        golden_set_version_id=intent.golden_set_version_id,
        target_version_id=intent.target_version_id,
        baseline_run_id=intent.baseline_run_id,
        intent_sha256=guided_http_run_intent_sha256(intent),
        status=GuidedHttpRunStatus.VALIDATING,
    )


def queued_guided_http_run_receipt(
    intent: GuidedHttpRunIntent,
    *,
    launch_job_id: uuid.UUID,
) -> GuidedHttpRunReceipt:
    return GuidedHttpRunReceipt(
        operation_id=intent.operation_id,
        project_id=intent.project_id,
        golden_set_version_id=intent.golden_set_version_id,
        target_version_id=intent.target_version_id,
        baseline_run_id=intent.baseline_run_id,
        intent_sha256=guided_http_run_intent_sha256(intent),
        status=_transition_status(
            GuidedHttpRunStatus.VALIDATING,
            GuidedHttpRunStatus.QUEUED,
        ),
        launch_job_id=launch_job_id,
    )


def failed_guided_http_run_receipt(
    intent: GuidedHttpRunIntent,
    *,
    error_code: str,
) -> GuidedHttpRunReceipt:
    return GuidedHttpRunReceipt(
        operation_id=intent.operation_id,
        project_id=intent.project_id,
        golden_set_version_id=intent.golden_set_version_id,
        target_version_id=intent.target_version_id,
        baseline_run_id=intent.baseline_run_id,
        intent_sha256=guided_http_run_intent_sha256(intent),
        status=_transition_status(
            GuidedHttpRunStatus.VALIDATING,
            GuidedHttpRunStatus.FAILED,
        ),
        error_code=error_code,
    )


def queued_guided_http_run_result(
    intent: GuidedHttpRunIntent,
) -> GuidedHttpRunLaunchResult:
    return GuidedHttpRunLaunchResult(
        operation_id=intent.operation_id,
        project_id=intent.project_id,
        golden_set_version_id=intent.golden_set_version_id,
        target_version_id=intent.target_version_id,
        baseline_run_id=intent.baseline_run_id,
        intent_sha256=guided_http_run_intent_sha256(intent),
        status=GuidedHttpRunStatus.QUEUED,
    )


def completed_guided_http_run_result(
    intent: GuidedHttpRunIntent,
    *,
    run_id: uuid.UUID,
) -> GuidedHttpRunLaunchResult:
    return GuidedHttpRunLaunchResult(
        operation_id=intent.operation_id,
        project_id=intent.project_id,
        golden_set_version_id=intent.golden_set_version_id,
        target_version_id=intent.target_version_id,
        baseline_run_id=intent.baseline_run_id,
        intent_sha256=guided_http_run_intent_sha256(intent),
        status=_transition_status(
            GuidedHttpRunStatus.QUEUED,
            GuidedHttpRunStatus.RUN_CREATED,
        ),
        run_id=run_id,
    )


def failed_guided_http_run_result(
    intent: GuidedHttpRunIntent,
    *,
    error_code: str,
) -> GuidedHttpRunLaunchResult:
    return GuidedHttpRunLaunchResult(
        operation_id=intent.operation_id,
        project_id=intent.project_id,
        golden_set_version_id=intent.golden_set_version_id,
        target_version_id=intent.target_version_id,
        baseline_run_id=intent.baseline_run_id,
        intent_sha256=guided_http_run_intent_sha256(intent),
        status=_transition_status(
            GuidedHttpRunStatus.QUEUED,
            GuidedHttpRunStatus.FAILED,
        ),
        error_code=error_code,
    )


def load_guided_http_run_result(job: Job) -> GuidedHttpRunLaunchResult:
    try:
        return GuidedHttpRunLaunchResult.model_validate(
            dict(job.payload_json).get(GUIDED_HTTP_RUN_RESULT_KEY)
        )
    except ValueError as exc:
        raise _error(
            "GUIDED_RUN_RESULT_INVALID",
            "guided HTTP Run launch result is missing or invalid",
        ) from exc


def set_guided_http_run_result(
    job: Job,
    result: GuidedHttpRunLaunchResult,
) -> None:
    current = load_guided_http_run_result(job)
    if (
        current.operation_id != result.operation_id
        or current.project_id != result.project_id
        or current.golden_set_version_id != result.golden_set_version_id
        or current.target_version_id != result.target_version_id
        or current.baseline_run_id != result.baseline_run_id
        or not compare_digest(current.intent_sha256, result.intent_sha256)
    ):
        raise _error(
            "GUIDED_RUN_RESULT_MISMATCH",
            "guided HTTP Run result does not match its frozen launch Job",
        )
    if current == result:
        return
    _transition_status(current.status, result.status)
    job.payload_json = {
        **dict(job.payload_json),
        GUIDED_HTTP_RUN_RESULT_KEY: result.model_dump(mode="json"),
    }


def load_guided_http_run_progress(
    session: Session,
    target_version: TargetVersion,
) -> GuidedHttpRunProgress:
    """Resolve guided progress without mutating the frozen TargetVersion."""

    receipt = _load_receipt(target_version)
    if receipt.target_version_id != target_version.id:
        raise _error(
            "GUIDED_RUN_RECEIPT_MISMATCH",
            "guided HTTP Run receipt does not belong to this TargetVersion",
        )
    if receipt.status is not GuidedHttpRunStatus.QUEUED:
        return GuidedHttpRunProgress(
            operation_id=receipt.operation_id,
            project_id=receipt.project_id,
            golden_set_version_id=receipt.golden_set_version_id,
            target_version_id=receipt.target_version_id,
            baseline_run_id=receipt.baseline_run_id,
            status=receipt.status,
            error_code=receipt.error_code,
        )
    launch_job = session.get(Job, receipt.launch_job_id)
    if launch_job is None:
        raise _error(
            "GUIDED_RUN_LAUNCH_JOB_MISSING",
            "guided HTTP Run launch Job is missing",
        )
    payload = dict(launch_job.payload_json)
    try:
        intent = GuidedHttpRunIntent.model_validate(
            payload.get(GUIDED_HTTP_RUN_INTENT_KEY)
        )
    except ValueError as exc:
        raise _error(
            "GUIDED_RUN_LAUNCH_JOB_INVALID",
            "guided HTTP Run launch Job intent is invalid",
        ) from exc
    if (
        launch_job.kind != GUIDED_HTTP_RUN_JOB_KIND
        or payload.get("operation") != GUIDED_HTTP_RUN_OPERATION
        or not isinstance(payload.get("intent_sha256"), str)
        or not compare_digest(
            payload["intent_sha256"],
            receipt.intent_sha256,
        )
        or intent.operation_id != receipt.operation_id
        or intent.project_id != receipt.project_id
        or intent.golden_set_version_id != receipt.golden_set_version_id
        or intent.target_version_id != receipt.target_version_id
        or intent.baseline_run_id != receipt.baseline_run_id
        or not compare_digest(
            guided_http_run_intent_sha256(intent),
            receipt.intent_sha256,
        )
    ):
        raise _error(
            "GUIDED_RUN_LAUNCH_JOB_MISMATCH",
            "guided HTTP Run launch Job does not match the frozen receipt",
        )
    project = session.get(Project, receipt.project_id)
    if project is None or launch_job.workspace_id != project.workspace_id:
        raise _error(
            "GUIDED_RUN_LAUNCH_JOB_WORKSPACE_MISMATCH",
            "guided HTTP Run launch Job workspace does not match project",
        )
    result = load_guided_http_run_result(launch_job)
    if (
        result.operation_id != receipt.operation_id
        or result.project_id != receipt.project_id
        or result.golden_set_version_id != receipt.golden_set_version_id
        or result.target_version_id != receipt.target_version_id
        or result.baseline_run_id != receipt.baseline_run_id
        or not compare_digest(result.intent_sha256, receipt.intent_sha256)
    ):
        raise _error(
            "GUIDED_RUN_RESULT_MISMATCH",
            "guided HTTP Run result does not match the frozen receipt",
        )
    try:
        job_state = JobState(launch_job.state)
    except ValueError as exc:
        raise _error(
            "GUIDED_RUN_LAUNCH_JOB_STATE_INVALID",
            "guided HTTP Run launch Job state is invalid",
        ) from exc
    if result.status is GuidedHttpRunStatus.QUEUED:
        allowed_states = {
            JobState.READY,
            JobState.LEASED,
            JobState.RETRY_WAIT,
        }
    elif result.status is GuidedHttpRunStatus.RUN_CREATED:
        allowed_states = {JobState.SUCCEEDED}
    else:
        allowed_states = {JobState.SUCCEEDED, JobState.DEAD}
    if job_state not in allowed_states:
        raise _error(
            "GUIDED_RUN_JOB_RESULT_STATE_MISMATCH",
            "guided HTTP Run Job state does not match its typed result",
        )
    if result.status is GuidedHttpRunStatus.RUN_CREATED:
        run = session.get(EvaluationRun, result.run_id)
        if (
            run is None
            or run.project_id != receipt.project_id
            or run.golden_set_version_id != receipt.golden_set_version_id
            or run.target_version_id != receipt.target_version_id
            or run.mode != "LIVE_HTTP"
        ):
            raise _error(
                "GUIDED_RUN_RESULT_RUN_MISSING",
                "guided HTTP Run result references an invalid Run",
            )
    return GuidedHttpRunProgress(
        operation_id=receipt.operation_id,
        project_id=receipt.project_id,
        golden_set_version_id=receipt.golden_set_version_id,
        target_version_id=receipt.target_version_id,
        baseline_run_id=receipt.baseline_run_id,
        status=result.status,
        launch_job_id=launch_job.id,
        launch_job_state=job_state,
        run_id=result.run_id,
        error_code=result.error_code,
    )


def _load_receipt(target_version: TargetVersion) -> GuidedHttpRunReceipt:
    try:
        return GuidedHttpRunReceipt.model_validate(
            dict(target_version.last_validation).get("guided_run")
        )
    except ValueError as exc:
        raise _error(
            "GUIDED_RUN_RECEIPT_INVALID",
            "guided HTTP Run receipt is missing or invalid",
        ) from exc


def load_guided_http_baseline(
    session: Session,
    *,
    project_id: uuid.UUID,
    baseline_run_id: uuid.UUID,
    expected_golden_set_version_id: uuid.UUID | None = None,
) -> GuidedHttpBaseline:
    """Load a report-backed, typed guided baseline without copying Target data.

    The returned fields are safe orchestration metadata only.  Endpoint config,
    headers and secret references are deliberately neither returned nor used to
    seed the candidate form.
    """

    baseline = session.get(EvaluationRun, baseline_run_id)
    if baseline is None or baseline.project_id != project_id:
        raise _error(
            "GUIDED_BASELINE_SCOPE_INVALID",
            "回归基线不存在或不属于当前项目。",
        )
    if baseline.state != EvaluationRunState.COMPLETED.value:
        raise _error(
            "GUIDED_BASELINE_NOT_COMPLETED",
            "回归基线必须先完成并生成报告。",
        )
    if (
        expected_golden_set_version_id is not None
        and baseline.golden_set_version_id != expected_golden_set_version_id
    ):
        raise _error(
            "GUIDED_BASELINE_GOLDEN_MISMATCH",
            "回归必须继续使用基线的同一份 Golden Set。",
        )

    project = session.get(Project, project_id)
    if project is None:
        raise _error("GUIDED_BASELINE_PROJECT_MISSING", "当前项目不存在。")
    try:
        report, document = load_report_document_by_run(session, baseline.id)
    except ReportAccessError as exc:
        raise _error(
            "GUIDED_BASELINE_REPORT_INVALID",
            "回归基线缺少 checksum 有效的 Report v0.2。",
        ) from exc
    if not isinstance(document, ReportDocument):
        raise _error(
            "GUIDED_BASELINE_REPORT_VERSION_INVALID",
            "回归基线必须使用 Report v0.2。",
        )
    version_snapshot = document.version_snapshot
    if (
        report.run_id != baseline.id
        or report.workspace_id != project.workspace_id
        or document.scope.run_id != str(baseline.id)
        or document.scope.project_id != str(project.id)
        or version_snapshot.frozen_snapshot_sha256
        != canonical_sha256(baseline.frozen_snapshot)
        or version_snapshot.golden_set_version_id
        != str(baseline.golden_set_version_id)
        or version_snapshot.target_version_id != str(baseline.target_version_id)
    ):
        raise _error(
            "GUIDED_BASELINE_REPORT_SCOPE_MISMATCH",
            "回归基线报告与冻结 Run 范围不一致。",
        )

    snapshot = dict(baseline.frozen_snapshot)
    raw_selection = snapshot.get("guided_case_selection")
    raw_harness = snapshot.get("harness_comparability")
    raw_stable_keys = snapshot.get("selected_case_stable_keys")
    if (
        not isinstance(raw_selection, Mapping)
        or not isinstance(raw_harness, Mapping)
        or not isinstance(raw_stable_keys, list)
        or raw_harness.get("guided_case_selection") != raw_selection
    ):
        raise _error(
            "GUIDED_BASELINE_SELECTION_MISSING",
            "回归基线没有可信的 guided Case 选择快照。",
        )
    raw_scope = raw_selection.get("evaluation_scope")
    raw_case_ids = raw_selection.get("selected_case_ids")
    raw_selection_keys = raw_selection.get("selected_case_stable_keys")
    raw_golden_count = raw_selection.get("golden_case_count")
    if (
        raw_selection.get("schema_version")
        != "agentproof.internal-case-selection.v1"
        or raw_scope not in {"SMOKE", "FULL"}
        or not isinstance(raw_case_ids, list)
        or not raw_case_ids
        or not isinstance(raw_selection_keys, list)
        or raw_selection_keys != raw_stable_keys
        or not isinstance(raw_golden_count, int)
        or isinstance(raw_golden_count, bool)
        or raw_golden_count < 1
        or any(not isinstance(key, str) or not key for key in raw_stable_keys)
        or len(set(raw_stable_keys)) != len(raw_stable_keys)
    ):
        raise _error(
            "GUIDED_BASELINE_SELECTION_INVALID",
            "回归基线的 guided Case 选择快照无效。",
        )
    try:
        selected_case_ids = tuple(uuid.UUID(str(value)) for value in raw_case_ids)
        limits = GuidedRunLimits.model_validate(dict(baseline.limits))
        gate_policy = GatePolicy.model_validate(dict(baseline.gate_policy))
    except (TypeError, ValueError) as exc:
        raise _error(
            "GUIDED_BASELINE_HARNESS_INVALID",
            "回归基线的冻结运行配置无效。",
        ) from exc
    if (
        len(set(selected_case_ids)) != len(selected_case_ids)
        or limits.max_cases != len(selected_case_ids)
        or (raw_scope == "SMOKE" and len(selected_case_ids) != 1)
        or (raw_scope == "FULL" and len(selected_case_ids) != raw_golden_count)
        or version_snapshot.evaluation_scope != raw_scope
        or version_snapshot.selected_case_count != len(selected_case_ids)
        or version_snapshot.golden_case_count != raw_golden_count
    ):
        raise _error(
            "GUIDED_BASELINE_SCOPE_INVALID",
            "回归基线报告与冻结 SMOKE/FULL 范围不一致。",
        )
    judge = snapshot.get("judge")
    if not isinstance(judge, Mapping) or not isinstance(judge.get("enabled"), bool):
        raise _error(
            "GUIDED_BASELINE_JUDGE_INVALID",
            "回归基线缺少冻结的 Judge 配置。",
        )

    # Check that the immutable IDs still resolve to the exact Golden version.
    rows = list(
        session.execute(
            select(TestCase.id, TestCase.stable_key)
            .where(TestCase.id.in_(selected_case_ids))
            .where(TestCase.golden_set_version_id == baseline.golden_set_version_id)
            .order_by(TestCase.stable_key)
        )
    )
    if (
        {row.id for row in rows} != set(selected_case_ids)
        or tuple(row.stable_key for row in rows) != tuple(raw_stable_keys)
    ):
        raise _error(
            "GUIDED_BASELINE_CASES_MISMATCH",
            "回归基线的 Case IDs 与 stable keys 不再匹配同一 Golden Set。",
        )

    return GuidedHttpBaseline(
        run=baseline,
        report_checksum=report.checksum,
        evaluation_scope=raw_scope,
        selected_case_ids=selected_case_ids,
        selected_case_stable_keys=tuple(raw_stable_keys),
        golden_case_count=raw_golden_count,
        limits=limits,
        gate_policy=gate_policy,
        enable_judge=judge["enabled"],
    )


def validate_guided_http_run_authorization(
    target_version: TargetVersion,
    intent: GuidedHttpRunIntent,
) -> GuidedHttpRunReceipt:
    """Require the API-frozen VALIDATING marker before consuming intent."""

    receipt = _load_receipt(target_version)
    if (
        receipt.operation_id != intent.operation_id
        or receipt.project_id != intent.project_id
        or receipt.golden_set_version_id != intent.golden_set_version_id
        or receipt.target_version_id != intent.target_version_id
        or receipt.baseline_run_id != intent.baseline_run_id
        or receipt.target_version_id != target_version.id
        or receipt.status is not GuidedHttpRunStatus.VALIDATING
        or not compare_digest(
            receipt.intent_sha256,
            guided_http_run_intent_sha256(intent),
        )
    ):
        raise _error(
            "GUIDED_RUN_AUTHORIZATION_MISMATCH",
            "guided HTTP Run intent does not match its frozen authorization",
        )
    return receipt


def _validate_dry_run(
    validation: Mapping[str, object],
    *,
    intent: GuidedHttpRunIntent,
    require_cost_safety: bool,
) -> None:
    if (
        validation.get("status") != "SUCCEEDED"
        or validation.get("response_contract") is not True
        or validation.get("read_only_or_mock") is not True
        or validation.get("delivery_status") != "DELIVERED"
    ):
        raise _error(
            "GUIDED_RUN_DRY_RUN_NOT_TRUSTED",
            "guided HTTP Run requires a successful trusted Dry Run",
        )
    if not require_cost_safety:
        return
    capabilities = validation.get("capabilities")
    capability_set = (
        {str(item) for item in capabilities}
        if isinstance(capabilities, list)
        else set()
    )
    required_capability = {
        "cost_units": "usage.cost",
        "total_tokens": "usage.tokens",
    }[intent.limits.budget_metric]
    if required_capability not in capability_set:
        error_code = (
            "GUIDED_RUN_COST_TELEMETRY_REQUIRED"
            if intent.limits.budget_metric == "cost_units"
            else "GUIDED_RUN_TOKEN_TELEMETRY_REQUIRED"
        )
        raise _error(
            error_code,
            "guided HTTP Run requires telemetry for its frozen budget metric",
        )


def validate_guided_http_run_intent(
    session: Session,
    *,
    intent: GuidedHttpRunIntent,
    target_version: TargetVersion,
    allowed_target_states: frozenset[str],
    require_dry_run_success: bool = False,
    require_cost_safety: bool = False,
    dry_run_validation: Mapping[str, object] | None = None,
    lock_golden: bool = False,
) -> GuidedHttpRunDependencies:
    if target_version.id != intent.target_version_id:
        raise _error(
            "GUIDED_RUN_TARGET_MISMATCH",
            "guided HTTP Run target version does not match intent",
        )
    if target_version.state not in allowed_target_states:
        raise _error(
            "GUIDED_RUN_TARGET_STATE_INVALID",
            "guided HTTP Run target version is not in the required state",
        )
    project = session.get(Project, intent.project_id)
    golden = (
        session.scalar(
            select(GoldenSetVersion)
            .where(GoldenSetVersion.id == intent.golden_set_version_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        if lock_golden
        else session.get(GoldenSetVersion, intent.golden_set_version_id)
    )
    target = session.get(Target, target_version.target_id)
    spec = (
        session.get(SpecVersion, golden.spec_version_id)
        if golden is not None
        else None
    )
    if project is None or golden is None or target is None or spec is None:
        raise _error(
            "GUIDED_RUN_DEPENDENCY_MISSING",
            "guided HTTP Run dependencies are incomplete",
        )
    if (
        golden.project_id != project.id
        or target.project_id != project.id
        or spec.project_id != project.id
    ):
        raise _error(
            "GUIDED_RUN_OWNERSHIP_MISMATCH",
            "guided HTTP Run dependencies do not belong to one project",
        )
    if golden.state != GoldenSetState.APPROVED.value:
        raise _error(
            "GUIDED_RUN_GOLDEN_NOT_APPROVED",
            "guided HTTP Run requires an APPROVED Golden Set",
        )
    golden_case_ids = set(
        session.scalars(
            select(TestCase.id).where(
                TestCase.golden_set_version_id == golden.id
            )
        )
    )
    selected_case_ids = set(intent.selected_case_ids)
    if not golden_case_ids:
        raise _error(
            "GUIDED_RUN_GOLDEN_EMPTY",
            "guided HTTP Run requires a non-empty APPROVED Golden Set",
        )
    if not selected_case_ids.issubset(golden_case_ids):
        raise _error(
            "GUIDED_RUN_CASE_SELECTION_MISMATCH",
            "guided HTTP Run selected Cases do not belong to the frozen Golden Set",
        )
    if (
        intent.evaluation_scope == "FULL"
        and selected_case_ids != golden_case_ids
    ):
        raise _error(
            "GUIDED_RUN_FULL_SCOPE_INCOMPLETE",
            "guided HTTP FULL Run must select every Case in the frozen Golden Set",
        )
    if not compare_digest(golden.checksum, intent.golden_set_checksum):
        raise _error(
            "GUIDED_RUN_GOLDEN_CHECKSUM_MISMATCH",
            "guided HTTP Run Golden Set checksum changed after confirmation",
        )
    fingerprint = target_version.endpoint_fingerprint
    if (
        not isinstance(fingerprint, str)
        or not compare_digest(fingerprint, intent.target_endpoint_fingerprint)
    ):
        raise _error(
            "GUIDED_RUN_TARGET_FINGERPRINT_MISMATCH",
            "guided HTTP Run target fingerprint changed after confirmation",
        )
    config = dict(target_version.config)
    if (
        target.adapter_type != "GENERIC_HTTP"
        or config.get("adapter_type") != "GENERIC_HTTP"
        or config.get("declared_read_only") is not True
        or config.get("test_environment") is not True
    ):
        raise _error(
            "GUIDED_RUN_TARGET_NOT_SAFE_HTTP",
            "guided Run requires an authorized read-only GENERIC_HTTP test target",
        )
    if dict(spec.input_metadata).get("target_source") != "http_allowlisted":
        raise _error(
            "GUIDED_RUN_SPEC_TARGET_SOURCE_INVALID",
            "guided HTTP Run requires Spec target_source=http_allowlisted",
        )
    if intent.baseline_run_id is not None:
        baseline = load_guided_http_baseline(
            session,
            project_id=project.id,
            baseline_run_id=intent.baseline_run_id,
            expected_golden_set_version_id=golden.id,
        )
        if (
            baseline.evaluation_scope != intent.evaluation_scope
            or set(baseline.selected_case_ids) != selected_case_ids
            or baseline.golden_case_count != len(golden_case_ids)
            or baseline.limits != intent.limits
            or baseline.gate_policy != intent.gate_policy
            or baseline.enable_judge != intent.enable_judge
        ):
            raise _error(
                "GUIDED_BASELINE_INTENT_MISMATCH",
                "guided HTTP regression intent does not match the frozen baseline scope",
            )
    if require_cost_safety and not require_dry_run_success:
        raise _error(
            "GUIDED_RUN_COST_CHECK_WITHOUT_DRY_RUN",
            "guided HTTP Run cost safety requires trusted Dry Run evidence",
        )
    if require_dry_run_success:
        validation = (
            dry_run_validation
            if dry_run_validation is not None
            else dict(target_version.last_validation)
        )
        _validate_dry_run(
            validation,
            intent=intent,
            require_cost_safety=require_cost_safety,
        )
    return GuidedHttpRunDependencies(
        project=project,
        golden=golden,
        target=target,
        target_version=target_version,
        spec=spec,
        golden_case_count=len(golden_case_ids),
    )


def _retry_error(code: str, message: str) -> GuidedHttpRunError:
    return _error(code, message)


def _safe_retry_text(
    value: object,
    *,
    max_length: int,
    forbidden_values: tuple[str, ...] = (),
) -> str | None:
    if not isinstance(value, str) or not value or len(value) > max_length:
        return None
    if any(secret in value for secret in forbidden_values):
        return None
    return value if redact_text(value) == value else None


def _safe_retry_endpoint(
    value: object,
    *,
    forbidden_values: tuple[str, ...] = (),
) -> str | None:
    candidate = _safe_retry_text(
        value,
        max_length=2_000,
        forbidden_values=forbidden_values,
    )
    if candidate is None:
        return None
    if (
        candidate != candidate.strip()
        or "\\" in candidate
        or any(character.isspace() or ord(character) < 32 for character in candidate)
    ):
        return None
    try:
        parsed = urlsplit(candidate)
        _ = parsed.port
    except ValueError:
        return None
    if (
        parsed.scheme.lower() not in {"http", "https"}
        or not parsed.netloc
        or parsed.hostname is None
        or parsed.username is not None
        or parsed.password is not None
        or parsed.query
        or parsed.fragment
        or "%" in parsed.hostname
    ):
        return None
    try:
        parsed.hostname.encode("idna")
    except UnicodeError:
        return None
    return candidate


def _safe_retry_mapping(
    value: Mapping[str, object] | None,
    *,
    forbidden_values: tuple[str, ...] = (),
) -> dict[str, str] | None:
    if value is None:
        return None
    safe: dict[str, str] = {}
    for key, child in value.items():
        rendered = child.value if hasattr(child, "value") else child
        if (
            not isinstance(key, str)
            or not isinstance(rendered, str)
            or redact_text(key) != key
            or redact_text(rendered) != rendered
            or any(secret in key or secret in rendered for secret in forbidden_values)
        ):
            return None
        safe[key] = rendered
    return safe


def _safe_retry_target_fields(
    target: Target,
    target_version: TargetVersion,
) -> GuidedHttpRetrySafeTargetFields:
    config = dict(target_version.config)
    if (
        config.get("adapter_type") != "GENERIC_HTTP"
        or config.get("method", "POST") != "POST"
    ):
        raise _retry_error(
            "GUIDED_RETRY_TARGET_CONFIG_INVALID",
            "guided HTTP retry source is not a supported POST target",
        )
    try:
        parsed = GenericHttpConfig.model_validate(
            {
                "url": config.get("url"),
                "method": "POST",
                "preset": config.get("preset", "agentproof_canonical"),
                # Header values are deliberately excluded even while validating
                # the declarative retry seed.
                "headers": {},
                "request_mapping": config.get("request_mapping"),
                "response_mapping": config.get("response_mapping"),
            }
        )
    except ValueError as exc:
        raise _retry_error(
            "GUIDED_RETRY_TARGET_CONFIG_INVALID",
            "guided HTTP retry source has an invalid declarative target config",
        ) from exc
    parsed_payload = parsed.model_dump(mode="json")
    raw_headers = config.get("headers")
    header_values = (
        tuple(
            value
            for value in raw_headers.values()
            if isinstance(value, str) and value
        )
        if isinstance(raw_headers, Mapping)
        else ()
    )
    forbidden_values = tuple(
        value
        for value in (
            *header_values,
            getattr(target_version, "secret_ref", None),
            config.get("secret_header"),
        )
        if isinstance(value, str) and value
    )
    return GuidedHttpRetrySafeTargetFields(
        target_name=_safe_retry_text(
            getattr(target, "name", None),
            max_length=200,
            forbidden_values=forbidden_values,
        ),
        version_name=_safe_retry_text(
            getattr(target_version, "name", None),
            max_length=120,
            forbidden_values=forbidden_values,
        ),
        endpoint_url=_safe_retry_endpoint(
            parsed.url,
            forbidden_values=forbidden_values,
        ),
        preset=parsed.preset.value,
        description=_safe_retry_text(
            config.get("description"),
            max_length=2_000,
            forbidden_values=forbidden_values,
        ),
        model_name=_safe_retry_text(
            config.get("model_name"),
            max_length=200,
            forbidden_values=forbidden_values,
        ),
        prompt_version=_safe_retry_text(
            config.get("prompt_version"),
            max_length=200,
            forbidden_values=forbidden_values,
        ),
        build_sha=_safe_retry_text(
            getattr(target_version, "build_sha", None),
            max_length=64,
            forbidden_values=forbidden_values,
        ),
        data_version=_safe_retry_text(
            config.get("data_version"),
            max_length=200,
            forbidden_values=forbidden_values,
        ),
        release_notes=_safe_retry_text(
            config.get("release_notes"),
            max_length=4_000,
            forbidden_values=forbidden_values,
        ),
        request_mapping=_safe_retry_mapping(
            parsed_payload.get("request_mapping"),
            forbidden_values=forbidden_values,
        ),
        response_mapping=_safe_retry_mapping(
            parsed_payload.get("response_mapping"),
            forbidden_values=forbidden_values,
        ),
    )


def _validate_retry_receipt_intent(
    *,
    receipt: GuidedHttpRunReceipt,
    target_version: TargetVersion,
    intent: GuidedHttpRunIntent,
) -> str:
    intent_sha256 = guided_http_run_intent_sha256(intent)
    if (
        receipt.operation_id != intent.operation_id
        or receipt.project_id != intent.project_id
        or receipt.golden_set_version_id != intent.golden_set_version_id
        or receipt.target_version_id != intent.target_version_id
        or receipt.baseline_run_id != intent.baseline_run_id
        or receipt.target_version_id != target_version.id
        or not compare_digest(receipt.intent_sha256, intent_sha256)
    ):
        raise _retry_error(
            "GUIDED_RETRY_INTENT_MISMATCH",
            "guided HTTP retry intent does not match the frozen receipt",
        )
    return intent_sha256


def _parse_retry_job_intent(job: Job) -> GuidedHttpRunIntent:
    payload = dict(job.payload_json)
    raw_intent = payload.get(GUIDED_HTTP_RUN_INTENT_KEY)
    try:
        intent = GuidedHttpRunIntent.model_validate(raw_intent)
    except (TypeError, ValueError) as exc:
        raise _retry_error(
            "GUIDED_RETRY_JOB_INTENT_INVALID",
            "guided HTTP retry Job intent is missing or invalid",
        ) from exc
    if raw_intent != intent.model_dump(mode="json"):
        raise _retry_error(
            "GUIDED_RETRY_JOB_INTENT_INVALID",
            "guided HTTP retry Job intent is not canonical",
        )
    return intent


def _load_dry_run_retry_binding(
    session: Session,
    *,
    project: Project,
    target_version: TargetVersion,
    receipt: GuidedHttpRunReceipt,
    expected_validation_status: Literal["FAILED", "SUCCEEDED"],
    allowed_job_states: frozenset[str],
    lock: bool,
) -> tuple[Job, GuidedHttpRunIntent, str, uuid.UUID]:
    validation = dict(target_version.last_validation)
    validation_no = validation.get("validation_no")
    raw_case_id = validation.get("test_case_id")
    if (
        validation.get("status") != expected_validation_status
        or not isinstance(validation_no, int)
        or isinstance(validation_no, bool)
        or validation_no < 1
    ):
        raise _retry_error(
            "GUIDED_RETRY_DRY_RUN_BINDING_INVALID",
            "guided HTTP retry source has an invalid Dry Run binding",
        )
    case_ids = tuple(
        session.scalars(
            select(TestCase.id)
            .where(TestCase.golden_set_version_id == receipt.golden_set_version_id)
            .order_by(TestCase.stable_key)
        )
    )
    matched_jobs: list[tuple[Job, uuid.UUID, str]] = []
    for candidate_case_id in case_ids:
        dedupe_key = hashlib.sha256(
            (
                f"{target_version.id}:{candidate_case_id}:execute_case:dry_run:"
                f"{_GUIDED_HTTP_DRY_RUN_STAGE_VERSION}:{validation_no}"
            ).encode("utf-8")
        ).hexdigest()
        job_query = select(Job).where(Job.dedupe_key == dedupe_key)
        if lock:
            job_query = job_query.with_for_update().execution_options(
                populate_existing=True
            )
        candidate_job = session.scalar(job_query)
        if candidate_job is not None:
            matched_jobs.append((candidate_job, candidate_case_id, dedupe_key))
    if len(matched_jobs) != 1:
        raise _retry_error(
            "GUIDED_RETRY_SOURCE_JOB_MISSING",
            "guided HTTP retry requires exactly one frozen Dry Run Job",
        )
    job, test_case_id, dedupe_key = matched_jobs[0]
    if raw_case_id is not None:
        try:
            validation_case_id = uuid.UUID(raw_case_id)
        except (TypeError, ValueError) as exc:
            raise _retry_error(
                "GUIDED_RETRY_DRY_RUN_BINDING_INVALID",
                "guided HTTP failed Dry Run Case binding is invalid",
            ) from exc
        if validation_case_id != test_case_id:
            raise _retry_error(
                "GUIDED_RETRY_DRY_RUN_BINDING_INVALID",
                "guided HTTP validation and Dry Run Job Case bindings differ",
            )
    payload = dict(job.payload_json)
    if (
        job.kind != GUIDED_HTTP_RUN_JOB_KIND
        or job.workspace_id != project.workspace_id
        or job.run_id is not None
        or job.state not in allowed_job_states
        or job.dedupe_key != dedupe_key
        or payload.get("operation") != "validate_target"
        or payload.get("target_version_id") != str(target_version.id)
        or payload.get("test_case_id") != str(test_case_id)
        or payload.get("stage_version") != _GUIDED_HTTP_DRY_RUN_STAGE_VERSION
        or payload.get("validation_no") != validation_no
    ):
        raise _retry_error(
            "GUIDED_RETRY_SOURCE_JOB_MISMATCH",
            "guided HTTP failed Dry Run Job does not match its frozen validation",
        )
    intent = _parse_retry_job_intent(job)
    intent_sha256 = _validate_retry_receipt_intent(
        receipt=receipt,
        target_version=target_version,
        intent=intent,
    )
    case = session.get(TestCase, test_case_id)
    if (
        case is None
        or case.golden_set_version_id != intent.golden_set_version_id
        or test_case_id not in intent.selected_case_ids
    ):
        raise _retry_error(
            "GUIDED_RETRY_DRY_RUN_SCOPE_MISMATCH",
            "guided HTTP failed Dry Run Case is outside the frozen intent scope",
        )
    return job, intent, intent_sha256, test_case_id


def _load_failed_launch_retry_intent(
    session: Session,
    *,
    project: Project,
    target_version: TargetVersion,
    receipt: GuidedHttpRunReceipt,
    lock: bool,
) -> tuple[Job, GuidedHttpRunIntent, str, str]:
    validation = dict(target_version.last_validation)
    if (
        target_version.state != TargetVersionState.READY.value
        or validation.get("status") != "SUCCEEDED"
        or receipt.status is not GuidedHttpRunStatus.QUEUED
        or receipt.launch_job_id is None
    ):
        raise _retry_error(
            "GUIDED_RETRY_SOURCE_NOT_FAILED",
            "guided HTTP retry source is not a verified failed launch",
        )
    progress = load_guided_http_run_progress(session, target_version)
    if (
        progress.status is not GuidedHttpRunStatus.FAILED
        or progress.launch_job_id != receipt.launch_job_id
        or progress.launch_job_state
        not in {JobState.SUCCEEDED, JobState.DEAD}
        or progress.error_code is None
    ):
        raise _retry_error(
            "GUIDED_RETRY_SOURCE_NOT_FAILED",
            "guided HTTP launch has not reached a verified failed result",
        )
    job = (
        session.scalar(
            select(Job)
            .where(Job.id == receipt.launch_job_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        if lock
        else session.get(Job, receipt.launch_job_id)
    )
    if job is None:
        raise _retry_error(
            "GUIDED_RETRY_SOURCE_JOB_MISSING",
            "guided HTTP failed launch Job is missing",
        )
    payload = dict(job.payload_json)
    intent = _parse_retry_job_intent(job)
    intent_sha256 = _validate_retry_receipt_intent(
        receipt=receipt,
        target_version=target_version,
        intent=intent,
    )
    expected_dedupe_key = hashlib.sha256(
        (
            f"{GUIDED_HTTP_RUN_OPERATION}:{intent.operation_id}:"
            f"{intent_sha256}:v1"
        ).encode("utf-8")
    ).hexdigest()
    result = load_guided_http_run_result(job)
    expected_baseline_id = (
        str(intent.baseline_run_id) if intent.baseline_run_id is not None else None
    )
    if (
        job.kind != GUIDED_HTTP_RUN_JOB_KIND
        or job.workspace_id != project.workspace_id
        or job.run_id is not None
        or job.state not in _GUIDED_HTTP_RETRY_TERMINAL_JOB_STATES
        or job.dedupe_key != expected_dedupe_key
        or payload.get("operation") != GUIDED_HTTP_RUN_OPERATION
        or payload.get("operation_id") != str(intent.operation_id)
        or payload.get("target_version_id") != str(target_version.id)
        or payload.get("baseline_run_id") != expected_baseline_id
        or not isinstance(payload.get("intent_sha256"), str)
        or not compare_digest(payload["intent_sha256"], intent_sha256)
        or result.status is not GuidedHttpRunStatus.FAILED
        or result.error_code != progress.error_code
    ):
        raise _retry_error(
            "GUIDED_RETRY_SOURCE_JOB_MISMATCH",
            "guided HTTP failed launch Job does not match its frozen result",
        )
    return job, intent, intent_sha256, progress.error_code


def load_guided_http_retry_context(
    session: Session,
    source_target_version_id: uuid.UUID,
    *,
    lock: bool = False,
) -> GuidedHttpRetryContext:
    """Recover a safe, checksum-bound retry seed from a terminal failure.

    This function does not authorize a retry write.  A future route must still
    require fresh user confirmations, create a new TargetVersion, run the
    unified SSRF validator, and construct the new intent from ``context.intent``
    rather than trusting browser-submitted evaluation fields.  POST callers use
    ``lock=True`` inside their write transaction to lock the source Target,
    TargetVersion, related Jobs and Golden Set against a recovery-time race.
    """

    target_version = (
        session.scalar(
            select(TargetVersion)
            .where(TargetVersion.id == source_target_version_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        if lock
        else session.get(TargetVersion, source_target_version_id)
    )
    target = (
        (
            session.scalar(
                select(Target)
                .where(Target.id == target_version.target_id)
                .with_for_update()
                .execution_options(populate_existing=True)
            )
            if lock
            else session.get(Target, target_version.target_id)
        )
        if target_version is not None
        else None
    )
    project = session.get(Project, target.project_id) if target is not None else None
    if target_version is None or target is None or project is None:
        raise _retry_error(
            "GUIDED_RETRY_SOURCE_MISSING",
            "guided HTTP retry source dependencies are missing",
        )
    if target.adapter_type != "GENERIC_HTTP":
        raise _retry_error(
            "GUIDED_RETRY_TARGET_CONFIG_INVALID",
            "guided HTTP retry source is not a Generic HTTP target",
        )
    receipt = _load_receipt(target_version)
    if receipt.status is GuidedHttpRunStatus.FAILED:
        if (
            target_version.state != TargetVersionState.VALIDATION_FAILED.value
            or dict(target_version.last_validation).get("status") != "FAILED"
            or receipt.error_code is None
        ):
            raise _retry_error(
                "GUIDED_RETRY_SOURCE_NOT_FAILED",
                "guided HTTP retry source is not a verified failed Dry Run",
            )
        job, intent, intent_sha256, dry_run_case_id = (
            _load_dry_run_retry_binding(
                session,
                project=project,
                target_version=target_version,
                receipt=receipt,
                expected_validation_status="FAILED",
                allowed_job_states=_GUIDED_HTTP_RETRY_TERMINAL_JOB_STATES,
                lock=lock,
            )
        )
        error_code = receipt.error_code
        failure_stage: Literal["DRY_RUN", "LAUNCH"] = "DRY_RUN"
        require_dry_run_success = False
    elif receipt.status is GuidedHttpRunStatus.QUEUED:
        if (
            target_version.state != TargetVersionState.READY.value
            or dict(target_version.last_validation).get("status") != "SUCCEEDED"
        ):
            raise _retry_error(
                "GUIDED_RETRY_SOURCE_NOT_FAILED",
                "guided HTTP retry source is not a verified failed launch",
            )
        _, dry_run_intent, dry_run_intent_sha256, dry_run_case_id = (
            _load_dry_run_retry_binding(
                session,
                project=project,
                target_version=target_version,
                receipt=receipt,
                expected_validation_status="SUCCEEDED",
                allowed_job_states=frozenset({JobState.SUCCEEDED.value}),
                lock=lock,
            )
        )
        job, intent, intent_sha256, error_code = (
            _load_failed_launch_retry_intent(
                session,
                project=project,
                target_version=target_version,
                receipt=receipt,
                lock=lock,
            )
        )
        if intent != dry_run_intent or not compare_digest(
            intent_sha256,
            dry_run_intent_sha256,
        ):
            raise _retry_error(
                "GUIDED_RETRY_LAUNCH_DRY_RUN_MISMATCH",
                "guided HTTP failed launch differs from its verified Dry Run intent",
            )
        failure_stage = "LAUNCH"
        require_dry_run_success = True
    else:
        raise _retry_error(
            "GUIDED_RETRY_SOURCE_NOT_FAILED",
            "guided HTTP orchestration has not reached a retryable failed state",
        )

    dependencies = validate_guided_http_run_intent(
        session,
        intent=intent,
        target_version=target_version,
        allowed_target_states=frozenset({target_version.state}),
        require_dry_run_success=require_dry_run_success,
        lock_golden=lock,
    )
    if dependencies.project.id != project.id or dependencies.target.id != target.id:
        raise _retry_error(
            "GUIDED_RETRY_OWNERSHIP_MISMATCH",
            "guided HTTP retry source ownership changed during recovery",
        )
    return GuidedHttpRetryContext(
        source_target_id=target.id,
        source_target_version_id=target_version.id,
        source_job_id=job.id,
        dry_run_case_id=dry_run_case_id,
        failure_stage=failure_stage,
        error_code=error_code,
        intent=intent,
        intent_sha256=intent_sha256,
        harness_binding=(
            "BASELINE_REPORT_BOUND"
            if intent.baseline_run_id is not None
            else "LEGACY_UNBOUND"
        ),
        safe_target_fields=_safe_retry_target_fields(target, target_version),
    )


def enqueue_guided_http_run_launch(
    session: Session,
    *,
    intent: GuidedHttpRunIntent,
    target_version: TargetVersion,
    dry_run_validation: Mapping[str, object],
    worker_id: str,
) -> Job:
    validate_guided_http_run_authorization(target_version, intent)
    dependencies = validate_guided_http_run_intent(
        session,
        intent=intent,
        target_version=target_version,
        allowed_target_states=frozenset({TargetVersionState.VALIDATING.value}),
        require_dry_run_success=True,
        dry_run_validation=dry_run_validation,
    )
    intent_sha256 = guided_http_run_intent_sha256(intent)
    dedupe_key = hashlib.sha256(
        (
            f"{GUIDED_HTTP_RUN_OPERATION}:{intent.operation_id}:"
            f"{intent_sha256}:v1"
        ).encode("utf-8")
    ).hexdigest()
    existing = session.scalar(select(Job).where(Job.dedupe_key == dedupe_key))
    queued_result = queued_guided_http_run_result(intent)
    if existing is not None:
        payload = dict(existing.payload_json)
        if (
            existing.kind != GUIDED_HTTP_RUN_JOB_KIND
            or payload.get("operation") != GUIDED_HTTP_RUN_OPERATION
            or not isinstance(payload.get("intent_sha256"), str)
            or not compare_digest(payload["intent_sha256"], intent_sha256)
            or payload.get(GUIDED_HTTP_RUN_INTENT_KEY)
            != intent.model_dump(mode="json")
            or payload.get(GUIDED_HTTP_RUN_RESULT_KEY)
            != queued_result.model_dump(mode="json")
        ):
            raise _error(
                "GUIDED_RUN_LAUNCH_DEDUPE_CONFLICT",
                "guided HTTP Run launch dedupe key conflicts with another payload",
            )
        return existing
    launch_job = Job(
        id=uuid.uuid4(),
        workspace_id=dependencies.project.workspace_id,
        run_id=None,
        kind=GUIDED_HTTP_RUN_JOB_KIND,
        payload_json={
            "operation": GUIDED_HTTP_RUN_OPERATION,
            "operation_id": str(intent.operation_id),
            "intent_sha256": intent_sha256,
            "target_version_id": str(intent.target_version_id),
            "baseline_run_id": (
                str(intent.baseline_run_id) if intent.baseline_run_id else None
            ),
            GUIDED_HTTP_RUN_INTENT_KEY: intent.model_dump(mode="json"),
            GUIDED_HTTP_RUN_RESULT_KEY: queued_result.model_dump(mode="json"),
        },
        state=JobState.READY.value,
        dedupe_key=dedupe_key,
        priority=40,
        attempt_count=0,
        max_attempts=3,
    )
    session.add(launch_job)
    session.flush()
    append_audit(
        session,
        workspace_id=dependencies.project.workspace_id,
        actor_type="WORKER",
        actor_id=worker_id,
        action="guided_http_run.launch_queued",
        entity_type="job",
        entity_id=launch_job.id,
        after_state=launch_job.state,
        details={
            "kind": launch_job.kind,
            "operation": GUIDED_HTTP_RUN_OPERATION,
            "operation_id": str(intent.operation_id),
            "target_version_id": str(intent.target_version_id),
            "baseline_run_id": (
                str(intent.baseline_run_id) if intent.baseline_run_id else None
            ),
            "evaluation_scope": intent.evaluation_scope,
            "golden_case_count": dependencies.golden_case_count,
            "selected_case_ids": sorted(
                str(case_id) for case_id in intent.selected_case_ids
            ),
            "budget_metric": intent.limits.budget_metric,
            "budget_units": intent.limits.budget_units,
        },
    )
    return launch_job


def launch_guided_http_run(
    session: Session,
    *,
    intent: GuidedHttpRunIntent,
    launch_job_id: uuid.UUID,
    settings: Settings,
    worker_id: str,
) -> uuid.UUID:
    target_version = session.scalar(
        select(TargetVersion)
        .where(TargetVersion.id == intent.target_version_id)
        .with_for_update()
    )
    if target_version is None:
        raise _error(
            "GUIDED_RUN_TARGET_MISSING",
            "guided HTTP Run target version disappeared",
        )
    receipt = _load_receipt(target_version)
    if (
        receipt.operation_id != intent.operation_id
        or receipt.project_id != intent.project_id
        or receipt.golden_set_version_id != intent.golden_set_version_id
        or receipt.target_version_id != intent.target_version_id
        or receipt.baseline_run_id != intent.baseline_run_id
        or receipt.launch_job_id != launch_job_id
        or not compare_digest(
            receipt.intent_sha256,
            guided_http_run_intent_sha256(intent),
        )
    ):
        raise _error(
            "GUIDED_RUN_RECEIPT_MISMATCH",
            "guided HTTP Run receipt does not match its frozen launch Job",
        )
    if receipt.status is not GuidedHttpRunStatus.QUEUED:
        raise _error(
            "GUIDED_RUN_RECEIPT_STATE_INVALID",
            "guided HTTP Run receipt is not queued for launch",
        )
    dependencies = validate_guided_http_run_intent(
        session,
        intent=intent,
        target_version=target_version,
        allowed_target_states=frozenset({TargetVersionState.READY.value}),
        require_dry_run_success=True,
        require_cost_safety=True,
        lock_golden=True,
    )
    command = RunCreate(
        golden_set_version_id=intent.golden_set_version_id,
        target_version_id=intent.target_version_id,
        baseline_run_id=intent.baseline_run_id,
        mode="LIVE_HTTP",
        enable_judge=intent.enable_judge,
        limits=RunLimits.model_validate(intent.limits.model_dump(mode="json")),
        gate_policy=GatePolicyInput.model_validate(
            intent.gate_policy.model_dump(mode="json")
        ),
    )
    try:
        result = create_run(
            session,
            project_id=intent.project_id,
            command=command,
            idempotency_key=str(intent.operation_id),
            idempotency_route_key=GUIDED_HTTP_RUN_IDEMPOTENCY_ROUTE,
            actor_id=GUIDED_HTTP_RUN_ACTOR_ID,
            actor_type="SYSTEM",
            request_id=f"guided-http:{intent.operation_id}",
            runtime_settings=settings,
            internal_case_selection=InternalRunCaseSelection(
                evaluation_scope=intent.evaluation_scope,
                selected_case_ids=intent.selected_case_ids,
                golden_case_count=dependencies.golden_case_count,
            ),
        )
    except RunPreconditionError as exc:
        raise _error(
            "GUIDED_RUN_CREATE_PRECONDITION_FAILED",
            "guided HTTP Run no longer satisfies formal Run preconditions",
        ) from exc
    run_id = uuid.UUID(str(result.response["id"]))
    append_audit(
        session,
        workspace_id=dependencies.project.workspace_id,
        actor_type="WORKER",
        actor_id=worker_id,
        action="guided_http_run.created",
        entity_type="job",
        entity_id=launch_job_id,
        request_id=f"guided-http:{intent.operation_id}",
        details={
            "operation_id": str(intent.operation_id),
            "run_id": str(run_id),
            "golden_set_version_id": str(intent.golden_set_version_id),
            "baseline_run_id": (
                str(intent.baseline_run_id) if intent.baseline_run_id else None
            ),
            "evaluation_scope": intent.evaluation_scope,
            "golden_case_count": dependencies.golden_case_count,
            "selected_case_ids": sorted(
                str(case_id) for case_id in intent.selected_case_ids
            ),
            "budget_metric": intent.limits.budget_metric,
            "budget_units": intent.limits.budget_units,
        },
    )
    session.flush()
    return run_id


__all__ = [
    "GUIDED_HTTP_RUN_ACTOR_ID",
    "GUIDED_HTTP_RUN_IDEMPOTENCY_ROUTE",
    "GUIDED_HTTP_RUN_INTENT_KEY",
    "GUIDED_HTTP_RUN_JOB_KIND",
    "GUIDED_HTTP_RUN_OPERATION",
    "GUIDED_HTTP_RUN_RESULT_KEY",
    "GuidedHttpRunError",
    "GuidedHttpBaseline",
    "GuidedHttpRunIntent",
    "GuidedHttpRunLaunchResult",
    "GuidedHttpRunProgress",
    "GuidedHttpRunReceipt",
    "GuidedHttpRetryContext",
    "GuidedHttpRetrySafeTargetFields",
    "GuidedRunLimits",
    "completed_guided_http_run_result",
    "enqueue_guided_http_run_launch",
    "failed_guided_http_run_receipt",
    "failed_guided_http_run_result",
    "guided_http_run_intent_sha256",
    "launch_guided_http_run",
    "load_guided_http_run_progress",
    "load_guided_http_retry_context",
    "load_guided_http_baseline",
    "load_guided_http_run_result",
    "queued_guided_http_run_receipt",
    "queued_guided_http_run_result",
    "set_guided_http_run_result",
    "validate_guided_http_run_intent",
    "validate_guided_http_run_authorization",
    "validating_guided_http_run_receipt",
]
