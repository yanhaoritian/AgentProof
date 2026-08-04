from __future__ import annotations

import asyncio
import uuid

import pytest
from sqlalchemy import func, select

from agentproof.api.schemas.golden_sets import TestCaseUpdate as CaseUpdateSchema
from agentproof.application.golden_workflow import (
    GoldenWorkflowError,
    approve_golden_set_version,
    enqueue_case_generation,
    set_case_review_status,
    submit_golden_set_review,
    update_test_case,
)
from agentproof.domain.checksums import golden_set_checksum
from agentproof.domain.enums import (
    GoldenSetState,
    SpecVersionState,
    TestCaseReviewState as CaseReviewState,
)
from agentproof.domain.errors import InvalidStateTransition
from agentproof.domain.state_machines import transition_case_review
from agentproof.infrastructure.db.models import (
    ApiIdempotencyKey,
    AuditLog,
    Capability,
    GoldenSetVersion,
    Job,
    Project,
    RubricVersion,
    SpecVersion,
    TestCase as CaseModel,
    TestCaseCapability as CaseCapabilityModel,
    Workspace,
)
from agentproof.infrastructure.db.session import SessionLocal
from agentproof.services.case_generator import TemplateCaseGenProvider
from agentproof.services.spec_normalizer import normalize_spec_text


pytestmark = pytest.mark.integration


PRD = """
目标用户：客服专员。
系统必须根据冻结资料回答并给出引用，证据不足时拒答。
系统支持只读账户查询；退款必须先经人工审批。
会话数据必须隔离，工具错误最多重试一次，并保留 Trace 和预算信息。
"""


def test_confirmed_spec_generation_is_atomic_audited_and_idempotent() -> None:
    spec_id = _seed_confirmed_spec()

    with SessionLocal.begin() as session:
        first = enqueue_case_generation(
            session,
            spec_version_id=spec_id,
            count=30,
            idempotency_key="casegen-1",
            actor_id="reviewer",
            request_id="request-1",
        )
    with SessionLocal.begin() as session:
        replay = enqueue_case_generation(
            session,
            spec_version_id=spec_id,
            count=30,
            idempotency_key="casegen-1",
            actor_id="reviewer",
            request_id="request-1",
        )

    assert first.status_code == 202
    assert replay.replayed is True
    assert replay.response == first.response
    with SessionLocal() as session:
        golden = session.get(
            GoldenSetVersion, uuid.UUID(first.response["resource_id"])
        )
        job = session.get(Job, uuid.UUID(first.response["operation_id"]))
        assert golden.state == GoldenSetState.GENERATING.value
        assert job.kind == "generate_cases"
        assert job.payload_json["golden_set_version_id"] == str(golden.id)
        assert session.scalar(select(func.count(GoldenSetVersion.id))) == 1
        assert session.scalar(select(func.count(Job.id))) == 1
        assert session.scalar(select(func.count(ApiIdempotencyKey.id))) == 1
        actions = set(
            session.scalars(
                select(AuditLog.action).where(
                    AuditLog.entity_id.in_([golden.id, job.id])
                )
            )
        )
        assert {
            "golden_set.created",
            "golden_set.generation_requested",
            "job.created",
        } <= actions


def test_edit_invalidates_review_and_stale_approval_then_approved_is_immutable() -> None:
    golden_id, edited_case_id, stale_checksum, old_golden_id = _seed_generated_suite()

    with SessionLocal.begin() as session:
        submitted = submit_golden_set_review(
            session,
            golden_set_version_id=golden_id,
            idempotency_key="submit-review-1",
            actor_id="reviewer",
            request_id="request-submit",
        )
        assert len(submitted.response["cases"]) == 30
        assert len(submitted.response["coverage"]) >= 6

    with SessionLocal.begin() as session:
        cases = list(
            session.scalars(
                select(CaseModel).where(CaseModel.golden_set_version_id == golden_id)
            )
        )
        for case in cases:
            case.review_status = transition_case_review(
                case.review_status, CaseReviewState.REVIEWED
            ).value

    with SessionLocal.begin() as session:
        edited = update_test_case(
            session,
            golden_set_version_id=golden_id,
            case_id=edited_case_id,
            command=CaseUpdateSchema(labels=["human-edited"]),
            idempotency_key="case-edit-1",
            actor_id="reviewer",
            request_id="request-edit",
        )
        edited_case = next(
            case for case in edited.response["cases"] if case["id"] == str(edited_case_id)
        )
        assert edited_case["review_status"] == CaseReviewState.DRAFT.value
        fresh_checksum = edited.response["checksum"]
        assert fresh_checksum != stale_checksum

    with SessionLocal.begin() as session:
        set_case_review_status(
            session,
            golden_set_version_id=golden_id,
            case_id=edited_case_id,
            target=CaseReviewState.REVIEWED,
            reason="已复核编辑内容",
            idempotency_key="case-review-1",
            actor_id="reviewer",
            request_id="request-case-review",
        )

    with pytest.raises(InvalidStateTransition, match="checksum does not match"):
        with SessionLocal.begin() as session:
            approve_golden_set_version(
                session,
                golden_set_version_id=golden_id,
                submitted_checksum=stale_checksum,
                idempotency_key="approve-stale",
                actor_id="reviewer",
                request_id="request-approve-stale",
            )

    with SessionLocal.begin() as session:
        approved = approve_golden_set_version(
            session,
            golden_set_version_id=golden_id,
            submitted_checksum=fresh_checksum,
            idempotency_key="approve-fresh",
            actor_id="reviewer",
            request_id="request-approve-fresh",
        )
        assert approved.response["state"] == GoldenSetState.APPROVED.value

    with SessionLocal() as session:
        assert session.get(GoldenSetVersion, old_golden_id).state == GoldenSetState.SUPERSEDED.value
        assert session.get(GoldenSetVersion, golden_id).state == GoldenSetState.APPROVED.value

    with pytest.raises(GoldenWorkflowError, match="editable only"):
        with SessionLocal.begin() as session:
            update_test_case(
                session,
                golden_set_version_id=golden_id,
                case_id=edited_case_id,
                command=CaseUpdateSchema(labels=["cannot-edit-approved"]),
                idempotency_key="case-edit-approved",
                actor_id="reviewer",
                request_id="request-edit-approved",
            )


def _seed_confirmed_spec() -> uuid.UUID:
    normalized = normalize_spec_text(PRD)
    with SessionLocal.begin() as session:
        workspace = Workspace(name="Day2 Golden Integration")
        session.add(workspace)
        session.flush()
        project = Project(
            workspace_id=workspace.id,
            name="Golden Project",
            description="integration",
            application_purpose="test Human Gate",
            target_users=["developer"],
            core_tasks=["review cases"],
            default_gate_policy={},
        )
        session.add(project)
        session.flush()
        spec = SpecVersion(
            project_id=project.id,
            version_no=1,
            status=SpecVersionState.CONFIRMED.value,
            structured_spec=normalized.model_dump(mode="json"),
            checksum="a" * 64,
            confirmed_by="reviewer",
        )
        session.add(spec)
        session.flush()
        for item in normalized.capabilities:
            session.add(
                Capability(
                    spec_version_id=spec.id,
                    stable_id=item.stable_id,
                    name=item.name,
                    description=item.description,
                    risk="fixed integration risk",
                    priority=item.priority.value,
                    source_ref=item.source_ref,
                )
            )
        session.add(
            RubricVersion(
                spec_version_id=spec.id,
                version_no=1,
                config={"schema_version": "agentproof.rubric.v1"},
                checksum="b" * 64,
            )
        )
        session.flush()
        return spec.id


def _seed_generated_suite() -> tuple[uuid.UUID, uuid.UUID, str, uuid.UUID]:
    normalized = normalize_spec_text(PRD)
    generated = asyncio.run(TemplateCaseGenProvider().generate_cases(normalized, count=30))
    spec_id = _seed_confirmed_spec()
    with SessionLocal.begin() as session:
        spec = session.get(SpecVersion, spec_id)
        project = session.get(Project, spec.project_id)
        rubric = session.scalar(
            select(RubricVersion).where(RubricVersion.spec_version_id == spec.id)
        )
        capability_by_id = {
            item.stable_id: item
            for item in session.scalars(
                select(Capability).where(Capability.spec_version_id == spec.id)
            )
        }
        old_golden = GoldenSetVersion(
            project_id=project.id,
            spec_version_id=spec.id,
            rubric_version_id=rubric.id,
            version_no=1,
            name="golden-v1",
            state=GoldenSetState.APPROVED.value,
            checksum="c" * 64,
            approved_by="prior-reviewer",
        )
        golden = GoldenSetVersion(
            project_id=project.id,
            spec_version_id=spec.id,
            rubric_version_id=rubric.id,
            version_no=2,
            name="golden-v2",
            state=GoldenSetState.REVIEW_REQUIRED.value,
            checksum="0" * 64,
        )
        session.add_all([old_golden, golden])
        session.flush()

        cases: list[CaseModel] = []
        mappings: dict[str, list[str]] = {}
        for candidate in generated.cases:
            payload = candidate.model_dump(mode="json")
            case = CaseModel(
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
                review_status=CaseReviewState.DRAFT.value,
            )
            session.add(case)
            session.flush()
            cases.append(case)
            mappings[case.stable_key] = list(candidate.requirement_ids)
            for stable_id in candidate.requirement_ids:
                session.add(
                    CaseCapabilityModel(
                        test_case_id=case.id,
                        capability_id=capability_by_id[stable_id].id,
                    )
                )
        session.flush()
        golden.checksum = golden_set_checksum(
            cases,
            spec_checksum=spec.checksum,
            rubric_checksum=rubric.checksum,
            capability_mappings=mappings,
        )
        session.flush()
        return golden.id, cases[0].id, golden.checksum, old_golden.id
