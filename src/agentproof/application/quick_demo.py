from __future__ import annotations

import uuid
from dataclasses import dataclass

from sqlalchemy import select
from sqlalchemy.orm import Session

from agentproof.api.schemas.runs import GatePolicyInput, RunCreate, RunLimits
from agentproof.application.create_run import RunPreconditionError, create_run
from agentproof.application.sample_report import (
    ReusableBundledDemoRecipe,
    load_reusable_bundled_demo_recipe,
)
from agentproof.config import Settings
from agentproof.domain.demo_provenance import (
    BundledDemoContinuation,
    BundledDemoExperience,
    BundledDemoProvenance,
)
from agentproof.infrastructure.artifacts import LocalArtifactStore
from agentproof.infrastructure.audit import append_audit
from agentproof.infrastructure.db.models import AuditLog, EvaluationRun, Project
from agentproof.infrastructure.idempotency import (
    IdempotencyConflictError,
    canonical_request_hash,
    find_stored_response,
    save_response,
)
from agentproof.security.identifiers import (
    OpaqueIdentifierError,
    validate_opaque_identifier,
)


QUICK_DEMO_ACTOR_ID = "quick-demo-ui"
QUICK_DEMO_ROUTE_KEY = "POST /ui/quick-demo/start"
QUICK_DEMO_BASELINE_RUN_ROUTE_KEY = "INTERNAL quick-demo baseline Run"


class QuickDemoError(ValueError):
    """The browser quick Demo could not satisfy its trusted preconditions."""


@dataclass(frozen=True, slots=True)
class QuickDemoStartResult:
    baseline_run_id: uuid.UUID
    replayed: bool


def resolve_quick_demo_recipe(
    session: Session,
    *,
    settings: Settings,
) -> ReusableBundledDemoRecipe | None:
    return load_reusable_bundled_demo_recipe(
        session,
        artifact_store=LocalArtifactStore(settings.artifact_root),
    )


def start_quick_demo(
    session: Session,
    *,
    generation_id: str,
    idempotency_key: str,
    settings: Settings,
    request_id: str | None,
) -> QuickDemoStartResult:
    try:
        generation = validate_opaque_identifier(
            generation_id,
            label="quick Demo generation ID",
        )
    except OpaqueIdentifierError as exc:
        raise QuickDemoError(str(exc)) from exc
    if len(generation) > 180:
        raise QuickDemoError(
            "quick Demo generation ID must be at most 180 characters"
        )

    if (
        settings.control_evaluator_mode != "template"
        or settings.judge_provider.strip().lower() != "template"
    ):
        raise QuickDemoError(
            "快速体验只允许内置 template Judge；当前配置可能触发外部调用，已安全停止。"
        )

    recipe = resolve_quick_demo_recipe(session, settings=settings)
    if recipe is None:
        raise QuickDemoError(
            "当前环境没有通过严格校验的正式合成 Demo 收据；请先由维护者完成一次正式 Human Gate 与 demo.ps1。"
        )
    project = session.get(Project, recipe.project_id)
    if project is None:
        raise QuickDemoError("verified bundled Demo Project disappeared")
    request_payload = {
        "schema_version": "agentproof.quick-demo-start.v1",
        "generation_id": generation,
        "source_fixture_sha256": recipe.source_fixture_sha256,
        "source_publication_id": str(recipe.publication_id),
        "source_publication_manifest_sha256": (
            recipe.publication_manifest_sha256
        ),
        "golden_set_version_id": str(recipe.golden_set_version_id),
        "golden_set_checksum": recipe.golden_set_checksum,
        "faulty_target_version_id": str(recipe.faulty_target_version_id),
        "good_target_version_id": str(recipe.good_target_version_id),
    }
    request_hash = canonical_request_hash(request_payload)
    try:
        stored = find_stored_response(
            session,
            workspace_id=project.workspace_id,
            route_key=QUICK_DEMO_ROUTE_KEY,
            idempotency_key=idempotency_key,
            request_hash=request_hash,
        )
    except IdempotencyConflictError as exc:
        raise QuickDemoError(str(exc)) from exc
    if stored is not None:
        try:
            baseline_id = uuid.UUID(str(stored.body["baseline_run_id"]))
        except (KeyError, TypeError, ValueError) as exc:
            raise QuickDemoError("stored quick Demo response is invalid") from exc
        baseline = session.get(EvaluationRun, baseline_id)
        if (
            baseline is None
            or baseline.project_id != recipe.project_id
            or baseline.golden_set_version_id != recipe.golden_set_version_id
            or baseline.target_version_id != recipe.faulty_target_version_id
        ):
            raise QuickDemoError("stored quick Demo Run disappeared")
        try:
            stored_provenance = BundledDemoProvenance.model_validate(
                dict(baseline.frozen_snapshot).get("bundled_demo_provenance")
            )
            stored_continuation = BundledDemoContinuation.model_validate(
                dict(baseline.frozen_snapshot).get("bundled_demo_continuation")
            )
            stored_experience = BundledDemoExperience.model_validate(
                dict(baseline.frozen_snapshot).get("bundled_demo_experience")
            )
        except ValueError as exc:
            raise QuickDemoError(
                "stored quick Demo Run provenance is invalid"
            ) from exc
        if (
            stored_provenance.generation_id != generation
            or stored_provenance.source_fixture_sha256
            != recipe.source_fixture_sha256
            or stored_continuation.generation_id != generation
            or stored_continuation.candidate_target_version_id
            != recipe.good_target_version_id
            or stored_experience.generation_id != generation
            or stored_experience.source_publication_id != recipe.publication_id
            or stored_experience.source_publication_manifest_sha256
            != recipe.publication_manifest_sha256
            or dict(baseline.frozen_snapshot).get("golden_set_checksum")
            != recipe.golden_set_checksum
        ):
            raise QuickDemoError(
                "stored quick Demo Run no longer matches its verified receipt"
            )
        return QuickDemoStartResult(baseline_run_id=baseline.id, replayed=True)

    provenance = BundledDemoProvenance(
        source_fixture_sha256=recipe.source_fixture_sha256,
        authored_case_count=10,
        repetitions=4,
        derived_case_count=40,
        generation_id=generation,
    )
    continuation = BundledDemoContinuation(
        candidate_target_version_id=recipe.good_target_version_id,
        generation_id=generation,
    )
    experience = BundledDemoExperience(
        generation_id=generation,
        source_publication_id=recipe.publication_id,
        source_publication_manifest_sha256=recipe.publication_manifest_sha256,
    )
    command = RunCreate(
        golden_set_version_id=recipe.golden_set_version_id,
        target_version_id=recipe.faulty_target_version_id,
        mode="DEMO",
        enable_judge=True,
        limits=RunLimits(
            max_cases=40,
            max_concurrency=min(5, settings.max_run_concurrency),
            case_timeout_ms=settings.default_case_timeout_ms,
            budget_units=settings.run_budget_units,
        ),
        gate_policy=GatePolicyInput(),
    )
    try:
        result = create_run(
            session,
            project_id=recipe.project_id,
            command=command,
            idempotency_key=f"quick-demo-baseline-{generation}",
            actor_id=QUICK_DEMO_ACTOR_ID,
            request_id=request_id,
            idempotency_route_key=QUICK_DEMO_BASELINE_RUN_ROUTE_KEY,
            bundled_demo_provenance=provenance,
            bundled_demo_continuation=continuation,
            bundled_demo_experience=experience,
            runtime_settings=settings,
        )
    except (RunPreconditionError, IdempotencyConflictError) as exc:
        raise QuickDemoError(
            "严格的 bundled Demo Run 前置条件未满足"
        ) from exc
    baseline_id = uuid.UUID(str(result.response["id"]))
    existing_audit = session.scalar(
        select(AuditLog).where(
            AuditLog.entity_type == "evaluation_run",
            AuditLog.entity_id == baseline_id,
            AuditLog.action == "quick_demo.started",
        )
    )
    if existing_audit is None:
        append_audit(
            session,
            workspace_id=project.workspace_id,
            actor_type="USER",
            actor_id=QUICK_DEMO_ACTOR_ID,
            action="quick_demo.started",
            entity_type="evaluation_run",
            entity_id=baseline_id,
            after_state="QUEUED",
            request_id=request_id,
            details={
                "data_classification": "fully_synthetic",
                "formal_evidence": False,
                "generation_id": generation,
                "source_fixture_sha256": recipe.source_fixture_sha256,
                "source_publication_id": str(recipe.publication_id),
                "source_publication_manifest_sha256": (
                    recipe.publication_manifest_sha256
                ),
            },
        )
    response_body = {"baseline_run_id": str(baseline_id)}
    save_response(
        session,
        workspace_id=project.workspace_id,
        route_key=QUICK_DEMO_ROUTE_KEY,
        idempotency_key=idempotency_key,
        request_hash=request_hash,
        status_code=303,
        body=response_body,
    )
    return QuickDemoStartResult(baseline_run_id=baseline_id, replayed=False)


def load_quick_demo_progress(
    session: Session,
    *,
    baseline_run_id: uuid.UUID,
) -> tuple[EvaluationRun, EvaluationRun | None]:
    baseline = session.get(EvaluationRun, baseline_run_id)
    if baseline is None or baseline.baseline_run_id is not None:
        raise QuickDemoError("quick Demo baseline Run not found")
    try:
        continuation = BundledDemoContinuation.model_validate(
            dict(baseline.frozen_snapshot).get("bundled_demo_continuation")
        )
        provenance = BundledDemoProvenance.model_validate(
            dict(baseline.frozen_snapshot).get("bundled_demo_provenance")
        )
        experience = BundledDemoExperience.model_validate(
            dict(baseline.frozen_snapshot).get("bundled_demo_experience")
        )
    except ValueError as exc:
        raise QuickDemoError("Run is not a trusted browser quick Demo") from exc
    if not (
        continuation.generation_id
        == provenance.generation_id
        == experience.generation_id
    ):
        raise QuickDemoError("quick Demo generation provenance does not match")
    raw_progress = dict(baseline.summary).get("quick_demo")
    candidate = None
    if raw_progress is not None:
        if not isinstance(raw_progress, dict):
            raise QuickDemoError("quick Demo continuation receipt is invalid")
        try:
            candidate_id = uuid.UUID(str(raw_progress["candidate_run_id"]))
        except (KeyError, TypeError, ValueError) as exc:
            raise QuickDemoError(
                "quick Demo continuation receipt is invalid"
            ) from exc
        if (
            raw_progress.get("schema_version") != continuation.schema_version
            or raw_progress.get("generation_id") != continuation.generation_id
        ):
            raise QuickDemoError("quick Demo continuation receipt does not match")
        candidate = session.get(EvaluationRun, candidate_id)
        if candidate is None:
            raise QuickDemoError("quick Demo candidate Run disappeared")
    if candidate is not None:
        try:
            candidate_experience = BundledDemoExperience.model_validate(
                dict(candidate.frozen_snapshot).get("bundled_demo_experience")
            )
            candidate_provenance = BundledDemoProvenance.model_validate(
                dict(candidate.frozen_snapshot).get("bundled_demo_provenance")
            )
        except ValueError as exc:
            raise QuickDemoError(
                "quick Demo candidate experience provenance is invalid"
            ) from exc
        if (
            candidate.project_id != baseline.project_id
            or candidate.baseline_run_id != baseline.id
            or candidate.target_version_id
            != continuation.candidate_target_version_id
            or candidate.golden_set_version_id
            != baseline.golden_set_version_id
            or candidate.mode != "DEMO"
            or dict(candidate.frozen_snapshot).get("bundled_demo_continuation")
            is not None
            or candidate_experience != experience
            or candidate_provenance != provenance
        ):
            raise QuickDemoError(
                "quick Demo candidate experience provenance does not match"
            )
    return baseline, candidate


__all__ = [
    "QuickDemoError",
    "QuickDemoStartResult",
    "load_quick_demo_progress",
    "resolve_quick_demo_recipe",
    "start_quick_demo",
]
