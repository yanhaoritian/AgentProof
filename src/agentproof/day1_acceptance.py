from __future__ import annotations

import json
import uuid

from sqlalchemy import select

from agentproof.api.schemas.runs import GatePolicyInput, RunCreate, RunLimits
from agentproof.application.approve_golden_set import approve_golden_set
from agentproof.application.create_run import create_run
from agentproof.domain.enums import GoldenSetState, TestCaseReviewState
from agentproof.domain.state_machines import transition_case_review
from agentproof.infrastructure.audit import append_audit
from agentproof.infrastructure.db.models import GoldenSetVersion, Project, TestCase
from agentproof.infrastructure.db.session import SessionLocal
from agentproof.seed_demo import seed_demo


ACCEPTANCE_ACTOR = "day1-acceptance-reviewer"


def main() -> None:
    with SessionLocal.begin() as session:
        seeded = seed_demo(session, actor_id="day1-acceptance-seed")
        golden_id = uuid.UUID(seeded.golden_set_version_id)
        golden = session.get(GoldenSetVersion, golden_id)
        project = session.get(Project, golden.project_id)
        if golden.state == GoldenSetState.REVIEW_REQUIRED.value:
            for case in session.scalars(
                select(TestCase).where(TestCase.golden_set_version_id == golden.id)
            ):
                if case.review_status != "REVIEWED":
                    before = case.review_status
                    case.review_status = transition_case_review(
                        before, TestCaseReviewState.REVIEWED
                    ).value
                    append_audit(
                        session,
                        workspace_id=project.workspace_id,
                        actor_type="HUMAN",
                        actor_id=ACCEPTANCE_ACTOR,
                        action="test_case.reviewed",
                        entity_type="test_case",
                        entity_id=case.id,
                        before_state=before,
                        after_state=case.review_status,
                    )
            approve_golden_set(
                session,
                golden_set_version_id=golden.id,
                submitted_checksum=golden.checksum,
                actor_id=ACCEPTANCE_ACTOR,
            )
        elif golden.state != GoldenSetState.APPROVED.value:
            raise RuntimeError(f"unexpected demo Golden Set state: {golden.state}")

        command = RunCreate(
            golden_set_version_id=golden.id,
            target_version_id=uuid.UUID(seeded.target_version_id),
            mode="DEMO",
            limits=RunLimits(
                max_cases=1,
                max_concurrency=1,
                case_timeout_ms=20_000,
                budget_units=10_000,
            ),
            gate_policy=GatePolicyInput(),
        )
        run = create_run(
            session,
            project_id=project.id,
            command=command,
            idempotency_key=f"day1-acceptance-{golden.id}",
            actor_id=ACCEPTANCE_ACTOR,
            request_id="day1-acceptance",
        )
    print(json.dumps(run.response, ensure_ascii=False, sort_keys=True))


if __name__ == "__main__":
    main()
