import uuid

from agentproof.application.evaluation_dispatch import (
    CHECKER_STAGE_VERSION,
    checker_job_dedupe_key,
)


def test_checker_job_dedupe_key_is_stable_and_stage_versioned() -> None:
    run_id = uuid.UUID("00000000-0000-0000-0000-000000000011")
    case_id = uuid.UUID("00000000-0000-0000-0000-000000000022")

    first = checker_job_dedupe_key(run_id=run_id, test_case_id=case_id)
    repeated = checker_job_dedupe_key(run_id=run_id, test_case_id=case_id)
    next_case = checker_job_dedupe_key(
        run_id=run_id,
        test_case_id=uuid.UUID("00000000-0000-0000-0000-000000000023"),
    )
    next_version = checker_job_dedupe_key(
        run_id=run_id,
        test_case_id=case_id,
        stage_version=f"{CHECKER_STAGE_VERSION}-next",
    )

    assert first == repeated
    assert len(first) == 64
    assert first != next_case
    assert first != next_version
