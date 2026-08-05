from __future__ import annotations

import asyncio
import hashlib
import json
import os
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from sqlalchemy import select

from agentproof.api.schemas.runs import GatePolicyInput, RunCreate, RunLimits
from agentproof.api.schemas.targets import (
    DryRunRequest,
    JSONLReplayTargetConfig,
    TargetCreate,
    TargetVersionCreate,
)
from agentproof.application.create_run import create_run
from agentproof.application.report_access import load_report_download
from agentproof.application.runner_processor import process_one_runner_job
from agentproof.application.target_workflow import (
    create_target,
    create_target_version,
    enqueue_target_validation,
)
from agentproof.config import Settings
from agentproof.day7_demo import drain_demo_run, ensure_day7_golden
from agentproof.domain.checksums import canonical_sha256
from agentproof.infrastructure.artifacts import LocalArtifactStore
from agentproof.infrastructure.db import models as db_models
from agentproof.infrastructure.db.session import SessionLocal
from agentproof.seed_demo import seed_demo


pytestmark = pytest.mark.integration


def _synthetic_jsonl(case_keys: list[str]) -> str:
    now = datetime(2026, 8, 5, 0, 0, tzinfo=UTC)
    lines: list[str] = []
    for case_no, case_key in enumerate(case_keys, start=1):
        trace_id = uuid.uuid5(uuid.NAMESPACE_URL, f"agentproof:jsonl:{case_key}")
        root_span = f"{case_no:016x}"
        for seq, event_type, name, payload, parent in (
            (1, "case.input", case_key, {"stable_key": case_key}, None),
            (
                2,
                "final.answer",
                "final",
                {
                    "text": f"合成离线回答 {case_key}",
                    "usage": {
                        "input_tokens": 3,
                        "output_tokens": 4,
                        "cost_units": 0,
                    },
                    "model": "offline-synthetic-v1",
                },
                root_span,
            ),
        ):
            event = {
                "schema_version": "agentproof.trace-event.v1",
                "event_id": str(
                    uuid.uuid5(
                        uuid.NAMESPACE_URL,
                        f"agentproof:jsonl:{case_key}:event:{seq}",
                    )
                ),
                "trace_id": str(trace_id),
                "case_key": case_key,
                "external_trace_id": None,
                "span_id": root_span if seq == 1 else f"{case_no + 1000:016x}",
                "parent_span_id": parent,
                "seq": seq,
                "timestamp": (
                    now + timedelta(seconds=case_no, milliseconds=seq)
                ).isoformat(),
                "event_type": event_type,
                "operation": "offline_replay",
                "name": name,
                "status": "success",
                "payload": payload,
                "payload_sha256": canonical_sha256(payload),
                "state_before_hash": None,
                "state_after_hash": None,
                "approval_id": None,
                "evidence_refs": [],
                "redaction_applied": True,
            }
            lines.append(json.dumps(event, ensure_ascii=False, separators=(",", ":")))
    return "\n".join(lines)


def test_jsonl_replay_runs_through_report_without_network(tmp_path: Path) -> None:
    settings = Settings(
        database_url=os.environ["DATABASE_URL"],
        artifact_root=tmp_path / "artifacts",
        agentproof_code_sha="jsonl-e2e-test",
        agentproof_image_digest="jsonl-e2e-test",
    )
    store = LocalArtifactStore(settings.artifact_root)
    with SessionLocal.begin() as session:
        seeded = seed_demo(session, actor_id="jsonl-e2e-seed")
        golden = ensure_day7_golden(
            session,
            seeded=seeded,
            repetitions=1,
            acknowledge_synthetic_fixture_review=True,
            actor_id="test-only-synthetic-reviewer",
        )
        cases = list(
            session.scalars(
                select(db_models.TestCase)
                .where(
                    db_models.TestCase.golden_set_version_id == golden.id
                )
                .order_by(db_models.TestCase.stable_key)
            )
        )
        case_keys = [item.stable_key for item in cases]
        content = _synthetic_jsonl(case_keys)
        target = create_target(
            session,
            project_id=uuid.UUID(seeded.project_id),
            command=TargetCreate(name="day7-jsonl", adapter_type="JSONL_REPLAY"),
            idempotency_key="day7-jsonl-target",
            actor_id="jsonl-e2e",
            request_id="jsonl-e2e",
        )
        version = create_target_version(
            session,
            target_id=uuid.UUID(str(target.response["id"])),
            command=TargetVersionCreate(
                name="day7-jsonl-v1",
                config=JSONLReplayTargetConfig(
                    adapter_type="JSONL_REPLAY",
                    jsonl_content=content,
                    expected_sha256=hashlib.sha256(content.encode("utf-8")).hexdigest(),
                    data_classification="fully_synthetic",
                ),
            ),
            artifact_store=store,
            validated_http=None,
            idempotency_key="day7-jsonl-version",
            actor_id="jsonl-e2e",
            request_id="jsonl-e2e",
        )
        target_version_id = uuid.UUID(str(version.response["id"]))
        enqueue_target_validation(
            session,
            target_version_id=target_version_id,
            command=DryRunRequest(test_case_id=cases[0].id),
            idempotency_key="day7-jsonl-validation",
            actor_id="jsonl-e2e",
            request_id="jsonl-e2e",
        )

    assert asyncio.run(
        process_one_runner_job(owner="jsonl-e2e-validator", settings=settings)
    )
    with SessionLocal.begin() as session:
        target_version = session.get(db_models.TargetVersion, target_version_id)
        assert target_version is not None and target_version.state == "READY"
        run_result = create_run(
            session,
            project_id=uuid.UUID(seeded.project_id),
            command=RunCreate(
                golden_set_version_id=golden.id,
                target_version_id=target_version_id,
                mode="JSONL_REPLAY",
                enable_judge=False,
                limits=RunLimits(
                    max_cases=len(case_keys),
                    max_concurrency=2,
                    case_timeout_ms=20_000,
                    budget_units=20_000,
                ),
                gate_policy=GatePolicyInput(),
            ),
            idempotency_key="day7-jsonl-formal-run",
            actor_id="jsonl-e2e",
            request_id="jsonl-e2e",
        )
        run_id = uuid.UUID(str(run_result.response["id"]))

    asyncio.run(drain_demo_run(run_id, settings=settings))

    with SessionLocal() as session:
        report = session.scalar(
            select(db_models.Report).where(db_models.Report.run_id == run_id)
        )
        assert report is not None
        assert report.scope["valid_cases"] + report.scope["inconclusive_cases"] == len(
            case_keys
        )
        assert report.judge_calibration["status"] == "DISABLED"
        html = load_report_download(
            session,
            report_id=report.id,
            download_format="html",
            artifact_store=store,
        )
        assert html.media_type == "text/html"
        assert b"<script" not in html.content.lower()
        assert report.artifact_hashes["report_html"] == hashlib.sha256(
            html.content
        ).hexdigest()
