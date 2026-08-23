from __future__ import annotations

import uuid
from types import SimpleNamespace

from agentproof.application import runner_processor
from agentproof.domain.checksums import canonical_sha256


def test_jsonl_replay_matches_its_frozen_target_adapter_binding(monkeypatch) -> None:
    project_id = uuid.uuid4()
    run_id = uuid.uuid4()
    target_id = uuid.uuid4()
    target_version_id = uuid.uuid4()
    golden_id = uuid.uuid4()
    case_id = uuid.uuid4()
    case_key = "synthetic-jsonl-case"
    case_checksum = "c" * 64
    golden_checksum = "g" * 64
    target_config = {"adapter_type": "JSONL_REPLAY"}
    snapshot = {
        "schema_version": "agentproof.run-snapshot.v1",
        "target_version_id": str(target_version_id),
        "golden_set_version_id": str(golden_id),
        "target_config_sha256": canonical_sha256(target_config),
        "target_secret_ref_configured": False,
        "target_secret_ref_sha256": None,
        "golden_set_checksum": golden_checksum,
        "selected_case_stable_keys": [case_key],
        "case_contract_sha256": {case_key: case_checksum},
        "harness_comparability": {"mode": "JSONL_REPLAY"},
    }
    monkeypatch.setattr(
        runner_processor,
        "case_contract_checksum",
        lambda _case: case_checksum,
    )

    runner_processor._validate_formal_frozen_inputs(
        job=SimpleNamespace(run_id=run_id),
        run=SimpleNamespace(
            id=run_id,
            project_id=project_id,
            target_version_id=target_version_id,
            golden_set_version_id=golden_id,
            mode="JSONL_REPLAY",
            frozen_snapshot=snapshot,
        ),
        execution=SimpleNamespace(run_id=run_id, test_case_id=case_id),
        target=SimpleNamespace(
            id=target_id,
            project_id=project_id,
            adapter_type="JSONL_REPLAY",
        ),
        target_version=SimpleNamespace(
            id=target_version_id,
            target_id=target_id,
            config=target_config,
            secret_ref=None,
        ),
        golden=SimpleNamespace(
            id=golden_id,
            project_id=project_id,
            checksum=golden_checksum,
        ),
        case=SimpleNamespace(
            id=case_id,
            stable_key=case_key,
            golden_set_version_id=golden_id,
        ),
    )
