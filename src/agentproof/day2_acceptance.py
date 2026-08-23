from __future__ import annotations

import asyncio
import json
import uuid
from pathlib import Path

from sqlalchemy import select
from sqlalchemy.engine import make_url

from agentproof.api.schemas.projects import ProjectCreate
from agentproof.api.schemas.specs import SpecVersionCreate
from agentproof.application.create_project import create_project
from agentproof.application.day2_processors import process_one_control_job
from agentproof.application.golden_workflow import (
    approve_golden_set_version,
    enqueue_case_generation,
    set_case_review_status,
    submit_golden_set_review,
)
from agentproof.application.spec_workflow import (
    confirm_spec_version,
    create_spec_version,
    enqueue_normalization,
)
from agentproof.config import get_settings
from agentproof.domain.enums import JobState, TestCaseReviewState
from agentproof.infrastructure.artifacts import LocalArtifactStore
from agentproof.infrastructure.db.models import GoldenSetVersion, Job, SpecVersion, TestCase
from agentproof.infrastructure.db.session import SessionLocal
from agentproof.security.identifiers import new_opaque_machine_identifier
from agentproof.services.case_generator import TemplateCaseGenProvider


ACTOR = "test-only-day2-acceptance-automation"


def _require_test_database(database_url: str) -> None:
    """Reject every acceptance target outside an explicitly named test database."""

    try:
        database_name = make_url(database_url).database
    except Exception as exc:
        raise RuntimeError(
            "Day 2 acceptance is test-only; DATABASE_URL must name an "
            "agentproof_test* database"
        ) from exc
    if database_name is None or not database_name.startswith("agentproof_test"):
        raise RuntimeError(
            "Day 2 acceptance is test-only; DATABASE_URL must name an "
            "agentproof_test* database"
        )


def _fixture_path() -> Path:
    repository = Path("fixtures/day2/supportdesk_prd.md")
    if repository.is_file():
        return repository
    packaged = Path(__file__).resolve().parents[2] / "fixtures" / "day2" / "supportdesk_prd.md"
    if packaged.is_file():
        return packaged
    raise FileNotFoundError("Day 2 synthetic PRD fixture not found")


async def _await_job(job_id: uuid.UUID) -> None:
    settings = get_settings()
    _require_test_database(settings.database_url)
    provider = TemplateCaseGenProvider()
    for _ in range(150):
        with SessionLocal() as session:
            job = session.get(Job, job_id)
            if job is None:
                raise RuntimeError(f"job {job_id} disappeared")
            if job.state == JobState.SUCCEEDED.value:
                return
            if job.state == JobState.DEAD.value:
                raise RuntimeError(
                    f"job {job_id} failed with {job.last_error_code or 'unknown error'}"
                )
        await process_one_control_job(
            owner=new_opaque_machine_identifier("day2-acceptance"),
            settings=settings,
            provider=provider,
        )
        await asyncio.sleep(0.1)
    raise TimeoutError(f"job {job_id} did not reach a terminal state")


async def run_acceptance() -> dict[str, object]:
    _require_test_database(get_settings().database_url)
    prd_text = _fixture_path().read_text(encoding="utf-8")
    with SessionLocal.begin() as session:
        project_result = create_project(
            session,
            command=ProjectCreate(
                name="SupportDesk Day2 Acceptance",
                description="合成 PRD → Golden Set 的 Day 2 验收项目",
                application_purpose="验证文本型 RAG 与 Mock 工具 Agent 的验收定义流程",
                target_users=["虚构客服支持专员", "虚构值班主管"],
                core_tasks=["基于冻结资料回答", "经审批执行 Mock 副作用"],
            ),
            idempotency_key="day2-acceptance-project-v1",
            actor_id=ACTOR,
            request_id="day2-acceptance",
        )
        project_id = uuid.UUID(project_result.response["id"])
        spec_result = create_spec_version(
            session,
            project_id=project_id,
            command=SpecVersionCreate(
                content=prd_text,
                source_name="supportdesk_prd.md",
            ),
            artifact_store=LocalArtifactStore(get_settings().artifact_root),
            idempotency_key="day2-acceptance-spec-v1",
            actor_id=ACTOR,
            request_id="day2-acceptance",
        )
        spec_id = uuid.UUID(spec_result.response["id"])
        normalization = enqueue_normalization(
            session,
            spec_version_id=spec_id,
            idempotency_key="day2-acceptance-normalize-v1",
            actor_id=ACTOR,
            request_id="day2-acceptance",
        )
        normalization_job_id = uuid.UUID(normalization.response["operation_id"])

    await _await_job(normalization_job_id)

    with SessionLocal.begin() as session:
        spec = session.get(SpecVersion, spec_id)
        if spec.status == "REVIEW_REQUIRED":
            confirm_spec_version(
                session,
                spec_version_id=spec.id,
                submitted_checksum=spec.checksum,
                idempotency_key="day2-acceptance-confirm-v1",
                actor_id=ACTOR,
                request_id="day2-acceptance",
            )
        generation = enqueue_case_generation(
            session,
            spec_version_id=spec.id,
            count=30,
            idempotency_key="day2-acceptance-casegen-v1",
            actor_id=ACTOR,
            request_id="day2-acceptance",
        )
        generation_job_id = uuid.UUID(generation.response["operation_id"])
        golden_id = uuid.UUID(generation.response["resource_id"])

    await _await_job(generation_job_id)

    with SessionLocal() as session:
        case_ids = list(
            session.scalars(
                select(TestCase.id)
                .where(TestCase.golden_set_version_id == golden_id)
                .order_by(TestCase.stable_key)
            )
        )
    if len(case_ids) != 30:
        raise RuntimeError(f"expected 30 generated cases, found {len(case_ids)}")

    for index, case_id in enumerate(case_ids):
        with SessionLocal.begin() as session:
            set_case_review_status(
                session,
                golden_set_version_id=golden_id,
                case_id=case_id,
                target=TestCaseReviewState.REVIEWED,
                reason="Day 2 合成验收逐例复核",
                idempotency_key=f"day2-acceptance-review-{index:02d}-v1",
                actor_id=ACTOR,
                request_id="day2-acceptance",
            )

    with SessionLocal.begin() as session:
        submitted = submit_golden_set_review(
            session,
            golden_set_version_id=golden_id,
            idempotency_key="day2-acceptance-submit-v1",
            actor_id=ACTOR,
            request_id="day2-acceptance",
        )
        checksum = submitted.response["checksum"]
        approved = approve_golden_set_version(
            session,
            golden_set_version_id=golden_id,
            submitted_checksum=checksum,
            idempotency_key="day2-acceptance-approve-v1",
            actor_id=ACTOR,
            request_id="day2-acceptance",
        )
        golden = session.get(GoldenSetVersion, golden_id)
        return {
            "project_id": str(project_id),
            "spec_version_id": str(spec_id),
            "spec_status": session.get(SpecVersion, spec_id).status,
            "normalization_job_id": str(normalization_job_id),
            "generation_job_id": str(generation_job_id),
            "golden_set_version_id": str(golden_id),
            "golden_state": golden.state,
            "golden_name": golden.name,
            "case_count": len(case_ids),
            "checksum": approved.response["checksum"],
        }


def main() -> None:
    print(json.dumps(asyncio.run(run_acceptance()), ensure_ascii=False, sort_keys=True))


if __name__ == "__main__":
    main()
