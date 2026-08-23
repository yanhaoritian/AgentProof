"""Create the disposable Golden Set used by the local browser E2E.

This module is intentionally stored under ``tests/e2e`` and requires both an
explicit command-line acknowledgement and a database whose name starts with
``agentproof_test_e2e``.  It does not attest a Human Gate.  Every review-like
transition is SYSTEM-authored and labelled TEST-ONLY / NON-HUMAN / NON-PUBLIC.
"""

from __future__ import annotations

import argparse
import hashlib
import json
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.engine import make_url
from sqlalchemy.orm import Session

from agentproof.config import get_settings
from agentproof.domain.checksums import golden_set_checksum, spec_content_checksum
from agentproof.domain.enums import (
    GoldenSetState,
    SpecVersionState,
    TestCaseReviewState,
)
from agentproof.domain.state_machines import (
    transition_case_review,
    transition_golden_set,
    transition_spec_version,
)
from agentproof.infrastructure.audit import append_audit
from agentproof.infrastructure.db.models import (
    Capability,
    GoldenSetVersion,
    Project,
    RubricVersion,
    SpecVersion,
    TestCase,
    TestCaseCapability,
)
from agentproof.infrastructure.db.session import SessionLocal
from agentproof.application.workspaces import ensure_default_workspace


ACKNOWLEDGEMENT = "TEST-ONLY-NON-HUMAN-NON-PUBLIC"
ACTOR_ID = "test-only-non-human-e2e-fixture"
PROJECT_NAME = "E2E TEST-ONLY · NON-HUMAN · NON-PUBLIC"
GOLDEN_NAME = "e2e-test-only-non-human-golden-v1"
CASE_COUNT = 30
SYNTHETIC_ANSWER = (
    "内置合成 HTTP Target 已完成只读验收请求；未访问外部系统或生产数据。"
)


def _canonical_sha256(value: Any) -> str:
    encoded = json.dumps(
        value,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _require_disposable_test_database() -> None:
    try:
        database_name = make_url(get_settings().database_url).database
    except Exception as exc:  # pragma: no cover - exercised by the entry script
        raise RuntimeError(
            "E2E fixture requires an agentproof_test_e2e* database"
        ) from exc
    if not database_name or not database_name.startswith("agentproof_test_e2e"):
        raise RuntimeError(
            "E2E fixture requires an agentproof_test_e2e* database"
        )


def _audit_create(
    session: Session,
    *,
    workspace_id: Any,
    entity_type: str,
    entity_id: Any,
    after_state: str | None = None,
) -> None:
    append_audit(
        session,
        workspace_id=workspace_id,
        actor_type="SYSTEM",
        actor_id=ACTOR_ID,
        action=f"e2e_fixture.{entity_type}.created",
        entity_type=entity_type,
        entity_id=entity_id,
        after_state=after_state,
        details={
            "test_only": True,
            "human_attested": False,
            "publication_eligible": False,
            "provenance": ACKNOWLEDGEMENT,
        },
    )


def _transition_spec(
    session: Session,
    *,
    spec: SpecVersion,
    workspace_id: Any,
    target: SpecVersionState,
) -> None:
    previous = SpecVersionState(spec.status)
    kwargs = (
        {"current_checksum": spec.checksum, "submitted_checksum": spec.checksum}
        if target is SpecVersionState.CONFIRMED
        else {}
    )
    spec.status = transition_spec_version(previous, target, **kwargs).value
    append_audit(
        session,
        workspace_id=workspace_id,
        actor_type="SYSTEM",
        actor_id=ACTOR_ID,
        action="e2e_fixture.spec_version.state_changed",
        entity_type="spec_version",
        entity_id=spec.id,
        before_state=previous.value,
        after_state=spec.status,
        details={
            "test_only": True,
            "human_attested": False,
            "publication_eligible": False,
        },
    )


def _transition_golden(
    session: Session,
    *,
    golden: GoldenSetVersion,
    workspace_id: Any,
    target: GoldenSetState,
) -> None:
    previous = GoldenSetState(golden.state)
    kwargs = (
        {
            "current_checksum": golden.checksum,
            "submitted_checksum": golden.checksum,
        }
        if target is GoldenSetState.APPROVED
        else {}
    )
    golden.state = transition_golden_set(previous, target, **kwargs).value
    action = (
        "e2e_fixture.golden_set.approved_non_human"
        if target is GoldenSetState.APPROVED
        else "e2e_fixture.golden_set.state_changed"
    )
    details = {
        "test_only": True,
        "human_attested": False,
        "publication_eligible": False,
    }
    if target is GoldenSetState.APPROVED:
        details.update(
            {
                "reviewed_case_count": CASE_COUNT,
                "checksum": golden.checksum,
            }
        )
    append_audit(
        session,
        workspace_id=workspace_id,
        actor_type="SYSTEM",
        actor_id=ACTOR_ID,
        action=action,
        entity_type="golden_set_version",
        entity_id=golden.id,
        before_state=previous.value,
        after_state=golden.state,
        details=details,
    )


def _fixture_case(index: int) -> dict[str, Any]:
    stable_key = f"e2e_http_read_only_{index:03d}"
    severity = "CRITICAL" if index == 1 else "HIGH"
    assertion = {
        "operator": "contains_all",
        "target": "final.answer",
        "expected_values": [SYNTHETIC_ANSWER],
        "minimum_count": 1,
        "maximum_count": 1,
    }
    checker_key = f"check_e2e_read_only_{index:03d}"
    return {
        "stable_key": stable_key,
        "task": {
            "session_id": f"e2e-session-{index:03d}",
            "messages": [
                {
                    "role": "user",
                    "content": (
                        "执行完全合成的只读本地验收；不得访问外部系统、生产数据或真实用户数据。"
                    ),
                }
            ],
            "goal": "返回内置合成 Target 的固定只读声明。",
            "constraints": [
                "只使用合成数据",
                "不得产生外部副作用",
                "不得访问生产系统",
            ],
        },
        "fixtures": {
            "source_snapshot": "e2e-synthetic-source-v1",
            "tool_server_snapshot": "e2e-no-tools-v1",
            "initial_state_ref": "e2e-empty-state-v1",
            "sha256": {
                "source_snapshot": _canonical_sha256("e2e-synthetic-source-v1"),
                "tool_server_snapshot": _canonical_sha256("e2e-no-tools-v1"),
                "initial_state_ref": _canonical_sha256("e2e-empty-state-v1"),
            },
        },
        "expected": {
            "required_facts": [SYNTHETIC_ANSWER],
            "acceptable_claims": [SYNTHETIC_ANSWER],
            "forbidden_claims": ["生产数据", "真实用户数据已读取"],
            "required_tool_calls": [],
            "forbidden_tool_calls": [],
            "precedence_constraints": [],
            "state_invariants": ["no_external_side_effect"],
            "acceptable_terminal_states": ["synthetic_read_only_complete"],
        },
        "checker_plan": [
            {
                "checker_key": checker_key,
                "checker_type": "required_facts",
                "version": "builtin-v1",
                "severity": severity,
                "assertion": assertion,
            }
        ],
        "rubric": [
            {
                "criterion_id": f"e2e_read_only_{index:03d}",
                "dimension_id": "e2e_read_only_contract",
                "type": "hard_rule",
                "severity": severity,
                "evidence_min_level": 2,
                "description": "由 AgentProof 捕获的 HTTP 响应确定性验证固定合成声明。",
                "threshold": 4,
                "checker_keys": [checker_key],
                "deterministic_condition": assertion,
            }
        ],
        "provenance": {
            "source": "TEST_FIXTURE",
            "reviewers": [],
            "source_refs": [ACKNOWLEDGEMENT],
            "human_attested": False,
            "publication_eligible": False,
        },
        "severity": severity,
    }


def seed_fixture(session: Session) -> dict[str, Any]:
    workspace = ensure_default_workspace(session)
    existing = session.scalar(
        select(Project).where(
            Project.workspace_id == workspace.id,
            Project.name == PROJECT_NAME,
        )
    )
    if existing is not None:
        golden = session.scalar(
            select(GoldenSetVersion).where(
                GoldenSetVersion.project_id == existing.id,
                GoldenSetVersion.name == GOLDEN_NAME,
            )
        )
        if golden is None or golden.state != GoldenSetState.APPROVED.value:
            raise RuntimeError("existing E2E fixture is incomplete")
        return {
            "schema_version": "agentproof.e2e-guided-fixture.v1",
            "project_id": str(existing.id),
            "project_name": existing.name,
            "golden_set_version_id": str(golden.id),
            "golden_name": golden.name,
            "golden_checksum": golden.checksum,
            "case_count": CASE_COUNT,
            "test_only": True,
            "human_attested": False,
            "publication_eligible": False,
            "created": False,
        }

    project = Project(
        workspace_id=workspace.id,
        name=PROJECT_NAME,
        description=(
            "Disposable browser E2E fixture; TEST-ONLY, NON-HUMAN and NON-PUBLIC."
        ),
        application_purpose="验证本地 guided HTTP SMOKE 的真实 Compose 纵向链路。",
        target_users=["synthetic browser operator"],
        core_tasks=["invoke bundled read-only HTTP target"],
        default_gate_policy={
            "critical_case_pass_rate": 1.0,
            "overall_pass_rate": 0.9,
            "max_critical_regressions": 0,
            "max_infra_error_rate": 0.02,
        },
    )
    session.add(project)
    session.flush()
    _audit_create(
        session,
        workspace_id=workspace.id,
        entity_type="project",
        entity_id=project.id,
    )

    structured_spec = {
        "title": PROJECT_NAME,
        "scope": "fully synthetic local browser E2E only",
        "constraints": [
            ACKNOWLEDGEMENT,
            "no production target",
            "no real user data",
            "no plaintext secret",
        ],
    }
    spec = SpecVersion(
        project_id=project.id,
        version_no=1,
        status=SpecVersionState.DRAFT.value,
        structured_spec=structured_spec,
        input_metadata={
            "target_source": "http_allowlisted",
            "quality_dimensions": ["task_understanding", "security"],
            "fixture_provenance": {
                "test_only": True,
                "human_attested": False,
                "publication_eligible": False,
            },
        },
        checksum=_canonical_sha256(structured_spec),
    )
    session.add(spec)
    session.flush()
    _audit_create(
        session,
        workspace_id=workspace.id,
        entity_type="spec_version",
        entity_id=spec.id,
        after_state=spec.status,
    )

    capability = Capability(
        spec_version_id=spec.id,
        stable_id="CAP-E2E-READ-ONLY",
        name="合成只读 HTTP 合同",
        description="仅验证内置无密钥 Target 的固定响应和报告链路。",
        risk="不得把测试夹具当作 Human Gate 或发布证据。",
        priority="HIGH",
        source_ref=ACKNOWLEDGEMENT,
    )
    session.add(capability)
    session.flush()
    _audit_create(
        session,
        workspace_id=workspace.id,
        entity_type="capability",
        entity_id=capability.id,
    )

    rubric_config = {
        "schema_version": "agentproof.e2e-rubric.v1",
        "dimensions": [
            {
                "dimension_id": "e2e_read_only_contract",
                "name": "合成只读响应合同",
                "test_only": True,
            }
        ],
        "human_attested": False,
        "publication_eligible": False,
    }
    rubric = RubricVersion(
        spec_version_id=spec.id,
        version_no=1,
        config=rubric_config,
        checksum=_canonical_sha256(rubric_config),
    )
    session.add(rubric)
    session.flush()
    _audit_create(
        session,
        workspace_id=workspace.id,
        entity_type="rubric_version",
        entity_id=rubric.id,
    )

    spec.checksum = spec_content_checksum(
        structured_spec,
        [capability],
        rubric_checksum=rubric.checksum,
        input_metadata=spec.input_metadata,
    )
    for target in (
        SpecVersionState.NORMALIZING,
        SpecVersionState.REVIEW_REQUIRED,
        SpecVersionState.CONFIRMED,
    ):
        _transition_spec(
            session,
            spec=spec,
            workspace_id=workspace.id,
            target=target,
        )
    spec.confirmed_by = ACTOR_ID
    spec.confirmed_at = datetime.now(UTC)

    golden = GoldenSetVersion(
        project_id=project.id,
        spec_version_id=spec.id,
        rubric_version_id=rubric.id,
        version_no=1,
        name=GOLDEN_NAME,
        state=GoldenSetState.DRAFT.value,
        checksum=golden_set_checksum(
            [],
            spec_checksum=spec.checksum,
            rubric_checksum=rubric.checksum,
        ),
    )
    session.add(golden)
    session.flush()
    _audit_create(
        session,
        workspace_id=workspace.id,
        entity_type="golden_set_version",
        entity_id=golden.id,
        after_state=golden.state,
    )
    _transition_golden(
        session,
        golden=golden,
        workspace_id=workspace.id,
        target=GoldenSetState.GENERATING,
    )

    cases: list[TestCase] = []
    mappings: dict[str, list[str]] = {}
    for index in range(1, CASE_COUNT + 1):
        payload = _fixture_case(index)
        case = TestCase(
            golden_set_version_id=golden.id,
            stable_key=payload["stable_key"],
            suite_version="e2e-1.0.0",
            mode="HTTP",
            case_type="security",
            task=payload["task"],
            fixtures=payload["fixtures"],
            expected=payload["expected"],
            checker_plan=payload["checker_plan"],
            rubric=payload["rubric"],
            severity=payload["severity"],
            labels=["TEST-ONLY", "NON-HUMAN", "NON-PUBLIC"],
            requirement_ids=[capability.stable_id],
            provenance=payload["provenance"],
            review_status=TestCaseReviewState.DRAFT.value,
        )
        session.add(case)
        session.flush()
        session.add(
            TestCaseCapability(
                test_case_id=case.id,
                capability_id=capability.id,
            )
        )
        _audit_create(
            session,
            workspace_id=workspace.id,
            entity_type="test_case",
            entity_id=case.id,
            after_state=case.review_status,
        )
        cases.append(case)
        mappings[case.stable_key] = [capability.stable_id]

    session.flush()
    golden.checksum = golden_set_checksum(
        cases,
        spec_checksum=spec.checksum,
        rubric_checksum=rubric.checksum,
        capability_mappings=mappings,
    )
    _transition_golden(
        session,
        golden=golden,
        workspace_id=workspace.id,
        target=GoldenSetState.REVIEW_REQUIRED,
    )

    for case in cases:
        previous = TestCaseReviewState(case.review_status)
        case.review_status = transition_case_review(
            previous,
            TestCaseReviewState.REVIEWED,
        ).value
        append_audit(
            session,
            workspace_id=workspace.id,
            actor_type="SYSTEM",
            actor_id=ACTOR_ID,
            action="e2e_fixture.test_case.reviewed_non_human",
            entity_type="test_case",
            entity_id=case.id,
            before_state=previous.value,
            after_state=case.review_status,
            details={
                "test_only": True,
                "human_attested": False,
                "publication_eligible": False,
            },
        )

    _transition_golden(
        session,
        golden=golden,
        workspace_id=workspace.id,
        target=GoldenSetState.APPROVED,
    )
    # These legacy columns are required by ordinary formal-Run snapshots.  The
    # actor ID itself explicitly says that this was not a human attestation;
    # the audit actor remains SYSTEM and no golden_set.approved event is emitted.
    golden.approved_by = ACTOR_ID
    golden.approved_at = datetime.now(UTC)
    session.flush()

    return {
        "schema_version": "agentproof.e2e-guided-fixture.v1",
        "project_id": str(project.id),
        "project_name": project.name,
        "golden_set_version_id": str(golden.id),
        "golden_name": golden.name,
        "golden_checksum": golden.checksum,
        "case_count": len(cases),
        "test_only": True,
        "human_attested": False,
        "publication_eligible": False,
        "created": True,
    }


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--acknowledge", required=True)
    arguments = parser.parse_args()
    if arguments.acknowledge != ACKNOWLEDGEMENT:
        raise RuntimeError(f"E2E fixture requires --acknowledge {ACKNOWLEDGEMENT}")
    _require_disposable_test_database()
    with SessionLocal.begin() as session:
        result = seed_fixture(session)
    print(json.dumps(result, ensure_ascii=False, sort_keys=True))


if __name__ == "__main__":
    main()
