from __future__ import annotations

import hashlib
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Literal, Mapping

from sqlalchemy import select
from sqlalchemy.orm import Session

from agentproof.adapters.judges import (
    JudgeConfigurationError,
    build_judge_descriptor,
)
from agentproof.api.schemas.runs import RunCreate
from agentproof.application.judge_calibration import (
    JudgeCalibrationError,
    disabled_project_calibration_snapshot,
    load_project_calibration_snapshot,
    validate_frozen_calibration,
)
from agentproof.application.report_access import (
    ReportAccessError,
    load_report_document_by_run,
)
from agentproof.application.run_events import append_run_event
from agentproof.config import Settings, get_settings
from agentproof.domain.checksums import canonical_sha256, case_contract_checksum
from agentproof.domain.demo_provenance import (
    BundledDemoContinuation,
    BundledDemoExperience,
    BundledDemoProvenance,
)
from agentproof.domain.enums import (
    CaseExecutionState,
    CaseOutcome,
    DeliveryStatus,
    EvaluationRunState,
    GoldenSetState,
    JobState,
    TargetVersionState,
)
from agentproof.domain.state_machines import transition_run
from agentproof.infrastructure.audit import append_audit
from agentproof.infrastructure.db.models import (
    CaseExecution,
    EvaluationRun,
    GoldenSetVersion,
    Job,
    Project,
    RubricVersion,
    SpecVersion,
    Target,
    TargetVersion,
    TestCase,
)
from agentproof.infrastructure.idempotency import (
    canonical_request_hash,
    find_stored_response,
    save_response,
)
from agentproof.services.reporting import ReportDocument


class RunPreconditionError(ValueError):
    pass


class RunNotFoundError(LookupError):
    """The run addressed by a run-scoped command does not exist."""


@dataclass(frozen=True)
class CreateRunResult:
    response: dict[str, object]
    replayed: bool


RETRYABLE_CASE_OUTCOMES = frozenset(
    {
        CaseOutcome.FAIL.value,
        CaseOutcome.TARGET_ERROR.value,
        CaseOutcome.TARGET_TIMEOUT.value,
        CaseOutcome.EVALUATOR_ERROR.value,
        CaseOutcome.INCONCLUSIVE_TRACE.value,
    }
)
RETRYABLE_EFFECTIVE_OUTCOMES = frozenset(
    {*RETRYABLE_CASE_OUTCOMES, "INCONCLUSIVE"}
)


@dataclass(frozen=True)
class RunCreationOverrides:
    """Trusted inputs used only by the manual failed-item retry workflow."""

    route_key: str
    request_payload: dict[str, Any]
    selected_case_ids: tuple[uuid.UUID, ...]
    retry_of_run_id: uuid.UUID


@dataclass(frozen=True, slots=True)
class InternalRunCaseSelection:
    """Trusted exact Case selection for an internal, non-public Run workflow.

    This contract is deliberately separate from both ``RunCreate`` and
    ``RunCreationOverrides``: public Run creation retains its max-cases
    semantics, while a guided HTTP launch can bind an already reviewed exact
    Case set without pretending to be a failed-item retry.
    """

    evaluation_scope: Literal["SMOKE", "FULL"]
    selected_case_ids: tuple[uuid.UUID, ...]
    golden_case_count: int

    def __post_init__(self) -> None:
        if self.evaluation_scope not in {"SMOKE", "FULL"}:
            raise ValueError("internal Case selection scope is invalid")
        if self.golden_case_count < 1:
            raise ValueError("internal Case selection requires a positive Golden count")
        if not self.selected_case_ids:
            raise ValueError("internal Case selection cannot be empty")
        if any(
            not isinstance(case_id, uuid.UUID) for case_id in self.selected_case_ids
        ):
            raise ValueError("internal Case selection IDs must be UUIDs")
        if len(set(self.selected_case_ids)) != len(self.selected_case_ids):
            raise ValueError("internal Case selection IDs must be unique")
        if self.evaluation_scope == "SMOKE" and len(self.selected_case_ids) != 1:
            raise ValueError("SMOKE internal Case selection requires exactly one Case")
        if self.evaluation_scope == "FULL" and (
            len(self.selected_case_ids) != self.golden_case_count
        ):
            raise ValueError("FULL internal Case selection must cover the entire Golden Set")

    def idempotency_payload(self) -> dict[str, object]:
        """Return the canonical, order-independent trusted request fragment."""

        return {
            "schema_version": "agentproof.internal-case-selection.v1",
            "evaluation_scope": self.evaluation_scope,
            "golden_case_count": self.golden_case_count,
            "selected_case_ids": sorted(str(case_id) for case_id in self.selected_case_ids),
        }


def load_retryable_case_stable_keys(
    session: Session,
    source: EvaluationRun,
) -> frozenset[str]:
    """Select retry-safe Cases from the verdicts frozen into the source report."""

    # Imported lazily to keep Run creation independent from worker startup and
    # to reuse the exact aggregation cutoff/HumanReview resolution contract.
    from agentproof.application.day5_processors import (
        Day5ContractError,
        load_frozen_gate_case_facts,
        load_frozen_gate_judge_reliability,
    )

    try:
        facts = load_frozen_gate_case_facts(session, source)
        judge_reliability_sufficient = load_frozen_gate_judge_reliability(source)
    except Day5ContractError as exc:
        raise RunPreconditionError(
            "source Run effective verdict evidence does not match its frozen report"
        ) from exc
    return frozenset(
        fact.stable_key
        for fact in facts
        if fact.effective_outcome_for_gate(
            judge_reliability_sufficient=judge_reliability_sufficient
        ).value
        in RETRYABLE_EFFECTIVE_OUTCOMES
    )


def _validate_baseline_report_evidence(
    session: Session,
    *,
    baseline: EvaluationRun,
    project: Project,
) -> ReportDocument:
    """Require reproducible baseline evidence before candidate side effects begin."""

    try:
        report, document = load_report_document_by_run(session, baseline.id)
    except ReportAccessError as exc:
        raise RunPreconditionError(
            "baseline run must have a checksum-valid Report v0.2 before comparison"
        ) from exc
    if not isinstance(document, ReportDocument):
        raise RunPreconditionError(
            "baseline run must use Report v0.2; legacy Report v0.1 is not accepted"
        )
    snapshot = document.version_snapshot
    if (
        report.run_id != baseline.id
        or report.workspace_id != project.workspace_id
        or document.scope.run_id != str(baseline.id)
        or document.scope.project_id != str(project.id)
        or snapshot.frozen_snapshot_sha256
        != canonical_sha256(baseline.frozen_snapshot)
        or snapshot.target_version_id != str(baseline.target_version_id)
        or snapshot.golden_set_version_id != str(baseline.golden_set_version_id)
    ):
        raise RunPreconditionError(
            "baseline Report v0.2 evidence does not match the baseline Run scope "
            "and frozen versions"
        )
    return document


def _validate_internal_guided_baseline_comparability(
    *,
    baseline: EvaluationRun,
    baseline_document: ReportDocument,
    golden: GoldenSetVersion,
    internal_case_selection: InternalRunCaseSelection,
    cases: list[TestCase],
    prospective_snapshot: Mapping[str, Any],
) -> None:
    """Fail closed before Run/Job creation for guided baseline regressions."""

    if baseline.golden_set_version_id != golden.id:
        raise RunPreconditionError(
            "guided baseline must use the exact candidate Golden Set version"
        )
    baseline_snapshot = dict(baseline.frozen_snapshot)
    baseline_selection = baseline_snapshot.get("guided_case_selection")
    baseline_harness = baseline_snapshot.get("harness_comparability")
    prospective_selection = prospective_snapshot.get("guided_case_selection")
    prospective_harness = prospective_snapshot.get("harness_comparability")
    baseline_stable_keys = baseline_snapshot.get("selected_case_stable_keys")
    prospective_stable_keys = prospective_snapshot.get("selected_case_stable_keys")
    if (
        not isinstance(baseline_selection, Mapping)
        or not isinstance(baseline_harness, Mapping)
        or not isinstance(prospective_selection, Mapping)
        or not isinstance(prospective_harness, Mapping)
        or not isinstance(baseline_stable_keys, list)
        or not isinstance(prospective_stable_keys, list)
    ):
        raise RunPreconditionError(
            "guided baseline and candidate require typed comparable snapshots"
        )
    expected_selection = {
        **internal_case_selection.idempotency_payload(),
        "selected_case_stable_keys": [case.stable_key for case in cases],
    }
    if (
        dict(baseline_selection) != expected_selection
        or dict(prospective_selection) != expected_selection
        or baseline_stable_keys != expected_selection["selected_case_stable_keys"]
        or prospective_stable_keys != expected_selection["selected_case_stable_keys"]
    ):
        raise RunPreconditionError(
            "guided baseline Case IDs, stable keys, or evaluation scope differ"
        )
    version_snapshot = baseline_document.version_snapshot
    if (
        version_snapshot.golden_set_version_id != str(golden.id)
        or version_snapshot.evaluation_scope
        != internal_case_selection.evaluation_scope
        or version_snapshot.selected_case_count != len(cases)
        or version_snapshot.golden_case_count
        != internal_case_selection.golden_case_count
    ):
        raise RunPreconditionError(
            "guided baseline Report scope differs from its frozen Case selection"
        )
    if dict(baseline_harness) != dict(prospective_harness):
        raise RunPreconditionError(
            "guided baseline harness differs from the prospective candidate harness"
        )


def _guided_baseline_judge_snapshot(
    *,
    baseline: EvaluationRun,
    project: Project,
    enabled: bool,
    descriptor_fields: Mapping[str, Any] | None,
) -> tuple[dict[str, object], str, str]:
    """Reuse the baseline calibration while verifying the live evaluator identity."""

    baseline_harness = dict(baseline.frozen_snapshot).get("harness_comparability")
    baseline_judge = (
        baseline_harness.get("judge")
        if isinstance(baseline_harness, Mapping)
        else None
    )
    if not isinstance(baseline_judge, Mapping):
        raise RunPreconditionError(
            "guided baseline is missing its frozen Judge harness"
        )
    calibration_value = baseline_judge.get("calibration")
    if not isinstance(calibration_value, Mapping):
        raise RunPreconditionError(
            "guided baseline is missing its frozen Judge calibration"
        )
    try:
        calibration = validate_frozen_calibration(calibration_value)
    except JudgeCalibrationError as exc:
        raise RunPreconditionError(str(exc)) from exc
    expected_identity: dict[str, object] = (
        {"enabled": True, **dict(descriptor_fields or {})}
        if enabled
        else {
            "enabled": False,
            "provider": None,
            "model": None,
            "prompt_version": None,
            "prompt_sha256": None,
            "evaluator_fingerprint": None,
        }
    )
    actual_identity = {
        key: value for key, value in baseline_judge.items() if key != "calibration"
    }
    if actual_identity != expected_identity:
        raise RunPreconditionError(
            "guided baseline Judge identity differs from the current evaluator"
        )
    if (
        calibration.scope_type != "PROJECT"
        or calibration.scope_id != project.id
        or calibration.judge_enabled is not enabled
        or calibration.evaluator_fingerprint
        != expected_identity.get("evaluator_fingerprint")
    ):
        raise RunPreconditionError(
            "guided baseline Judge calibration does not match the project/evaluator"
        )
    return (
        dict(baseline_judge),
        calibration.metrics.status.value,
        calibration.calibration_sha256,
    )


def create_run(
    session: Session,
    *,
    project_id: uuid.UUID,
    command: RunCreate,
    idempotency_key: str,
    actor_id: str,
    request_id: str | None,
    actor_type: Literal["USER", "SYSTEM"] = "USER",
    idempotency_route_key: str | None = None,
    bundled_demo_provenance: BundledDemoProvenance | None = None,
    bundled_demo_continuation: BundledDemoContinuation | None = None,
    bundled_demo_experience: BundledDemoExperience | None = None,
    runtime_settings: Settings | None = None,
    creation_overrides: RunCreationOverrides | None = None,
    internal_case_selection: InternalRunCaseSelection | None = None,
) -> CreateRunResult:
    project = session.get(Project, project_id)
    if project is None:
        raise RunPreconditionError("project not found")

    payload = (
        dict(creation_overrides.request_payload)
        if creation_overrides is not None
        else command.model_dump(mode="json")
    )
    if creation_overrides is None:
        limits_payload = payload.get("limits")
        if (
            isinstance(limits_payload, dict)
            and limits_payload.get("budget_metric") == "cost_units"
        ):
            # Preserve idempotent replay hashes created before the explicit
            # metric field existed.  Omitted and explicit cost_units have the
            # same semantics; total_tokens remains hash-distinct.
            limits_payload.pop("budget_metric", None)
    if creation_overrides is not None and internal_case_selection is not None:
        raise RunPreconditionError(
            "manual retry overrides and internal Case selection cannot be combined"
        )
    if internal_case_selection is not None:
        if actor_type != "SYSTEM" or idempotency_route_key is None:
            raise RunPreconditionError(
                "internal Case selection requires a SYSTEM-only internal route"
            )
        payload["_trusted_internal_case_selection"] = (
            internal_case_selection.idempotency_payload()
        )
    if bundled_demo_provenance is not None:
        payload["_trusted_bundled_demo_provenance"] = (
            bundled_demo_provenance.model_dump(mode="json")
        )
    if bundled_demo_continuation is not None:
        if bundled_demo_provenance is None:
            raise RunPreconditionError(
                "bundled Demo continuation requires bundled Demo provenance"
            )
        if bundled_demo_experience is None:
            raise RunPreconditionError(
                "bundled Demo continuation requires a quick-experience marker"
            )
        if command.baseline_run_id is not None:
            raise RunPreconditionError(
                "bundled Demo continuation is only valid on a baseline Run"
            )
        if (
            bundled_demo_continuation.generation_id
            != bundled_demo_provenance.generation_id
        ):
            raise RunPreconditionError(
                "bundled Demo continuation generation does not match provenance"
            )
        payload["_trusted_bundled_demo_continuation"] = (
            bundled_demo_continuation.model_dump(mode="json")
        )
    if bundled_demo_experience is not None:
        if bundled_demo_provenance is None:
            raise RunPreconditionError(
                "bundled Demo experience requires bundled Demo provenance"
            )
        if (
            bundled_demo_experience.generation_id
            != bundled_demo_provenance.generation_id
        ):
            raise RunPreconditionError(
                "bundled Demo experience generation does not match provenance"
            )
        if command.baseline_run_id is None and bundled_demo_continuation is None:
            raise RunPreconditionError(
                "a quick-experience baseline requires a typed continuation"
            )
        payload["_trusted_bundled_demo_experience"] = (
            bundled_demo_experience.model_dump(mode="json")
        )
    request_hash = canonical_request_hash(payload)
    if creation_overrides is not None and idempotency_route_key is not None:
        raise RunPreconditionError(
            "retry overrides and an internal idempotency route cannot be combined"
        )
    route_key = (
        creation_overrides.route_key
        if creation_overrides is not None
        else idempotency_route_key or f"POST /v1/projects/{project_id}/runs"
    )
    if not route_key or len(route_key) > 200:
        raise RunPreconditionError("Run idempotency route key is invalid")
    stored = find_stored_response(
        session,
        workspace_id=project.workspace_id,
        route_key=route_key,
        idempotency_key=idempotency_key,
        request_hash=request_hash,
    )
    if stored is not None:
        return CreateRunResult(response=stored.body, replayed=True)

    golden = session.scalar(
        select(GoldenSetVersion)
        .where(GoldenSetVersion.id == command.golden_set_version_id)
        .with_for_update()
    )
    if golden is None or golden.project_id != project.id:
        raise RunPreconditionError("golden set version does not belong to project")
    if golden.state != GoldenSetState.APPROVED.value:
        raise RunPreconditionError("only an APPROVED Golden Set can start a formal run")

    target_version = session.get(TargetVersion, command.target_version_id)
    target = session.get(Target, target_version.target_id) if target_version else None
    if target_version is None or target is None or target.project_id != project.id:
        raise RunPreconditionError("target version does not belong to project")
    if target_version.state != TargetVersionState.READY.value:
        raise RunPreconditionError("target version must pass Dry Run before use")
    expected_adapter = {
        "DEMO": "DEMO",
        "LIVE_HTTP": "GENERIC_HTTP",
        "JSONL_REPLAY": "JSONL_REPLAY",
    }[command.mode]
    if target.adapter_type != expected_adapter:
        raise RunPreconditionError(
            f"{command.mode} mode requires a {expected_adapter} target"
        )

    if bundled_demo_continuation is not None:
        candidate_version = session.get(
            TargetVersion,
            bundled_demo_continuation.candidate_target_version_id,
        )
        candidate_target = (
            session.get(Target, candidate_version.target_id)
            if candidate_version is not None
            else None
        )
        baseline_config = dict(target_version.config)
        candidate_config = (
            dict(candidate_version.config) if candidate_version is not None else {}
        )
        if (
            command.mode != "DEMO"
            or target.adapter_type != "DEMO"
            or baseline_config.get("variant") != "faulty"
            or not isinstance(baseline_config.get("fault_flags"), list)
            or not baseline_config.get("fault_flags")
            or candidate_version is None
            or candidate_target is None
            or candidate_target.project_id != project.id
            or candidate_target.adapter_type != "DEMO"
            or candidate_version.state != TargetVersionState.READY.value
            or candidate_config.get("variant") != "good"
            or candidate_config.get("fault_flags") != []
            or candidate_config.get("network_access") != "disabled"
            or candidate_config.get("credentials_required") is not False
            or candidate_config.get("contains_real_user_data") is not False
            or candidate_version.secret_ref is not None
        ):
            raise RunPreconditionError(
                "bundled Demo continuation requires the ready synthetic Faulty→Good pair"
            )

    baseline = None
    baseline_document: ReportDocument | None = None
    if command.baseline_run_id is not None:
        baseline = session.get(EvaluationRun, command.baseline_run_id)
        if baseline is None or baseline.project_id != project.id:
            raise RunPreconditionError("baseline run does not belong to project")
        if baseline.state != EvaluationRunState.COMPLETED.value:
            raise RunPreconditionError("baseline run must be COMPLETED before comparison")
        baseline_document = _validate_baseline_report_evidence(
            session,
            baseline=baseline,
            project=project,
        )

    case_query = select(TestCase).where(TestCase.golden_set_version_id == golden.id)
    if internal_case_selection is not None:
        selected_case_ids = set(internal_case_selection.selected_case_ids)
        if len(selected_case_ids) != command.limits.max_cases:
            raise RunPreconditionError(
                "internal Case selection count must match Run max_cases"
            )
        golden_case_ids = set(
            session.scalars(
                select(TestCase.id).where(
                    TestCase.golden_set_version_id == golden.id
                )
            )
        )
        if len(golden_case_ids) != internal_case_selection.golden_case_count:
            raise RunPreconditionError(
                "internal Case selection Golden count no longer matches the frozen intent"
            )
        if not selected_case_ids.issubset(golden_case_ids):
            raise RunPreconditionError(
                "internal Case selection does not match the frozen Golden Set"
            )
        if (
            internal_case_selection.evaluation_scope == "FULL"
            and selected_case_ids != golden_case_ids
        ):
            raise RunPreconditionError(
                "FULL internal Case selection must cover the frozen Golden Set"
            )
        case_query = case_query.where(TestCase.id.in_(selected_case_ids)).order_by(
            TestCase.stable_key.asc()
        )
    elif creation_overrides is None:
        case_query = case_query.order_by(TestCase.stable_key.asc()).limit(
            command.limits.max_cases
        )
    else:
        selected_case_ids = set(creation_overrides.selected_case_ids)
        if not selected_case_ids:
            raise RunPreconditionError("retry contains no eligible failed cases")
        case_query = case_query.where(TestCase.id.in_(selected_case_ids)).order_by(
            TestCase.stable_key.asc()
        )
    cases = list(session.scalars(case_query))
    if not cases:
        raise RunPreconditionError("approved Golden Set contains no test cases")
    if creation_overrides is not None and {
        case.id for case in cases
    } != set(creation_overrides.selected_case_ids):
        raise RunPreconditionError("retry cases do not match the frozen Golden Set")
    if internal_case_selection is not None and {
        case.id for case in cases
    } != set(internal_case_selection.selected_case_ids):
        raise RunPreconditionError(
            "internal Case selection does not match the frozen Golden Set"
        )

    spec = session.get(SpecVersion, golden.spec_version_id)
    rubric = session.get(RubricVersion, golden.rubric_version_id)
    settings = runtime_settings or get_settings()
    judge_snapshot: dict[str, object]
    if command.enable_judge:
        try:
            judge_descriptor = build_judge_descriptor(settings)
            if baseline is not None and internal_case_selection is not None:
                (
                    judge_snapshot,
                    calibration_status,
                    calibration_sha256,
                ) = _guided_baseline_judge_snapshot(
                    baseline=baseline,
                    project=project,
                    enabled=True,
                    descriptor_fields=judge_descriptor.snapshot_fields(),
                )
            else:
                calibration = load_project_calibration_snapshot(
                    session,
                    project_id=project.id,
                    evaluator_fingerprint=judge_descriptor.evaluator_fingerprint,
                )
                judge_snapshot = {
                    "enabled": True,
                    **judge_descriptor.snapshot_fields(),
                    "calibration": calibration.model_dump(mode="json"),
                }
                calibration_status = calibration.metrics.status.value
                calibration_sha256 = calibration.calibration_sha256
        except JudgeConfigurationError as exc:
            raise RunPreconditionError(str(exc)) from exc
        except JudgeCalibrationError as exc:
            raise RunPreconditionError(str(exc)) from exc
    else:
        if baseline is not None and internal_case_selection is not None:
            (
                judge_snapshot,
                calibration_status,
                calibration_sha256,
            ) = _guided_baseline_judge_snapshot(
                baseline=baseline,
                project=project,
                enabled=False,
                descriptor_fields=None,
            )
        else:
            calibration = disabled_project_calibration_snapshot(project.id)
            judge_snapshot = {
                "enabled": False,
                "provider": None,
                "model": None,
                "prompt_version": None,
                "prompt_sha256": None,
                "evaluator_fingerprint": None,
                "calibration": calibration.model_dump(mode="json"),
            }
            calibration_status = calibration.metrics.status.value
            calibration_sha256 = calibration.calibration_sha256
    if bundled_demo_provenance is not None:
        bundled_target_config = dict(target_version.config)
        if (
            command.mode != "DEMO"
            or not command.enable_judge
            or judge_snapshot.get("provider")
            != bundled_demo_provenance.judge_provider
            or len(cases) != bundled_demo_provenance.derived_case_count
            or bundled_target_config.get("network_access") != "disabled"
            or bundled_target_config.get("credentials_required") is not False
            or bundled_target_config.get("contains_real_user_data") is not False
            or target_version.secret_ref is not None
        ):
            raise RunPreconditionError(
                "bundled Demo provenance does not match the frozen Run execution"
            )
    limits = command.limits.model_dump(mode="json")
    gate_policy = command.gate_policy.model_dump(mode="json")
    target_validation = dict(target_version.last_validation)
    target_trace_evidence_level = target_validation.get("trace_evidence_level")
    if target_trace_evidence_level not in {"E0", "E1", "E2", "E3"}:
        # Legacy validations predate split response/Trace provenance.  Demo
        # Trace is controlled by AgentProof; all other target-provided Trace is
        # conservatively capped at self-reported E1.
        target_trace_evidence_level = (
            "E3"
            if target.adapter_type == "DEMO"
            else "E1"
            if target_validation.get("trace_available") is True
            else "E0"
        )
    frozen_snapshot = {
        "schema_version": "agentproof.run-snapshot.v1",
        "golden_set_checksum": golden.checksum,
        "golden_set_version_id": str(golden.id),
        "spec_checksum": spec.checksum if spec else None,
        "spec_version_id": str(spec.id) if spec else None,
        "rubric_version_id": str(rubric.id) if rubric else None,
        "rubric_checksum": rubric.checksum if rubric else None,
        "target_version_id": str(target_version.id),
        "target_config_sha256": canonical_sha256(target_version.config),
        "target_secret_ref_configured": target_version.secret_ref is not None,
        "target_secret_ref_sha256": (
            canonical_sha256(target_version.secret_ref)
            if target_version.secret_ref is not None
            else None
        ),
        "target_build_sha": target_version.build_sha,
        "target_image_digest": target_version.config.get("image_digest"),
        "target_model_name": target_version.config.get("model_name"),
        "target_prompt_version": target_version.config.get("prompt_version"),
        "target_data_version": target_version.config.get("data_version"),
        "target_tool_version": target_version.config.get("tool_version"),
        "random_seed": target_version.config.get("random_seed"),
        "selected_case_stable_keys": [case.stable_key for case in cases],
        "case_contract_sha256": {
            case.stable_key: case_contract_checksum(case)
            for case in cases
        },
        "fixture_hashes": {
            case.stable_key: dict(case.fixtures.get("sha256", {}))
            if isinstance(case.fixtures, dict)
            else {}
            for case in cases
        },
        "endpoint_fingerprint": target_version.endpoint_fingerprint,
        "target_evidence_level": target_version.last_validation.get(
            "evidence_level",
            "E3" if target.adapter_type == "DEMO" else "E1",
        ),
        "target_trace_evidence_level": target_trace_evidence_level,
        "rule_engine_version": "builtin-v1",
        "judge": judge_snapshot,
        "agentproof_code_sha": settings.agentproof_code_sha,
        "agentproof_image_digest": settings.agentproof_image_digest,
        "stage_version": "execute_case-day3-v1",
    }
    if bundled_demo_provenance is not None:
        frozen_snapshot["bundled_demo_provenance"] = (
            bundled_demo_provenance.model_dump(mode="json")
        )
    if bundled_demo_continuation is not None:
        frozen_snapshot["bundled_demo_continuation"] = (
            bundled_demo_continuation.model_dump(mode="json")
        )
    if bundled_demo_experience is not None:
        frozen_snapshot["bundled_demo_experience"] = (
            bundled_demo_experience.model_dump(mode="json")
        )
    frozen_snapshot["harness_comparability"] = {
        "mode": command.mode,
        "limits": limits,
        "gate_policy": gate_policy,
        "rule_engine_version": frozen_snapshot["rule_engine_version"],
        "judge": judge_snapshot,
        "agentproof_code_sha": frozen_snapshot["agentproof_code_sha"],
        "agentproof_image_digest": frozen_snapshot["agentproof_image_digest"],
        "stage_version": frozen_snapshot["stage_version"],
        "target_evidence_level": frozen_snapshot["target_evidence_level"],
        "target_trace_evidence_level": frozen_snapshot[
            "target_trace_evidence_level"
        ],
        "bundled_demo_provenance": frozen_snapshot.get("bundled_demo_provenance"),
    }
    if creation_overrides is not None:
        frozen_snapshot["manual_retry"] = {
            "schema_version": "agentproof.manual-retry.v1",
            "source_run_id": str(creation_overrides.retry_of_run_id),
            "selection_basis": "frozen_effective_verdict",
            "eligible_effective_outcomes": sorted(RETRYABLE_EFFECTIVE_OUTCOMES),
            "selected_case_count": len(cases),
        }
    if internal_case_selection is not None:
        frozen_snapshot["guided_case_selection"] = {
            **internal_case_selection.idempotency_payload(),
            "selected_case_stable_keys": [case.stable_key for case in cases],
        }
        frozen_snapshot["harness_comparability"]["guided_case_selection"] = (
            frozen_snapshot["guided_case_selection"]
        )
    if baseline is not None and internal_case_selection is not None:
        if baseline_document is None:
            raise RunPreconditionError(
                "guided baseline is missing its checksum-valid Report v0.2"
            )
        _validate_internal_guided_baseline_comparability(
            baseline=baseline,
            baseline_document=baseline_document,
            golden=golden,
            internal_case_selection=internal_case_selection,
            cases=cases,
            prospective_snapshot=frozen_snapshot,
        )
    run = EvaluationRun(
        project_id=project.id,
        golden_set_version_id=golden.id,
        target_version_id=target_version.id,
        baseline_run_id=baseline.id if baseline else None,
        retry_of_run_id=(
            creation_overrides.retry_of_run_id
            if creation_overrides is not None
            else None
        ),
        state=EvaluationRunState.CREATED.value,
        mode=command.mode,
        limits=limits,
        gate_policy=gate_policy,
        frozen_snapshot=frozen_snapshot,
        summary={},
    )
    session.add(run)
    session.flush()
    append_audit(
        session,
        workspace_id=project.workspace_id,
        actor_type=actor_type,
        actor_id=actor_id,
        action=(
            "run.retry_created" if creation_overrides is not None else "run.created"
        ),
        entity_type="evaluation_run",
        entity_id=run.id,
        after_state=run.state,
        request_id=request_id,
        details={
            "golden_set_version_id": str(golden.id),
            "target_version_id": str(target_version.id),
            "selected_case_count": len(cases),
            **(
                {
                    "evaluation_scope": internal_case_selection.evaluation_scope,
                    "golden_case_count": internal_case_selection.golden_case_count,
                    "selected_case_ids": sorted(
                        str(case_id)
                        for case_id in internal_case_selection.selected_case_ids
                    ),
                }
                if internal_case_selection is not None
                else {}
            ),
            "budget_metric": limits["budget_metric"],
            "budget_units": limits["budget_units"],
            "judge_calibration_status": calibration_status,
            "judge_calibration_sha256": calibration_sha256,
            "retry_of_run_id": (
                str(creation_overrides.retry_of_run_id)
                if creation_overrides is not None
                else None
            ),
        },
    )

    previous = EvaluationRunState(run.state)
    run.state = transition_run(previous, EvaluationRunState.QUEUED).value
    run.enqueued_at = datetime.now(UTC)
    append_audit(
        session,
        workspace_id=project.workspace_id,
        actor_type=actor_type,
        actor_id=actor_id,
        action="run.queued",
        entity_type="evaluation_run",
        entity_id=run.id,
        before_state=previous.value,
        after_state=run.state,
        request_id=request_id,
    )

    jobs: list[Job] = []
    executions: list[CaseExecution] = []
    for case in cases:
        execution = CaseExecution(
            run_id=run.id,
            test_case_id=case.id,
            processing_state=CaseExecutionState.PENDING.value,
            outcome=None,
            canonical_result={},
            tool_calls=[],
            retrieved_documents=[],
            usage={},
            delivery_status=DeliveryStatus.NOT_SENT.value,
        )
        session.add(execution)
        session.flush()
        executions.append(execution)
        append_audit(
            session,
            workspace_id=project.workspace_id,
            actor_type="SYSTEM",
            actor_id="run-dispatcher",
            action="case_execution.created",
            entity_type="case_execution",
            entity_id=execution.id,
            after_state=execution.processing_state,
            request_id=request_id,
            details={"run_id": str(run.id), "stable_key": case.stable_key},
        )

        stage_version = "execute_case-day3-v1"
        dedupe_key = hashlib.sha256(
            f"{run.id}:{case.id}:execute_case:{stage_version}".encode("utf-8")
        ).hexdigest()
        job = Job(
            workspace_id=project.workspace_id,
            run_id=run.id,
            kind="execute_case",
            payload_json={
                "run_id": str(run.id),
                "test_case_id": str(case.id),
                "case_execution_id": str(execution.id),
                "stable_key": case.stable_key,
                "stage_version": stage_version,
            },
            state=JobState.READY.value,
            dedupe_key=dedupe_key,
            priority=100,
            attempt_count=0,
            max_attempts=2,
        )
        session.add(job)
        session.flush()
        jobs.append(job)
        append_audit(
            session,
            workspace_id=project.workspace_id,
            actor_type="SYSTEM",
            actor_id="run-dispatcher",
            action="job.created",
            entity_type="job",
            entity_id=job.id,
            after_state=job.state,
            request_id=request_id,
            details={"kind": job.kind, "run_id": str(run.id)},
        )

    append_run_event(
        session,
        run=run,
        event_type="run.queued",
        data={
            "state": run.state,
            "selected_case_count": len(executions),
            "completed_case_count": 0,
        },
    )

    session.flush()
    response = {
        "id": str(run.id),
        "state": run.state,
        "project_id": str(run.project_id),
        "golden_set_version_id": str(run.golden_set_version_id),
        "target_version_id": str(run.target_version_id),
        "baseline_run_id": str(run.baseline_run_id) if run.baseline_run_id else None,
        "retry_of_run_id": str(run.retry_of_run_id) if run.retry_of_run_id else None,
        "job_ids": [str(job.id) for job in jobs],
        "case_execution_ids": [str(execution.id) for execution in executions],
        "created_at": run.created_at.isoformat(),
    }
    save_response(
        session,
        workspace_id=project.workspace_id,
        route_key=route_key,
        idempotency_key=idempotency_key,
        request_hash=request_hash,
        status_code=202,
        body=response,
    )
    return CreateRunResult(response=response, replayed=False)


def retry_failed_run(
    session: Session,
    *,
    run_id: uuid.UUID,
    idempotency_key: str,
    actor_id: str,
    request_id: str | None,
    runtime_settings: Settings | None = None,
) -> CreateRunResult:
    """Create one immutable child Run for retry-safe failed source cases.

    A manual retry never reopens or mutates the completed source Run. It reuses
    the immutable Golden/Target versions while freezing the runtime that will
    actually execute the child Run. Outcomes with ambiguous delivery are
    deliberately excluded because replaying a possibly delivered side effect
    would be unsafe.
    """

    source = session.scalar(
        select(EvaluationRun)
        .where(EvaluationRun.id == run_id)
        .with_for_update()
    )
    if source is None:
        raise RunNotFoundError("run not found")
    project = session.get(Project, source.project_id)
    if project is None:
        raise RunPreconditionError("run project not found")

    route_key = f"POST /v1/runs/{source.id}/retry"
    payload: dict[str, Any] = {}
    request_hash = canonical_request_hash(payload)
    stored = find_stored_response(
        session,
        workspace_id=project.workspace_id,
        route_key=route_key,
        idempotency_key=idempotency_key,
        request_hash=request_hash,
    )
    if stored is not None:
        return CreateRunResult(response=stored.body, replayed=True)

    if source.state != EvaluationRunState.COMPLETED.value:
        raise RunPreconditionError("only a COMPLETED Run can retry failed cases")
    if source.retry_of_run_id is not None:
        raise RunPreconditionError("a manual retry Run cannot be retried again")
    if session.scalar(
        select(EvaluationRun.id).where(EvaluationRun.retry_of_run_id == source.id)
    ) is not None:
        raise RunPreconditionError("this Run already has a manual retry")

    _validate_baseline_report_evidence(
        session,
        baseline=source,
        project=project,
    )
    eligible_keys = load_retryable_case_stable_keys(session, source)
    eligible_case_ids = tuple(
        row.test_case_id
        for row in session.execute(
            select(CaseExecution.test_case_id, TestCase.stable_key)
            .join(TestCase, TestCase.id == CaseExecution.test_case_id)
            .where(
                CaseExecution.run_id == source.id,
                CaseExecution.processing_state == CaseExecutionState.TERMINAL.value,
            )
            .order_by(TestCase.stable_key)
        )
        if row.stable_key in eligible_keys
    )
    if not eligible_case_ids:
        raise RunPreconditionError("Run has no retry-safe failed cases")

    judge_value = source.frozen_snapshot.get("judge")
    judge_enabled = (
        bool(judge_value.get("enabled")) if isinstance(judge_value, dict) else False
    )
    try:
        command = RunCreate(
            golden_set_version_id=source.golden_set_version_id,
            target_version_id=source.target_version_id,
            baseline_run_id=source.id,
            mode=source.mode,
            enable_judge=judge_enabled,
            limits=dict(source.limits),
            gate_policy=dict(source.gate_policy),
        )
    except ValueError as exc:
        raise RunPreconditionError("source Run has an invalid frozen command") from exc

    return create_run(
        session,
        project_id=project.id,
        command=command,
        idempotency_key=idempotency_key,
        actor_id=actor_id,
        request_id=request_id,
        runtime_settings=runtime_settings,
        creation_overrides=RunCreationOverrides(
            route_key=route_key,
            request_payload=payload,
            selected_case_ids=eligible_case_ids,
            retry_of_run_id=source.id,
        ),
    )
