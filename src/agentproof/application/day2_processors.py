from __future__ import annotations

import asyncio
import json
import logging
import re
import uuid
from contextlib import suppress
from typing import Any

from sqlalchemy import delete, select

from agentproof.application.artifact_access import (
    ArtifactContentUnavailableError,
    load_live_artifact,
)
from agentproof.config import Settings
from agentproof.domain.checksums import canonical_sha256, golden_set_checksum, spec_content_checksum
from agentproof.domain.enums import GoldenSetState, JobState, SpecVersionState
from agentproof.domain.state_machines import transition_golden_set, transition_spec_version
from agentproof.infrastructure.artifacts import LocalArtifactStore
from agentproof.infrastructure.audit import append_audit
from agentproof.infrastructure.db.models import (
    Artifact,
    Capability,
    GoldenSetVersion,
    Job,
    Project,
    RubricVersion,
    SpecVersion,
    TestCase,
    TestCaseCapability,
)
from agentproof.infrastructure.db.session import SessionLocal
from agentproof.infrastructure.jobs.postgres_queue import (
    JobLeaseLostError,
    heartbeat,
    lease_one,
    mark_failed,
    mark_succeeded,
)
from agentproof.services.case_generator import (
    CaseGenProvider,
    CaseGenProviderUnavailableError,
    CaseGenerationResult,
)
from agentproof.services.spec_normalizer import NormalizedSpec, normalize_spec_text


logger = logging.getLogger("agentproof.worker.control")
CONTROL_JOB_KINDS = ("normalize_spec", "generate_cases")


class ControlJobContractError(RuntimeError):
    pass


def _safe_error(exc: Exception) -> tuple[str, str]:
    if isinstance(exc, CaseGenProviderUnavailableError):
        return (
            "CASEGEN_PROVIDER_UNAVAILABLE",
            "configured CaseGen provider is unavailable",
        )
    code = re.sub(r"[^A-Z0-9_]+", "_", type(exc).__name__.upper())[:100] or "CONTROL_JOB_ERROR"
    # Provider exceptions can contain response bodies.  Persist only the class
    # and a bounded generic message; credentials and raw untrusted content are
    # deliberately excluded from both Job details and logs.
    safe_messages = {
        "ControlJobContractError": str(exc),
        "ValueError": str(exc),
    }
    detail = safe_messages.get(type(exc).__name__, "control-plane processing failed")
    return code, detail[:1_000]


def _lease(owner: str) -> tuple[uuid.UUID, str, dict[str, Any]] | None:
    with SessionLocal.begin() as session:
        job = lease_one(session, owner=owner, allowed_kinds=CONTROL_JOB_KINDS)
        if job is None:
            return None
        return job.id, job.kind, dict(job.payload_json)


def _heartbeat(job_id: uuid.UUID, owner: str) -> None:
    with SessionLocal.begin() as session:
        heartbeat(session, job_id=job_id, owner=owner)


async def _heartbeat_loop(job_id: uuid.UUID, owner: str, stop: asyncio.Event) -> None:
    while not stop.is_set():
        try:
            await asyncio.wait_for(stop.wait(), timeout=30)
        except TimeoutError:
            await asyncio.to_thread(_heartbeat, job_id, owner)


def _normalize_inputs(spec_version_id: uuid.UUID, artifact_store: LocalArtifactStore) -> str:
    with SessionLocal() as session:
        spec = session.get(SpecVersion, spec_version_id)
        if spec is None or spec.status != SpecVersionState.NORMALIZING.value:
            raise ControlJobContractError("spec is not in NORMALIZING state")
        try:
            if spec.raw_artifact_id is None:
                raise ArtifactContentUnavailableError("artifact content is unavailable")
            artifact = load_live_artifact(session, spec.raw_artifact_id)
        except ArtifactContentUnavailableError as exc:
            raise ControlJobContractError("spec PRD artifact content is unavailable") from exc
        return artifact_store.read_text(
            artifact.storage_uri, expected_sha256=artifact.sha256
        )


def _persist_normalized(
    *, job_id: uuid.UUID, owner: str, spec_version_id: uuid.UUID, normalized: NormalizedSpec
) -> None:
    with SessionLocal.begin() as session:
        job = session.scalar(select(Job).where(Job.id == job_id).with_for_update())
        if job is None or job.state != JobState.LEASED.value or job.lease_owner != owner:
            raise JobLeaseLostError("normalization result arrived after lease loss")
        spec = session.scalar(
            select(SpecVersion)
            .where(SpecVersion.id == spec_version_id)
            .with_for_update()
        )
        if spec is None or spec.status != SpecVersionState.NORMALIZING.value:
            raise ControlJobContractError("spec left NORMALIZING before result commit")
        project = session.get(Project, spec.project_id)
        artifact = session.get(Artifact, spec.raw_artifact_id) if spec.raw_artifact_id else None
        if project is None or artifact is None:
            raise ControlJobContractError("spec dependencies are missing")
        # A retry cannot leave duplicates: the entire result and Job ACK share
        # this transaction, and a successful Spec is never normalized in place.
        existing_capability = session.scalar(
            select(Capability.id).where(Capability.spec_version_id == spec.id).limit(1)
        )
        existing_rubric = session.scalar(
            select(RubricVersion.id).where(RubricVersion.spec_version_id == spec.id).limit(1)
        )
        if existing_capability is not None or existing_rubric is not None:
            raise ControlJobContractError("normalization result already exists")

        normalized_payload = normalized.model_dump(mode="json")
        spec.structured_spec = normalized_payload
        risk_by_capability: dict[str, list[str]] = {}
        for risk in normalized.risks:
            summary = f"{risk.name}: {risk.description} ({risk.failure_mode})"
            for stable_id in risk.capability_ids:
                risk_by_capability.setdefault(stable_id, []).append(summary)

        capabilities: list[Capability] = []
        for item in normalized.capabilities:
            capability = Capability(
                spec_version_id=spec.id,
                stable_id=item.stable_id,
                name=item.name,
                description=item.description,
                risk="; ".join(risk_by_capability.get(item.stable_id, ["待人工确认风险"])),
                priority=item.priority.value,
                source_ref=item.source_ref,
            )
            session.add(capability)
            session.flush()
            capabilities.append(capability)
            append_audit(
                session,
                workspace_id=project.workspace_id,
                actor_type="WORKER",
                actor_id=owner,
                action="capability.generated",
                entity_type="capability",
                entity_id=capability.id,
                details={"stable_id": capability.stable_id, "spec_version_id": str(spec.id)},
            )

        from agentproof.domain.rubric_config import build_rubric_config

        rubric_config = build_rubric_config(
            [item.model_dump(mode="json") for item in normalized.suggested_rubrics]
        )
        rubric = RubricVersion(
            spec_version_id=spec.id,
            version_no=1,
            config=rubric_config,
            checksum=canonical_sha256(rubric_config),
        )
        session.add(rubric)
        session.flush()
        append_audit(
            session,
            workspace_id=project.workspace_id,
            actor_type="WORKER",
            actor_id=owner,
            action="rubric_version.generated",
            entity_type="rubric_version",
            entity_id=rubric.id,
            details={"spec_version_id": str(spec.id), "checksum": rubric.checksum},
        )

        spec.checksum = spec_content_checksum(
            normalized_payload,
            capabilities,
            raw_artifact_sha256=artifact.sha256,
            rubric_checksum=rubric.checksum,
            input_metadata=spec.input_metadata,
        )
        previous = SpecVersionState(spec.status)
        spec.status = transition_spec_version(
            previous, SpecVersionState.REVIEW_REQUIRED
        ).value
        append_audit(
            session,
            workspace_id=project.workspace_id,
            actor_type="WORKER",
            actor_id=owner,
            action="spec_version.normalized",
            entity_type="spec_version",
            entity_id=spec.id,
            before_state=previous.value,
            after_state=spec.status,
            details={
                "capability_count": len(capabilities),
                "rubric_version_id": str(rubric.id),
                "checksum": spec.checksum,
            },
        )
        mark_succeeded(session, job_id=job_id, owner=owner)


def _normalized_spec_for_generation(spec_version_id: uuid.UUID) -> NormalizedSpec:
    with SessionLocal() as session:
        spec = session.get(SpecVersion, spec_version_id)
        if spec is None or spec.status != SpecVersionState.CONFIRMED.value:
            raise ControlJobContractError("case generation requires a CONFIRMED spec")
        artifact = session.get(Artifact, spec.raw_artifact_id) if spec.raw_artifact_id else None
        if artifact is None:
            raise ControlJobContractError("confirmed spec has no source artifact")
        capabilities = list(
            session.scalars(
                select(Capability)
                .where(Capability.spec_version_id == spec.id)
                .order_by(Capability.stable_id)
            )
        )
        payload = json.loads(json.dumps(spec.structured_spec, ensure_ascii=False))
        original_caps = {
            item.get("stable_id"): item
            for item in payload.get("capabilities", [])
            if isinstance(item, dict) and item.get("stable_id")
        }
        payload["capabilities"] = []
        known_ids = {item.stable_id for item in capabilities}
        for item in capabilities:
            source = dict(original_caps.get(item.stable_id, {}))
            source.update(
                {
                    "stable_id": item.stable_id,
                    "name": item.name,
                    "description": item.description,
                    "priority": item.priority,
                    "source_ref": item.source_ref or "manual-review",
                    "acceptance_criteria": source.get(
                        "acceptance_criteria", ["满足经人工确认的能力描述"]
                    ),
                }
            )
            payload["capabilities"].append(source)

        risks: list[dict[str, Any]] = []
        for risk in payload.get("risks", []):
            if not isinstance(risk, dict):
                continue
            refs = [value for value in risk.get("capability_ids", []) if value in known_ids]
            if refs:
                copy = dict(risk)
                copy["capability_ids"] = refs
                risks.append(copy)
        rubrics: list[dict[str, Any]] = []
        rubric_covered: set[str] = set()
        for rubric in payload.get("suggested_rubrics", []):
            if not isinstance(rubric, dict):
                continue
            refs = [value for value in rubric.get("capability_ids", []) if value in known_ids]
            if refs:
                copy = dict(rubric)
                copy["capability_ids"] = refs
                rubrics.append(copy)
                rubric_covered.update(refs)

        for item in capabilities:
            if not any(item.stable_id in risk["capability_ids"] for risk in risks):
                risk_id = f"RISK-{item.stable_id.removeprefix('CAP-')}"[:100]
                risks.append(
                    {
                        "stable_id": risk_id,
                        "capability_ids": [item.stable_id],
                        "name": f"{item.name}失效风险",
                        "description": item.risk,
                        "failure_mode": f"候选输出不满足能力“{item.name}”。",
                        "severity": item.priority,
                        "deterministic_check_required": item.priority == "CRITICAL",
                    }
                )
            if item.stable_id not in rubric_covered:
                criterion = re.sub(r"[^a-z0-9_]", "_", item.stable_id.lower())[:50]
                if item.priority == "CRITICAL":
                    rubrics.append(
                        {
                            "criterion_id": f"{criterion}_hard",
                            "capability_ids": [item.stable_id],
                            "name": item.name,
                            "description": "使用内置声明式规则验证经人工确认的关键能力。",
                            "kind": "hard_rule",
                            "severity": item.priority,
                            "threshold": 4,
                            "levels": [],
                            "deterministic_condition": {
                                "checker_type": "required_facts",
                                "rule": "必须由内置声明式检查器返回 PASS。",
                            },
                        }
                    )
                else:
                    rubrics.append(
                        {
                            "criterion_id": f"{criterion}_quality",
                            "capability_ids": [item.stable_id],
                            "name": item.name,
                            "description": "依据冻结任务与证据评估能力满足程度。",
                            "kind": "semantic",
                            "severity": item.priority,
                            "threshold": 3,
                            "levels": [
                                {"score": score, "definition": definition}
                                for score, definition in enumerate(
                                    ["未满足", "仅少量满足", "部分满足", "基本满足", "完全满足"]
                                )
                            ],
                            "deterministic_condition": None,
                        }
                    )
        payload["risks"] = risks
        payload["suggested_rubrics"] = rubrics
        payload["source_sha256"] = artifact.sha256
        return NormalizedSpec.model_validate(payload)


def _persist_cases(
    *,
    job_id: uuid.UUID,
    owner: str,
    golden_set_version_id: uuid.UUID,
    result: CaseGenerationResult,
) -> None:
    with SessionLocal.begin() as session:
        job = session.scalar(select(Job).where(Job.id == job_id).with_for_update())
        if job is None or job.state != JobState.LEASED.value or job.lease_owner != owner:
            raise JobLeaseLostError("case generation result arrived after lease loss")
        golden = session.scalar(
            select(GoldenSetVersion)
            .where(GoldenSetVersion.id == golden_set_version_id)
            .with_for_update()
        )
        if golden is None or golden.state != GoldenSetState.GENERATING.value:
            raise ControlJobContractError("Golden Set left GENERATING before result commit")
        spec = session.get(SpecVersion, golden.spec_version_id)
        rubric = session.get(RubricVersion, golden.rubric_version_id)
        project = session.get(Project, golden.project_id)
        if spec is None or rubric is None or project is None:
            raise ControlJobContractError("Golden Set dependencies are missing")
        existing = session.scalar(
            select(TestCase.id)
            .where(TestCase.golden_set_version_id == golden.id)
            .limit(1)
        )
        if existing is not None:
            raise ControlJobContractError("case generation result already exists")
        capabilities = {
            item.stable_id: item
            for item in session.scalars(
                select(Capability).where(Capability.spec_version_id == spec.id)
            )
        }

        cases: list[TestCase] = []
        mappings: dict[str, list[str]] = {}
        for candidate in result.cases:
            payload = candidate.model_dump(mode="json")
            unknown = set(candidate.requirement_ids) - set(capabilities)
            if unknown:
                raise ControlJobContractError(
                    f"generated case maps unknown capabilities: {sorted(unknown)}"
                )
            case = TestCase(
                golden_set_version_id=golden.id,
                stable_key=candidate.stable_key,
                suite_version=candidate.suite_version,
                mode=candidate.mode.upper(),
                case_type=candidate.case_type.value,
                task=payload["task"],
                fixtures=payload["fixtures"],
                expected=payload["expected"],
                checker_plan=payload["checker_plan"],
                rubric=payload["rubric"],
                severity=candidate.severity.value,
                labels=payload["labels"],
                requirement_ids=payload["requirement_ids"],
                provenance=payload["provenance"],
                review_status="DRAFT",
            )
            session.add(case)
            session.flush()
            cases.append(case)
            mappings[case.stable_key] = list(candidate.requirement_ids)
            for stable_id in candidate.requirement_ids:
                session.add(
                    TestCaseCapability(
                        test_case_id=case.id,
                        capability_id=capabilities[stable_id].id,
                    )
                )
            append_audit(
                session,
                workspace_id=project.workspace_id,
                actor_type="WORKER",
                actor_id=owner,
                action="test_case.generated",
                entity_type="test_case",
                entity_id=case.id,
                details={
                    "stable_key": case.stable_key,
                    "requirement_ids": list(candidate.requirement_ids),
                    "golden_set_version_id": str(golden.id),
                },
            )

        session.flush()
        golden.checksum = golden_set_checksum(
            cases,
            spec_checksum=spec.checksum,
            rubric_checksum=rubric.checksum,
            capability_mappings=mappings,
        )
        previous = GoldenSetState(golden.state)
        golden.state = transition_golden_set(
            previous, GoldenSetState.REVIEW_REQUIRED
        ).value
        append_audit(
            session,
            workspace_id=project.workspace_id,
            actor_type="WORKER",
            actor_id=owner,
            action="golden_set.generated",
            entity_type="golden_set_version",
            entity_id=golden.id,
            before_state=previous.value,
            after_state=golden.state,
            details={"case_count": len(cases), "checksum": golden.checksum},
        )
        mark_succeeded(session, job_id=job_id, owner=owner)


def _record_failure(
    *, job_id: uuid.UUID, owner: str, kind: str, payload: dict[str, Any], exc: Exception
) -> None:
    error_code, error_detail = _safe_error(exc)
    with SessionLocal.begin() as session:
        job = mark_failed(
            session,
            job_id=job_id,
            owner=owner,
            error_code=error_code,
            error_detail=error_detail,
            retryable=not isinstance(exc, CaseGenProviderUnavailableError),
        )
        if job.state != JobState.DEAD.value:
            return
        mark_dead_control_resource(session, job, owner)


def mark_dead_control_resource(session: Any, job: Job, actor_id: str) -> None:
    """Move the resource paired with a terminal control Job to its failure state.

    The scheduler passes this callback to lease recovery, so a worker crash on
    the final attempt cannot strand a Spec or Golden Set in a processing state.
    """

    error_code = job.last_error_code or "CONTROL_JOB_DEAD"
    payload = job.payload_json
    if job.kind == "normalize_spec":
        resource_id = uuid.UUID(payload["spec_version_id"])
        spec = session.scalar(
            select(SpecVersion).where(SpecVersion.id == resource_id).with_for_update()
        )
        if spec and spec.status == SpecVersionState.NORMALIZING.value:
            project = session.get(Project, spec.project_id)
            previous = SpecVersionState(spec.status)
            spec.status = transition_spec_version(
                previous, SpecVersionState.NORMALIZATION_FAILED
            ).value
            append_audit(
                session,
                workspace_id=project.workspace_id,
                actor_type="SCHEDULER" if actor_id.startswith("scheduler-") else "WORKER",
                actor_id=actor_id,
                action="spec_version.normalization_failed",
                entity_type="spec_version",
                entity_id=spec.id,
                before_state=previous.value,
                after_state=spec.status,
                details={"error_code": error_code},
            )
    elif job.kind == "generate_cases":
        resource_id = uuid.UUID(payload["golden_set_version_id"])
        golden = session.scalar(
            select(GoldenSetVersion)
            .where(GoldenSetVersion.id == resource_id)
            .with_for_update()
        )
        if golden and golden.state == GoldenSetState.GENERATING.value:
            project = session.get(Project, golden.project_id)
            previous = GoldenSetState(golden.state)
            golden.state = transition_golden_set(
                previous, GoldenSetState.GENERATION_FAILED
            ).value
            append_audit(
                session,
                workspace_id=project.workspace_id,
                actor_type="SCHEDULER" if actor_id.startswith("scheduler-") else "WORKER",
                actor_id=actor_id,
                action="golden_set.generation_failed",
                entity_type="golden_set_version",
                entity_id=golden.id,
                before_state=previous.value,
                after_state=golden.state,
                details={"error_code": error_code},
            )


async def process_one_control_job(
    *, owner: str, settings: Settings, provider: CaseGenProvider
) -> bool:
    leased = await asyncio.to_thread(_lease, owner)
    if leased is None:
        return False
    job_id, kind, payload = leased
    stop_heartbeat = asyncio.Event()
    heartbeat_task = asyncio.create_task(_heartbeat_loop(job_id, owner, stop_heartbeat))
    try:
        if kind == "normalize_spec":
            spec_id = uuid.UUID(payload["spec_version_id"])
            store = LocalArtifactStore(settings.artifact_root)
            raw_text = await asyncio.to_thread(_normalize_inputs, spec_id, store)
            normalized = await asyncio.to_thread(normalize_spec_text, raw_text)
            await asyncio.to_thread(
                _persist_normalized,
                job_id=job_id,
                owner=owner,
                spec_version_id=spec_id,
                normalized=normalized,
            )
        elif kind == "generate_cases":
            spec_id = uuid.UUID(payload["spec_version_id"])
            golden_id = uuid.UUID(payload["golden_set_version_id"])
            count = int(payload["count"])
            normalized = await asyncio.to_thread(_normalized_spec_for_generation, spec_id)
            result = await provider.generate_cases(normalized, count=count)
            await asyncio.to_thread(
                _persist_cases,
                job_id=job_id,
                owner=owner,
                golden_set_version_id=golden_id,
                result=result,
            )
        else:
            raise ControlJobContractError(f"unsupported control job kind: {kind}")
    except JobLeaseLostError:
        logger.warning("control job lease lost job_id=%s kind=%s", job_id, kind)
    except Exception as exc:
        error_code, _ = _safe_error(exc)
        logger.error("control job failed job_id=%s kind=%s error_code=%s", job_id, kind, error_code)
        with suppress(JobLeaseLostError):
            await asyncio.to_thread(
                _record_failure,
                job_id=job_id,
                owner=owner,
                kind=kind,
                payload=payload,
                exc=exc,
            )
    finally:
        stop_heartbeat.set()
        with suppress(Exception):
            await heartbeat_task
    return True
