"""Reproducible, synthetic-only Day 7 demonstration pipeline.

The command deliberately requires an acknowledgement before it records the
maintainer review of the bundled fixture.  That review unlocks a formal Golden
Set, but it is never reused as Judge-human calibration data.  No production
target, real user record, or plaintext credential is read.
"""

from __future__ import annotations

import argparse
import asyncio
import copy
import hashlib
import hmac
import json
import re
import uuid
from collections import Counter
from pathlib import Path
from typing import Any, Sequence

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from apps.scheduler.main import scheduler_tick
from agentproof.adapters.judges import build_judge_runtime
from agentproof.api.schemas.reports import ReportShareCreate
from agentproof.api.schemas.runs import GatePolicyInput, RunCreate, RunLimits
from agentproof.application.approve_golden_set import approve_golden_set
from agentproof.application.artifacts import register_artifact
from agentproof.application.create_run import create_run
from agentproof.application.day4_processors import process_one_evaluation_job
from agentproof.application.day5_processors import process_one_day5_job
from agentproof.application.operational_metrics import summarize_token_cost
from agentproof.application.report_access import create_report_share, load_report_download
from agentproof.application.runner_processor import process_one_runner_job
from agentproof.application.sample_report import (
    BUILTIN_DEMO_CASE_COUNT,
    publish_builtin_sample_report,
)
from agentproof.config import Settings, get_settings
from agentproof.domain.checksums import canonical_sha256, golden_set_checksum
from agentproof.domain.demo_provenance import BundledDemoProvenance
from agentproof.domain.enums import (
    EvaluationRunState,
    GoldenSetState,
    TestCaseReviewState,
)
from agentproof.domain.state_machines import (
    transition_case_review,
    transition_golden_set,
)
from agentproof.infrastructure.artifacts import LocalArtifactStore
from agentproof.infrastructure.audit import append_audit
from agentproof.infrastructure.db.models import (
    AuditLog,
    CaseExecution,
    Comparison,
    EvaluationRun,
    GoldenSetVersion,
    Job,
    Project,
    Report,
    RubricVersion,
    SpecVersion,
    TestCase,
    TestCaseCapability,
)
from agentproof.infrastructure.db.session import SessionLocal
from agentproof.security.identifiers import (
    OpaqueIdentifierError,
    encode_opaque_machine_hex,
    validate_opaque_identifier,
)
from agentproof.seed_demo import DemoSeedResult, load_fixture, seed_demo
from agentproof.services.metrics import OperationalMetricsInput, compute_operational_metrics


DEMO_SYSTEM_ACTOR = "day7-demo-pipeline"
DEMO_REQUEST_ID = "day7-bundled-demo"
DAY7_GOLDEN_VERSION = "supportdesk-demo-expanded-v1"
DAY7_EVIDENCE_SCHEMA = "agentproof.day7-demo-evidence.v1"
DAY7_EXPORT_MANIFEST_SCHEMA = "agentproof.day7-export-manifest.v1"
_SHA256 = re.compile(r"^[0-9a-f]{64}$")
_SAFE_GENERATION_DIRECTORY = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")


class Day7DemoError(RuntimeError):
    """The bundled demo could not complete its declared contract."""


def fixture_review_material() -> dict[str, object]:
    """Return the exact non-secret material a maintainer must review before attesting."""

    fixture = load_fixture()
    suite = fixture.get("suite")
    cases = fixture.get("cases")
    if not isinstance(suite, dict) or not isinstance(cases, list):
        raise Day7DemoError("bundled Demo fixture review material is malformed")
    stable_keys = tuple(
        str(case.get("stable_key"))
        for case in cases
        if isinstance(case, dict) and isinstance(case.get("stable_key"), str)
    )
    if len(stable_keys) != len(cases) or len(stable_keys) != len(set(stable_keys)):
        raise Day7DemoError("bundled Demo fixture case identities are malformed")
    return {
        "schema_version": "agentproof.fixture-review-material.v1",
        "fixture_path": "fixtures/supportdesk_demo/seed_cases.json",
        "fixture_schema_version": fixture.get("schema_version"),
        "suite_version": suite.get("suite_version"),
        "data_classification": suite.get("data_classification"),
        "source_case_count": len(cases),
        "source_case_stable_keys": stable_keys,
        "canonical_fixture_sha256": canonical_sha256(fixture),
        "attestation_scope": "HUMAN_GATE",
        "not_judge_human_calibration": True,
    }


def _audit_state_change(
    session: Session,
    *,
    project: Project,
    golden: GoldenSetVersion,
    previous: GoldenSetState,
    actor_id: str,
) -> None:
    append_audit(
        session,
        workspace_id=project.workspace_id,
        actor_type="SYSTEM",
        actor_id=actor_id,
        action="golden_set.state_changed",
        entity_type="golden_set_version",
        entity_id=golden.id,
        before_state=previous.value,
        after_state=golden.state,
        request_id=DEMO_REQUEST_ID,
        details={"synthetic_demo": True, "derived_suite": DAY7_GOLDEN_VERSION},
    )


def _transition_demo_golden(
    session: Session,
    *,
    project: Project,
    golden: GoldenSetVersion,
    target: GoldenSetState,
    actor_id: str,
) -> None:
    previous = GoldenSetState(golden.state)
    golden.state = transition_golden_set(previous, target).value
    _audit_state_change(
        session,
        project=project,
        golden=golden,
        previous=previous,
        actor_id=actor_id,
    )
    session.flush()


def _expanded_golden_name(base: GoldenSetVersion, repetitions: int) -> str:
    digest = canonical_sha256(
        {
            "schema_version": DAY7_GOLDEN_VERSION,
            "base_checksum": base.checksum,
            "repetitions": repetitions,
        }
    )
    return f"supportdesk-golden-{repetitions * 10}-{digest[:12]}"


def _review_case(
    session: Session,
    *,
    project: Project,
    case: TestCase,
    actor_id: str,
    inherited_from: uuid.UUID,
) -> None:
    previous = TestCaseReviewState(case.review_status)
    case.review_status = transition_case_review(
        previous,
        TestCaseReviewState.REVIEWED,
    ).value
    append_audit(
        session,
        workspace_id=project.workspace_id,
        actor_type="HUMAN",
        actor_id=actor_id,
        action="test_case.review_status_changed",
        entity_type="test_case",
        entity_id=case.id,
        before_state=previous.value,
        after_state=case.review_status,
        request_id=DEMO_REQUEST_ID,
        details={
            "synthetic_demo": True,
            "review_basis": "version-controlled-manually-authored-fixture",
            "inherited_from_case_id": str(inherited_from),
        },
    )


def ensure_day7_golden(
    session: Session,
    *,
    seeded: DemoSeedResult,
    repetitions: int,
    acknowledge_synthetic_fixture_review: bool,
    actor_id: str,
) -> GoldenSetVersion:
    """Create an immutable 40-case derivative and enforce the explicit gate.

    The ten authored fixture cases are repeated four times only to exercise the
    queue and reporting path at the P0 batch size.  Their correlated nature is
    stored in provenance and disclosed in the generated evidence.
    """

    try:
        actor_id = validate_opaque_identifier(actor_id, label="fixture reviewer actor ID")
    except OpaqueIdentifierError as exc:
        raise Day7DemoError(str(exc)) from exc
    if repetitions < 1 or repetitions > 5:
        raise Day7DemoError("case repetitions must be between 1 and 5")
    expected_count = repetitions * 10
    if expected_count > 50:
        raise Day7DemoError("expanded demo exceeds the P0 50-case limit")
    project = session.get(Project, uuid.UUID(seeded.project_id))
    base = session.get(GoldenSetVersion, uuid.UUID(seeded.golden_set_version_id))
    if project is None or base is None or base.project_id != project.id:
        raise Day7DemoError("seeded Demo project or Golden Set is missing")
    name = _expanded_golden_name(base, repetitions)
    existing = session.scalar(
        select(GoldenSetVersion).where(
            GoldenSetVersion.project_id == project.id,
            GoldenSetVersion.name == name,
        )
    )
    if existing is not None:
        count = int(
            session.scalar(
                select(func.count())
                .select_from(TestCase)
                .where(TestCase.golden_set_version_id == existing.id)
            )
            or 0
        )
        if count != expected_count:
            raise Day7DemoError("stored expanded Golden Set has an invalid case count")
        if existing.state == GoldenSetState.APPROVED.value:
            try:
                validate_opaque_identifier(
                    str(existing.approved_by or ""),
                    label="stored fixture reviewer actor ID",
                )
            except OpaqueIdentifierError as exc:
                raise Day7DemoError(str(exc)) from exc
            return existing
        if not acknowledge_synthetic_fixture_review:
            raise Day7DemoError(
                "formal Demo run requires --acknowledge-synthetic-fixture-review"
            )
        cases = list(
            session.scalars(
                select(TestCase).where(TestCase.golden_set_version_id == existing.id)
            )
        )
        for case in cases:
            if case.review_status == TestCaseReviewState.DRAFT.value:
                inherited = case.provenance.get("derived_from_case_id")
                _review_case(
                    session,
                    project=project,
                    case=case,
                    actor_id=actor_id,
                    inherited_from=uuid.UUID(str(inherited)),
                )
        approve_golden_set(
            session,
            golden_set_version_id=existing.id,
            submitted_checksum=existing.checksum,
            actor_id=actor_id,
            request_id=DEMO_REQUEST_ID,
        )
        return existing

    spec = session.get(SpecVersion, base.spec_version_id)
    rubric = session.get(RubricVersion, base.rubric_version_id)
    if spec is None or rubric is None:
        raise Day7DemoError("seeded Demo dependencies are missing")
    base_cases = list(
        session.scalars(
            select(TestCase)
            .where(TestCase.golden_set_version_id == base.id)
            .order_by(TestCase.stable_key)
        )
    )
    if len(base_cases) != 10:
        raise Day7DemoError("Day 7 expansion requires the ten authored seed cases")
    next_version = int(
        session.scalar(
            select(func.max(GoldenSetVersion.version_no)).where(
                GoldenSetVersion.project_id == project.id
            )
        )
        or 0
    ) + 1
    golden = GoldenSetVersion(
        project_id=project.id,
        spec_version_id=base.spec_version_id,
        rubric_version_id=base.rubric_version_id,
        version_no=next_version,
        name=name,
        state=GoldenSetState.DRAFT.value,
        checksum=golden_set_checksum(
            [],
            spec_checksum=spec.checksum,
            rubric_checksum=rubric.checksum,
        ),
    )
    session.add(golden)
    session.flush()
    append_audit(
        session,
        workspace_id=project.workspace_id,
        actor_type="SYSTEM",
        actor_id="day7-demo-builder",
        action="golden_set_version.created",
        entity_type="golden_set_version",
        entity_id=golden.id,
        after_state=golden.state,
        request_id=DEMO_REQUEST_ID,
        details={
            "synthetic_demo": True,
            "base_golden_set_version_id": str(base.id),
            "base_checksum": base.checksum,
            "repetitions": repetitions,
        },
    )
    _transition_demo_golden(
        session,
        project=project,
        golden=golden,
        target=GoldenSetState.GENERATING,
        actor_id="day7-demo-builder",
    )

    base_capabilities: dict[uuid.UUID, list[uuid.UUID]] = {
        case.id: [] for case in base_cases
    }
    for case_id, capability_id in session.execute(
        select(
            TestCaseCapability.test_case_id,
            TestCaseCapability.capability_id,
        ).where(TestCaseCapability.test_case_id.in_(tuple(base_capabilities)))
    ):
        base_capabilities[case_id].append(capability_id)

    created: list[TestCase] = []
    capability_mappings: dict[str, list[str]] = {}
    for replica in range(1, repetitions + 1):
        for source in base_cases:
            stable_key = f"{source.stable_key}-r{replica}"
            task = copy.deepcopy(source.task)
            original_session = str(task.get("session_id", source.stable_key))
            task["session_id"] = f"{original_session}-r{replica}"
            task["demo_fixture_key"] = source.stable_key
            provenance = copy.deepcopy(source.provenance)
            provenance.update(
                {
                    "source": "Manual",
                    "derived_from_case_id": str(source.id),
                    "derived_from_stable_key": source.stable_key,
                    "replica_no": replica,
                    "derivation": "deterministic-correlated-demo-repetition",
                    "independent_sample": False,
                }
            )
            case = TestCase(
                golden_set_version_id=golden.id,
                stable_key=stable_key,
                suite_version=DAY7_GOLDEN_VERSION,
                mode=source.mode,
                case_type=source.case_type,
                task=task,
                fixtures=copy.deepcopy(source.fixtures),
                expected=copy.deepcopy(source.expected),
                checker_plan=copy.deepcopy(source.checker_plan),
                rubric=copy.deepcopy(source.rubric),
                severity=source.severity,
                labels=copy.deepcopy(source.labels),
                requirement_ids=copy.deepcopy(source.requirement_ids),
                provenance=provenance,
                review_status=TestCaseReviewState.DRAFT.value,
            )
            session.add(case)
            session.flush()
            created.append(case)
            capability_mappings[stable_key] = list(source.requirement_ids)
            append_audit(
                session,
                workspace_id=project.workspace_id,
                actor_type="SYSTEM",
                actor_id="day7-demo-builder",
                action="test_case.created",
                entity_type="test_case",
                entity_id=case.id,
                after_state=case.review_status,
                request_id=DEMO_REQUEST_ID,
                details={
                    "synthetic_demo": True,
                    "derived_from_case_id": str(source.id),
                    "replica_no": replica,
                },
            )
            for capability_id in base_capabilities[source.id]:
                session.add(
                    TestCaseCapability(
                        test_case_id=case.id,
                        capability_id=capability_id,
                    )
                )
            if acknowledge_synthetic_fixture_review:
                _review_case(
                    session,
                    project=project,
                    case=case,
                    actor_id=actor_id,
                    inherited_from=source.id,
                )

    session.flush()
    golden.checksum = golden_set_checksum(
        created,
        spec_checksum=spec.checksum,
        rubric_checksum=rubric.checksum,
        capability_mappings=capability_mappings,
    )
    _transition_demo_golden(
        session,
        project=project,
        golden=golden,
        target=GoldenSetState.REVIEW_REQUIRED,
        actor_id="day7-demo-builder",
    )
    if not acknowledge_synthetic_fixture_review:
        raise Day7DemoError(
            "expanded Golden Set awaits explicit synthetic fixture review acknowledgement"
        )
    approve_golden_set(
        session,
        golden_set_version_id=golden.id,
        submitted_checksum=golden.checksum,
        actor_id=actor_id,
        request_id=DEMO_REQUEST_ID,
    )
    return golden


def _create_demo_run(
    session: Session,
    *,
    seeded: DemoSeedResult,
    golden: GoldenSetVersion,
    target_version_id: str,
    settings: Settings,
    key_kind: str,
    generation_id: str,
    demo_provenance: BundledDemoProvenance,
    baseline_run_id: uuid.UUID | None = None,
) -> uuid.UUID:
    judge_runtime = build_judge_runtime(settings)
    case_count = int(
        session.scalar(
            select(func.count())
            .select_from(TestCase)
            .where(TestCase.golden_set_version_id == golden.id)
        )
        or 0
    )
    command = RunCreate(
        golden_set_version_id=golden.id,
        target_version_id=uuid.UUID(target_version_id),
        baseline_run_id=baseline_run_id,
        mode="DEMO",
        enable_judge=True,
        limits=RunLimits(
            max_cases=case_count,
            max_concurrency=min(5, settings.max_run_concurrency),
            case_timeout_ms=settings.default_case_timeout_ms,
            budget_units=settings.run_budget_units,
        ),
        gate_policy=GatePolicyInput(),
    )
    runtime_generation_sha256 = canonical_sha256(
        {
            "agentproof_code_sha": settings.agentproof_code_sha,
            "agentproof_image_digest": settings.agentproof_image_digest,
            "judge_provider": judge_runtime.provider_name,
            "judge_model": judge_runtime.model_name,
            "generation_id": generation_id,
        }
    )
    key = (
        f"day7-demo-{key_kind}-"
        f"{encode_opaque_machine_hex(golden.checksum[:16])}-"
        f"{encode_opaque_machine_hex(runtime_generation_sha256[:32])}"
    )
    result = create_run(
        session,
        project_id=uuid.UUID(seeded.project_id),
        command=command,
        idempotency_key=key,
        actor_id=DEMO_SYSTEM_ACTOR,
        request_id=DEMO_REQUEST_ID,
        actor_type="SYSTEM",
        bundled_demo_provenance=demo_provenance,
        runtime_settings=settings,
    )
    return uuid.UUID(str(result.response["id"]))


def _run_state(run_id: uuid.UUID) -> str:
    with SessionLocal() as session:
        run = session.get(EvaluationRun, run_id)
        if run is None:
            raise Day7DemoError("Demo run disappeared")
        return run.state


async def drain_demo_run(
    run_id: uuid.UUID,
    *,
    settings: Settings,
    maximum_cycles: int = 8_000,
) -> None:
    """Cooperate with Compose workers and resume from persisted queue state."""

    judge_runtime = build_judge_runtime(settings)
    terminal = {
        EvaluationRunState.COMPLETED.value,
        EvaluationRunState.CANCELLED.value,
        EvaluationRunState.FAILED.value,
    }
    idle_cycles = 0
    for _ in range(maximum_cycles):
        await asyncio.to_thread(scheduler_tick, "scheduler-day7-demo")
        state = _run_state(run_id)
        if state in terminal:
            if state != EvaluationRunState.COMPLETED.value:
                raise Day7DemoError(f"Demo run ended in {state}")
            return
        processed = await process_one_runner_job(
            owner="day7-demo-runner",
            settings=settings,
        )
        processed = (
            await process_one_evaluation_job(
                owner="day7-demo-evaluator",
                judge_runtime=judge_runtime,
            )
            or processed
        )
        processed = (
            await process_one_day5_job(
                owner="day7-demo-control",
                settings=settings,
            )
            or processed
        )
        if processed:
            idle_cycles = 0
        else:
            idle_cycles += 1
            await asyncio.sleep(min(0.25, 0.01 * idle_cycles))
    raise Day7DemoError("Demo run did not complete within the bounded drain loop")


def _usage_totals(executions: list[CaseExecution]) -> dict[str, Any]:
    return summarize_token_cost(
        execution.usage if isinstance(execution.usage, dict) else {}
        for execution in executions
    ).model_dump(mode="json")


def _run_evidence(session: Session, run_id: uuid.UUID) -> dict[str, Any]:
    run = session.get(EvaluationRun, run_id)
    if run is None:
        raise Day7DemoError("Demo run is missing while exporting evidence")
    executions = list(
        session.scalars(
            select(CaseExecution)
            .where(CaseExecution.run_id == run.id)
            .order_by(CaseExecution.id)
        )
    )
    terminal_count = sum(item.processing_state == "TERMINAL" for item in executions)
    metadata_count = sum(
        item.processing_state == "TERMINAL"
        and item.trace_id is not None
        and item.latency_ms is not None
        and isinstance(item.usage, dict)
        and isinstance(item.usage.get("input_tokens"), int)
        and isinstance(item.usage.get("output_tokens"), int)
        for item in executions
    )
    operational = compute_operational_metrics(
        OperationalMetricsInput(
            scheduled_case_executions=len(executions),
            terminal_case_executions=terminal_count,
            results_with_required_trace_metadata=metadata_count,
            total_results=terminal_count,
        )
    )
    return {
        "run_id": str(run.id),
        "state": run.state,
        "mode": run.mode,
        "scheduled_case_count": len(executions),
        "terminal_case_count": terminal_count,
        "outcome_counts": dict(sorted(Counter(item.outcome for item in executions).items())),
        "usage_totals": _usage_totals(executions),
        "operational_metrics": operational.model_dump(mode="json"),
        "frozen_snapshot_sha256": canonical_sha256(run.frozen_snapshot),
        "created_at": run.created_at.isoformat(),
        "updated_at": run.updated_at.isoformat(),
    }


def _collect_report_artifacts(
    session: Session,
    *,
    report: Report,
    label: str,
    artifact_store: LocalArtifactStore,
) -> tuple[dict[str, Any], dict[str, bytes]]:
    files: dict[str, Any] = {}
    contents: dict[str, bytes] = {}
    for format_name in ("json", "html", "csv"):
        download = load_report_download(
            session,
            report_id=report.id,
            download_format=format_name,  # type: ignore[arg-type]
            artifact_store=artifact_store,
        )
        filename = f"{label}-report.{format_name}"
        contents[filename] = download.content
        files[format_name] = {
            "path": filename,
            "sha256": hashlib.sha256(download.content).hexdigest(),
            "size_bytes": len(download.content),
        }
    return files, contents


def _generation_directory_name(generation_id: str) -> str:
    if (
        not _SAFE_GENERATION_DIRECTORY.fullmatch(generation_id)
        or generation_id in {".", ".."}
        or generation_id.endswith(".")
    ):
        raise Day7DemoError(
            "Demo evidence generation ID must also be a safe filesystem component "
            "using letters, digits, dot, underscore, or hyphen"
        )
    return generation_id


def _json_bytes(value: object) -> bytes:
    return (
        json.dumps(value, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
    ).encode("utf-8")


def _validated_bundle_filename(value: object) -> str:
    if (
        not isinstance(value, str)
        or not value
        or value in {".", ".."}
        or Path(value).name != value
        or "/" in value
        or "\\" in value
    ):
        raise Day7DemoError("Demo export manifest contains an unsafe file path")
    return value


def _is_link_or_reparse_point(path: Path) -> bool:
    if path.is_symlink():
        return True
    is_junction = getattr(path, "is_junction", None)
    return bool(callable(is_junction) and is_junction())


def _require_safe_bundle_directory(
    path: Path,
    *,
    output_root: Path,
    label: str,
) -> Path:
    if _is_link_or_reparse_point(path):
        raise Day7DemoError(f"Demo export {label} must not be a symlink or reparse point")
    if not path.exists() or not path.is_dir():
        raise Day7DemoError(f"Demo export {label} must be a regular directory")
    resolved = path.resolve()
    if not resolved.is_relative_to(output_root):
        raise Day7DemoError(f"Demo export {label} escapes the configured output root")
    return resolved


def verify_demo_export_bundle(bundle_root: Path) -> dict[str, Any]:
    """Verify one immutable Day 7 export bundle and return its evidence payload."""

    unresolved_bundle_root = bundle_root.absolute()
    if _is_link_or_reparse_point(unresolved_bundle_root):
        raise Day7DemoError(
            "Demo export bundle directory must not be a symlink or reparse point"
        )
    if _is_link_or_reparse_point(unresolved_bundle_root.parent):
        raise Day7DemoError(
            "Demo export generation directory must not be a symlink or reparse point"
        )
    bundle_root = unresolved_bundle_root.resolve()
    if not bundle_root.is_dir():
        raise Day7DemoError("Demo export bundle must be a regular directory")
    manifest_path = bundle_root / "manifest.json"
    try:
        manifest_document = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise Day7DemoError("Demo export manifest is missing or invalid") from exc
    if (
        not isinstance(manifest_document, dict)
        or set(manifest_document) != {"manifest", "manifest_sha256", "files"}
    ):
        raise Day7DemoError("Demo export manifest must be an object")
    manifest = manifest_document.get("manifest")
    manifest_sha256 = manifest_document.get("manifest_sha256")
    files = manifest_document.get("files")
    if (
        not isinstance(manifest, dict)
        or manifest.get("schema_version") != DAY7_EXPORT_MANIFEST_SCHEMA
        or not isinstance(manifest_sha256, str)
        or not _SHA256.fullmatch(manifest_sha256)
        or not isinstance(files, dict)
        or not files
    ):
        raise Day7DemoError("Demo export manifest contract is invalid")
    if not hmac.compare_digest(canonical_sha256(manifest), manifest_sha256):
        raise Day7DemoError("Demo export manifest checksum does not match its content")
    if bundle_root.name != manifest_sha256:
        raise Day7DemoError("Demo export directory does not match its manifest checksum")
    generation_id = manifest.get("generation_id")
    if (
        not isinstance(generation_id, str)
        or bundle_root.parent.name != _generation_directory_name(generation_id)
    ):
        raise Day7DemoError("Demo export directory does not match its generation ID")

    expected_names = {"manifest.json"}
    for raw_name, raw_metadata in files.items():
        filename = _validated_bundle_filename(raw_name)
        if filename == "manifest.json" or not isinstance(raw_metadata, dict):
            raise Day7DemoError("Demo export file metadata is invalid")
        digest = raw_metadata.get("sha256")
        size_bytes = raw_metadata.get("size_bytes")
        if (
            not isinstance(digest, str)
            or not _SHA256.fullmatch(digest)
            or isinstance(size_bytes, bool)
            or not isinstance(size_bytes, int)
            or size_bytes < 0
        ):
            raise Day7DemoError("Demo export file checksum metadata is invalid")
        path = bundle_root / filename
        if path.is_symlink() or not path.is_file():
            raise Day7DemoError("Demo export file is missing or is not a regular file")
        try:
            content = path.read_bytes()
        except OSError as exc:
            raise Day7DemoError("Demo export file could not be read") from exc
        if len(content) != size_bytes or not hmac.compare_digest(
            hashlib.sha256(content).hexdigest(), digest
        ):
            raise Day7DemoError("Demo export file checksum verification failed")
        expected_names.add(filename)

    actual_names: set[str] = set()
    try:
        for item in bundle_root.iterdir():
            if item.is_symlink() or not item.is_file():
                raise Day7DemoError(
                    "Demo export bundle contains an unexpected non-regular entry"
                )
            actual_names.add(item.name)
    except OSError as exc:
        raise Day7DemoError("Demo export bundle could not be enumerated") from exc
    if actual_names != expected_names:
        raise Day7DemoError("Demo export bundle contains unlisted files")

    evidence_metadata = files.get("day7-demo-evidence.json")
    if not isinstance(evidence_metadata, dict):
        raise Day7DemoError("Demo export manifest does not list its evidence payload")
    try:
        evidence = json.loads(
            (bundle_root / "day7-demo-evidence.json").read_text(encoding="utf-8")
        )
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise Day7DemoError("Demo evidence payload is invalid") from exc
    if not isinstance(evidence, dict):
        raise Day7DemoError("Demo evidence payload must be an object")
    export_metadata = evidence.get("export_bundle")
    if (
        not isinstance(export_metadata, dict)
        or export_metadata.get("manifest_schema_version")
        != DAY7_EXPORT_MANIFEST_SCHEMA
        or export_metadata.get("manifest_sha256") != manifest_sha256
        or export_metadata.get("manifest_path") != "manifest.json"
        or export_metadata.get("evidence_path") != "day7-demo-evidence.json"
        or export_metadata.get("generation_directory") != generation_id
        or export_metadata.get("evidence_payload_sha256")
        != manifest.get("evidence_payload_sha256")
        or evidence.get("generation_id") != generation_id
    ):
        raise Day7DemoError("Demo evidence is not bound to its export manifest")
    evidence_payload = dict(evidence)
    evidence_payload.pop("export_bundle", None)
    if not hmac.compare_digest(
        canonical_sha256(evidence_payload),
        str(manifest.get("evidence_payload_sha256", "")),
    ):
        raise Day7DemoError("Demo evidence payload checksum verification failed")

    report_files = evidence.get("report_files")
    if not isinstance(report_files, dict):
        raise Day7DemoError("Demo evidence report file metadata is invalid")
    for side in ("baseline", "candidate"):
        side_files = report_files.get(side)
        if not isinstance(side_files, dict):
            raise Day7DemoError("Demo evidence report file metadata is incomplete")
        for format_name in ("json", "html", "csv"):
            metadata = side_files.get(format_name)
            if not isinstance(metadata, dict):
                raise Day7DemoError("Demo evidence report file metadata is incomplete")
            filename = _validated_bundle_filename(metadata.get("path"))
            if files.get(filename) != {
                "sha256": metadata.get("sha256"),
                "size_bytes": metadata.get("size_bytes"),
            }:
                raise Day7DemoError(
                    "Demo evidence report metadata does not match its export manifest"
                )
    return evidence


def _persist_demo_export_bundle(
    *,
    output_root: Path,
    generation_id: str,
    evidence: dict[str, Any],
    report_contents: dict[str, bytes],
) -> dict[str, Any]:
    generation_directory = _generation_directory_name(generation_id)
    if (
        evidence.get("schema_version") != DAY7_EVIDENCE_SCHEMA
        or evidence.get("generation_id") != generation_id
        or not isinstance(evidence.get("report_files"), dict)
    ):
        raise Day7DemoError("Demo evidence does not match its requested generation")
    report_files = evidence["report_files"]
    expected_report_names: set[str] = set()
    for side in ("baseline", "candidate"):
        side_files = report_files.get(side)
        if not isinstance(side_files, dict):
            raise Day7DemoError("Demo evidence report file metadata is incomplete")
        for format_name in ("json", "html", "csv"):
            metadata = side_files.get(format_name)
            if not isinstance(metadata, dict):
                raise Day7DemoError("Demo evidence report file metadata is incomplete")
            filename = _validated_bundle_filename(metadata.get("path"))
            content = report_contents.get(filename)
            if (
                content is None
                or metadata.get("sha256") != hashlib.sha256(content).hexdigest()
                or metadata.get("size_bytes") != len(content)
            ):
                raise Day7DemoError(
                    "Demo report content does not match its evidence checksum metadata"
                )
            expected_report_names.add(filename)
    if set(report_contents) != expected_report_names:
        raise Day7DemoError("Demo export contains unlisted report content")

    evidence_payload_sha256 = canonical_sha256(evidence)
    manifest = {
        "schema_version": DAY7_EXPORT_MANIFEST_SCHEMA,
        "generation_id": generation_id,
        "evidence_schema_version": DAY7_EVIDENCE_SCHEMA,
        "evidence_payload_sha256": evidence_payload_sha256,
        "report_files": evidence["report_files"],
    }
    manifest_sha256 = canonical_sha256(manifest)
    persisted_evidence = {
        **evidence,
        "export_bundle": {
            "manifest_schema_version": DAY7_EXPORT_MANIFEST_SCHEMA,
            "manifest_sha256": manifest_sha256,
            "manifest_path": "manifest.json",
            "evidence_path": "day7-demo-evidence.json",
            "generation_directory": generation_directory,
            "evidence_payload_sha256": evidence_payload_sha256,
        },
    }
    file_contents = {
        **report_contents,
        "day7-demo-evidence.json": _json_bytes(persisted_evidence),
    }
    manifest_files = {
        filename: {
            "sha256": hashlib.sha256(content).hexdigest(),
            "size_bytes": len(content),
        }
        for filename, content in sorted(file_contents.items())
    }
    manifest_document = {
        "manifest": manifest,
        "manifest_sha256": manifest_sha256,
        "files": manifest_files,
    }
    manifest_bytes = _json_bytes(manifest_document)

    output_root = output_root.resolve()
    output_root.mkdir(parents=True, exist_ok=True)
    if _is_link_or_reparse_point(output_root) or not output_root.is_dir():
        raise Day7DemoError("Demo export output root must be a regular directory")
    generation_path = output_root / generation_directory
    if _is_link_or_reparse_point(generation_path):
        raise Day7DemoError(
            "Demo export generation directory must not be a symlink or reparse point"
        )
    if generation_path.exists() and not generation_path.is_dir():
        raise Day7DemoError("Demo export generation path is not a directory")
    generation_path.mkdir(exist_ok=True)
    generation_root = _require_safe_bundle_directory(
        generation_path,
        output_root=output_root,
        label="generation directory",
    )
    bundle_path = generation_root / manifest_sha256
    if _is_link_or_reparse_point(bundle_path):
        raise Day7DemoError(
            "Demo export bundle directory must not be a symlink or reparse point"
        )
    if bundle_path.exists() and not bundle_path.is_dir():
        raise Day7DemoError("Demo export bundle path is not a directory")
    if bundle_path.exists():
        bundle_root = _require_safe_bundle_directory(
            bundle_path,
            output_root=output_root,
            label="bundle directory",
        )
        existing = verify_demo_export_bundle(bundle_root)
        if existing != persisted_evidence:
            raise Day7DemoError(
                "existing Demo export bundle does not match this generation"
            )
        return existing
    try:
        bundle_path.mkdir()
        bundle_root = _require_safe_bundle_directory(
            bundle_path,
            output_root=output_root,
            label="bundle directory",
        )
        for filename, content in sorted(file_contents.items()):
            with (bundle_root / filename).open("xb") as handle:
                handle.write(content)
        with (bundle_root / "manifest.json").open("xb") as handle:
            handle.write(manifest_bytes)
    except OSError as exc:
        raise Day7DemoError(
            "Demo export could not be written without overwriting existing evidence"
        ) from exc
    verified = verify_demo_export_bundle(bundle_root)
    if verified != persisted_evidence:
        raise Day7DemoError("persisted Demo export differs from the generated evidence")
    return verified


def _register_demo_export_bundle(
    *,
    evidence: dict[str, Any],
    output_root: Path,
    settings: Settings,
) -> None:
    export_metadata = evidence.get("export_bundle")
    if not isinstance(export_metadata, dict):
        raise Day7DemoError("verified Demo evidence lacks export metadata")
    generation_id = str(evidence.get("generation_id", ""))
    generation_directory = _generation_directory_name(generation_id)
    manifest_sha256 = str(export_metadata.get("manifest_sha256", ""))
    if not _SHA256.fullmatch(manifest_sha256):
        raise Day7DemoError("verified Demo evidence has an invalid manifest checksum")
    resolved_output_root = output_root.resolve()
    generation_root = _require_safe_bundle_directory(
        resolved_output_root / generation_directory,
        output_root=resolved_output_root,
        label="generation directory",
    )
    bundle_root = _require_safe_bundle_directory(
        generation_root / manifest_sha256,
        output_root=resolved_output_root,
        label="bundle directory",
    )
    verified = verify_demo_export_bundle(bundle_root)
    if verified != evidence:
        raise Day7DemoError("Demo export changed before Artifact registration")
    evidence_path = bundle_root / "day7-demo-evidence.json"
    manifest_path = bundle_root / "manifest.json"
    evidence_bytes = evidence_path.read_bytes()
    manifest_bytes = manifest_path.read_bytes()
    artifact_store = LocalArtifactStore(settings.artifact_root)
    stored_evidence = artifact_store.put_bytes(
        kind="day7-demo-evidence",
        content=evidence_bytes,
        mime_type="application/json; charset=utf-8",
    )
    stored_manifest = artifact_store.put_bytes(
        kind="day7-demo-export-manifest",
        content=manifest_bytes,
        mime_type="application/json; charset=utf-8",
    )
    with SessionLocal.begin() as session:
        candidate_report = session.get(
            Report,
            uuid.UUID(str(evidence["candidate"]["report_id"])),
        )
        if candidate_report is None:
            raise Day7DemoError("Demo candidate Report disappeared before export audit")
        evidence_artifact = register_artifact(
            session,
            workspace_id=candidate_report.workspace_id,
            stored=stored_evidence,
            artifact_store=artifact_store,
            actor_id=DEMO_SYSTEM_ACTOR,
            actor_type="SYSTEM",
            request_id=DEMO_REQUEST_ID,
            retention_days=settings.content_retention_days,
        )
        manifest_artifact = register_artifact(
            session,
            workspace_id=candidate_report.workspace_id,
            stored=stored_manifest,
            artifact_store=artifact_store,
            actor_id=DEMO_SYSTEM_ACTOR,
            actor_type="SYSTEM",
            request_id=DEMO_REQUEST_ID,
            retention_days=settings.content_retention_days,
        )
        audit_details = {
            "generation_id": generation_id,
            "manifest_sha256": manifest_sha256,
            "bundle_relative_path": f"{generation_directory}/{manifest_sha256}",
            "evidence_artifact_id": str(evidence_artifact.id),
            "evidence_sha256": evidence_artifact.sha256,
            "manifest_artifact_id": str(manifest_artifact.id),
            "manifest_file_sha256": manifest_artifact.sha256,
        }
        existing_audits = list(
            session.scalars(
                select(AuditLog).where(
                    AuditLog.entity_type == "day7_demo_export_bundle",
                    AuditLog.entity_id == candidate_report.id,
                    AuditLog.action == "day7_demo.export_bundle_registered",
                )
            )
        )
        if existing_audits:
            if (
                len(existing_audits) != 1
                or existing_audits[0].actor_type != "SYSTEM"
                or existing_audits[0].actor_id != DEMO_SYSTEM_ACTOR
                or existing_audits[0].details != audit_details
            ):
                raise Day7DemoError(
                    "stored Demo export audit does not match the verified bundle"
                )
        else:
            append_audit(
                session,
                workspace_id=candidate_report.workspace_id,
                actor_type="SYSTEM",
                actor_id=DEMO_SYSTEM_ACTOR,
                action="day7_demo.export_bundle_registered",
                entity_type="day7_demo_export_bundle",
                entity_id=candidate_report.id,
                request_id=DEMO_REQUEST_ID,
                details=audit_details,
            )


def export_demo_evidence(
    *,
    seeded: DemoSeedResult,
    golden: GoldenSetVersion,
    baseline_run_id: uuid.UUID,
    candidate_run_id: uuid.UUID,
    generation_id: str,
    demo_provenance: BundledDemoProvenance,
    settings: Settings,
    output_root: Path,
) -> tuple[dict[str, Any], str]:
    output_root = output_root.resolve()
    output_root.mkdir(parents=True, exist_ok=True)
    artifact_store = LocalArtifactStore(settings.artifact_root)
    judge_runtime = build_judge_runtime(settings)
    with SessionLocal.begin() as session:
        baseline_run = session.get(EvaluationRun, baseline_run_id)
        candidate_run = session.get(EvaluationRun, candidate_run_id)
        if baseline_run is None or candidate_run is None:
            raise Day7DemoError("completed Demo is missing its persisted Runs")
        for label, run in (("baseline", baseline_run), ("candidate", candidate_run)):
            frozen_judge = run.frozen_snapshot.get("judge")
            if (
                run.frozen_snapshot.get("agentproof_code_sha")
                != settings.agentproof_code_sha
                or run.frozen_snapshot.get("agentproof_image_digest")
                != settings.agentproof_image_digest
                or run.frozen_snapshot.get("bundled_demo_provenance")
                != demo_provenance.model_dump(mode="json")
                or run.frozen_snapshot.get("bundled_demo_experience") is not None
                or run.frozen_snapshot.get("bundled_demo_continuation") is not None
                or not isinstance(frozen_judge, dict)
                or frozen_judge.get("provider") != judge_runtime.provider_name
                or frozen_judge.get("model") != judge_runtime.model_name
            ):
                raise Day7DemoError(
                    f"{label} Run provenance does not match the current code/image runtime"
                )
        baseline_report = session.scalar(
            select(Report).where(Report.run_id == baseline_run_id)
        )
        candidate_report = session.scalar(
            select(Report).where(Report.run_id == candidate_run_id)
        )
        comparison = session.scalar(
            select(Comparison).where(Comparison.candidate_run_id == candidate_run_id)
        )
        if baseline_report is None or candidate_report is None or comparison is None:
            raise Day7DemoError("completed Demo is missing Report or Comparison records")
        case_count = len(
            list(
                session.scalars(
                    select(TestCase.id).where(
                        TestCase.golden_set_version_id == golden.id
                    )
                )
            )
        )
        publication = (
            publish_builtin_sample_report(
                session,
                report_id=candidate_report.id,
                artifact_store=artifact_store,
                agentproof_code_sha=settings.agentproof_code_sha,
                agentproof_image_digest=settings.agentproof_image_digest,
                judge_provider=judge_runtime.provider_name,
                judge_model=judge_runtime.model_name,
                actor_id=DEMO_SYSTEM_ACTOR,
                request_id=DEMO_REQUEST_ID,
            )
            if case_count == BUILTIN_DEMO_CASE_COUNT
            else None
        )
        baseline_files, baseline_contents = _collect_report_artifacts(
            session,
            report=baseline_report,
            label="faulty-baseline",
            artifact_store=artifact_store,
        )
        candidate_files, candidate_contents = _collect_report_artifacts(
            session,
            report=candidate_report,
            label="good-candidate",
            artifact_store=artifact_store,
        )
        report_files = {
            "baseline": baseline_files,
            "candidate": candidate_files,
        }
        report_contents = {
            **baseline_contents,
            **candidate_contents,
        }
        share = create_report_share(
            session,
            report_id=candidate_report.id,
            command=ReportShareCreate(ttl_hours=settings.share_link_ttl_hours),
            settings=settings,
            idempotency_key=(
                "day7-sample-share-"
                f"{encode_opaque_machine_hex(candidate_report.checksum[:24])}"
            ),
            actor_id=DEMO_SYSTEM_ACTOR,
            request_id=DEMO_REQUEST_ID,
        )
        share_url = str(share.response["share_url"])
        evidence = {
            "schema_version": DAY7_EVIDENCE_SCHEMA,
            "generated_at": candidate_report.created_at.isoformat(),
            "data_classification": "fully_synthetic",
            "generation_id": generation_id,
            "bundled_demo_provenance": demo_provenance.model_dump(mode="json"),
            "agentproof_code_sha": settings.agentproof_code_sha,
            "agentproof_image_digest": settings.agentproof_image_digest,
            "judge_provider": judge_runtime.provider_name,
            "judge_model": judge_runtime.model_name,
            "fixture_sha256": canonical_sha256(load_fixture()),
            "project_id": seeded.project_id,
            "golden_set_version_id": str(golden.id),
            "golden_set_checksum": golden.checksum,
            "fixture_review": {
                "reviewer_actor_id": golden.approved_by,
                "approved_at": (
                    golden.approved_at.isoformat()
                    if golden.approved_at is not None
                    else None
                ),
                "actor_id_classification": "opaque_external_identity_reference",
                "attestation_scope": "HUMAN_GATE",
            },
            "case_count": case_count,
            "sample_independence": "CORRELATED_DETERMINISTIC_REPETITIONS",
            "baseline": {
                **_run_evidence(session, baseline_run_id),
                "report_id": str(baseline_report.id),
                "decision": baseline_report.decision,
                "confidence": baseline_report.confidence,
                "gate_reasons": list(baseline_report.gate_reasons),
                "report_checksum": baseline_report.checksum,
            },
            "candidate": {
                **_run_evidence(session, candidate_run_id),
                "report_id": str(candidate_report.id),
                "decision": candidate_report.decision,
                "confidence": candidate_report.confidence,
                "gate_reasons": list(candidate_report.gate_reasons),
                "report_checksum": candidate_report.checksum,
            },
            "comparison": {
                "comparison_id": str(comparison.id),
                "strictly_comparable": comparison.strictly_comparable,
                "paired_case_count": comparison.paired_case_count,
                "raw_pair_counts": dict(comparison.raw_pair_counts),
            },
            "report_files": report_files,
            "sample_report_path": "/sample-report" if publication is not None else None,
            "sample_report_publication": (
                {
                    "status": "PUBLISHED",
                    "publication_id": str(publication.id),
                    "manifest_sha256": publication.manifest_sha256,
                    "published_by": publication.published_by,
                }
                if publication is not None
                else {
                    "status": "NOT_PUBLISHED",
                    "reason": "public sample requires the exact bundled 40-case run",
                }
            ),
            "share": {
                "share_id": str(share.response["id"]),
                "expires_at": str(share.response["expires_at"]),
                "token_persisted_in_evidence": False,
            },
            "external_user_validation": {"status": "NOT_MEASURED", "participants": 0},
            "judge_human_calibration": {"status": "NOT_MEASURED", "labels": 0},
            "limitations": [
                "All target data and side effects are deterministic synthetic fixtures.",
                f"The {case_count}-case batch repeats ten authored cases "
                f"{case_count // 10} times and is not a set of independent samples.",
                "Maintainer fixture review is not Judge-human calibration.",
                "No external user study or public internet deployment is claimed by this command.",
            ],
        }
    persisted_evidence = _persist_demo_export_bundle(
        output_root=output_root,
        generation_id=generation_id,
        evidence=evidence,
        report_contents=report_contents,
    )
    _register_demo_export_bundle(
        evidence=persisted_evidence,
        output_root=output_root,
        settings=settings,
    )
    return persisted_evidence, share_url


async def run_day7_demo(
    *,
    acknowledge_synthetic_fixture_review: bool,
    fixture_reviewer_actor_id: str | None = None,
    repetitions: int = 4,
    generation_id: str = "library-replay-v1",
    output_root: Path = Path("artifacts/day7-demo"),
    settings: Settings | None = None,
) -> tuple[dict[str, Any], str]:
    if not acknowledge_synthetic_fixture_review:
        raise Day7DemoError(
            "formal Demo run requires --acknowledge-synthetic-fixture-review"
        )
    try:
        normalized_reviewer_actor_id = validate_opaque_identifier(
            fixture_reviewer_actor_id or "",
            label="fixture reviewer actor ID",
        )
        normalized_generation_id = validate_opaque_identifier(
            generation_id,
            label="Demo evidence generation ID",
        )
        _generation_directory_name(normalized_generation_id)
    except OpaqueIdentifierError as exc:
        raise Day7DemoError(str(exc)) from exc
    active_settings = settings or get_settings()
    if active_settings.judge_provider.strip().lower() != "template":
        raise Day7DemoError(
            "the bundled reproducible Demo requires the deterministic template Judge; "
            "it does not claim an LLM Judge measurement"
        )
    fixture_hash = canonical_sha256(load_fixture())
    project_name = f"SupportDesk Demo v0.1 {fixture_hash[:12]}"
    with SessionLocal.begin() as session:
        seeded = seed_demo(
            session,
            actor_id="day7-demo-seed",
            project_name=project_name,
        )
        golden = ensure_day7_golden(
            session,
            seeded=seeded,
            repetitions=repetitions,
            acknowledge_synthetic_fixture_review=True,
            actor_id=normalized_reviewer_actor_id,
        )
        if seeded.faulty_target_version_id is None:
            raise Day7DemoError("seeded Demo has no faulty target version")
        case_count = int(
            session.scalar(
                select(func.count())
                .select_from(TestCase)
                .where(TestCase.golden_set_version_id == golden.id)
            )
            or 0
        )
        demo_provenance = BundledDemoProvenance(
            source_fixture_sha256=fixture_hash,
            authored_case_count=len(load_fixture()["cases"]),
            repetitions=repetitions,
            derived_case_count=case_count,
            generation_id=normalized_generation_id,
        )
        baseline_id = _create_demo_run(
            session,
            seeded=seeded,
            golden=golden,
            target_version_id=seeded.faulty_target_version_id,
            settings=active_settings,
            key_kind="faulty-baseline",
            generation_id=normalized_generation_id,
            demo_provenance=demo_provenance,
        )

    await drain_demo_run(baseline_id, settings=active_settings)

    with SessionLocal.begin() as session:
        golden = session.get(GoldenSetVersion, golden.id)
        if golden is None:
            raise Day7DemoError("expanded Golden Set disappeared")
        candidate_id = _create_demo_run(
            session,
            seeded=seeded,
            golden=golden,
            target_version_id=seeded.target_version_id,
            settings=active_settings,
            key_kind="good-candidate",
            generation_id=normalized_generation_id,
            demo_provenance=demo_provenance,
            baseline_run_id=baseline_id,
        )

    await drain_demo_run(candidate_id, settings=active_settings)
    with SessionLocal() as session:
        golden = session.get(GoldenSetVersion, golden.id)
        if golden is None:
            raise Day7DemoError("expanded Golden Set disappeared before export")
        session.expunge(golden)
    return export_demo_evidence(
        seeded=seeded,
        golden=golden,
        baseline_run_id=baseline_id,
        candidate_run_id=candidate_id,
        generation_id=normalized_generation_id,
        demo_provenance=demo_provenance,
        settings=active_settings,
        output_root=output_root,
    )


def main(argv: Sequence[str] | None = None) -> None:
    parser = argparse.ArgumentParser(
        description="Run the fully synthetic AgentProof Faulty→Good demonstration."
    )
    parser.add_argument(
        "--acknowledge-synthetic-fixture-review",
        action="store_true",
        help=(
            "Record maintainer review of the version-controlled synthetic fixture; "
            "this is not a Judge-human calibration label."
        ),
    )
    parser.add_argument(
        "--show-fixture-review-material",
        action="store_true",
        help=(
            "Print the exact fixture hash, source case identities, and review scope "
            "without connecting to the database or recording an approval."
        ),
    )
    parser.add_argument(
        "--fixture-reviewer-actor-id",
        help=(
            "Opaque external identity reference for the maintainer who actually "
            "reviewed the exact fixture and checksum; names, email addresses, "
            "automation identities, and credentials are not accepted."
        ),
    )
    parser.add_argument("--repetitions", type=int, default=4)
    parser.add_argument(
        "--generation-id",
        default=encode_opaque_machine_hex(uuid.uuid4().hex),
        help=(
            "Opaque identifier for one evidence issuance. Reuse it only to resume the "
            "same invocation; a new value creates fresh immutable Runs and Artifacts."
        ),
    )
    parser.add_argument("--output-root", type=Path, default=Path("artifacts/day7-demo"))
    args = parser.parse_args(argv)
    if args.show_fixture_review_material:
        print(
            json.dumps(
                fixture_review_material(),
                ensure_ascii=False,
                indent=2,
                sort_keys=True,
            )
        )
        return
    try:
        evidence, _share_url = asyncio.run(
            run_day7_demo(
                acknowledge_synthetic_fixture_review=(
                    args.acknowledge_synthetic_fixture_review
                ),
                fixture_reviewer_actor_id=args.fixture_reviewer_actor_id,
                repetitions=args.repetitions,
                generation_id=args.generation_id,
                output_root=args.output_root,
            )
        )
    except Day7DemoError as exc:
        parser.error(str(exc))
    public_summary = {
        "schema_version": evidence["schema_version"],
        "project_id": evidence["project_id"],
        "golden_set_version_id": evidence["golden_set_version_id"],
        "baseline": evidence["baseline"],
        "candidate": evidence["candidate"],
        "comparison": evidence["comparison"],
        "sample_report_path": evidence["sample_report_path"],
        "share": evidence["share"],
        "export_bundle": evidence["export_bundle"],
    }
    print(json.dumps(public_summary, ensure_ascii=False, sort_keys=True))


if __name__ == "__main__":
    main()
