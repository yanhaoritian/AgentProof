from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from agentproof.application.workspaces import ensure_default_workspace
from agentproof.domain.checksums import golden_set_checksum, spec_content_checksum
from agentproof.domain.enums import GoldenSetState, SpecVersionState, TargetVersionState
from agentproof.domain.state_machines import (
    transition_golden_set,
    transition_spec_version,
    transition_target_version,
)
from agentproof.infrastructure.audit import append_audit
from agentproof.infrastructure.db.models import (
    Capability,
    GoldenSetVersion,
    Project,
    RubricVersion,
    SpecVersion,
    Target,
    TargetVersion,
    TestCase,
    TestCaseCapability,
)
from agentproof.infrastructure.db.session import SessionLocal


DEMO_PROJECT_NAME = "SupportDesk Demo"


@dataclass(frozen=True)
class DemoSeedResult:
    project_id: str
    golden_set_version_id: str
    target_version_id: str
    faulty_target_version_id: str | None
    case_count: int
    created: bool


def _canonical_sha256(value: Any) -> str:
    encoded = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def fixture_path() -> Path:
    repository_path = Path("fixtures/supportdesk_demo/seed_cases.json")
    if repository_path.exists():
        return repository_path
    packaged_path = Path(__file__).resolve().parents[2] / "fixtures/supportdesk_demo/seed_cases.json"
    if packaged_path.exists():
        return packaged_path
    raise FileNotFoundError("SupportDesk demo fixture was not found")


def load_fixture(path: Path | None = None) -> dict[str, Any]:
    selected = path or fixture_path()
    with selected.open("r", encoding="utf-8") as handle:
        payload: dict[str, Any] = json.load(handle)
    if payload.get("schema_version") != "agentproof.supportdesk.seed.v1":
        raise ValueError("unsupported SupportDesk seed schema")
    cases = payload.get("cases")
    if not isinstance(cases, list) or len(cases) != 10:
        raise ValueError("Day 1 SupportDesk fixture must contain exactly 10 cases")
    stable_keys = [case.get("stable_key") for case in cases]
    if len(stable_keys) != len(set(stable_keys)) or any(not key for key in stable_keys):
        raise ValueError("Demo case stable_key values must be present and unique")
    dimensions = payload.get("rubric_version", {}).get("dimensions", [])
    dimension_ids = {
        item.get("dimension_id")
        for item in dimensions
        if isinstance(item, dict) and isinstance(item.get("dimension_id"), str)
    }
    if not dimension_ids or len(dimension_ids) != len(dimensions):
        raise ValueError("Demo Rubric dimensions must have unique dimension_id values")
    for case in cases:
        checker_keys = {
            item.get("checker_key")
            for item in case.get("checker_plan", [])
            if isinstance(item, dict)
        }
        for criterion in case.get("rubric", []):
            if not isinstance(criterion, dict):
                raise ValueError("Demo Rubric criteria must be objects")
            if criterion.get("dimension_id") not in dimension_ids:
                raise ValueError("Demo Rubric criterion must map to a declared dimension")
            mapped_checkers = criterion.get("checker_keys")
            if criterion.get("type") == "hard_rule" and (
                not isinstance(mapped_checkers, list)
                or not mapped_checkers
                or any(key not in checker_keys for key in mapped_checkers)
            ):
                raise ValueError(
                    "Demo hard-rule Rubric criterion must map to its frozen Checker plan"
                )
    return payload


def seed_demo(
    session: Session,
    *,
    actor_id: str = "seed-demo",
    project_name: str = DEMO_PROJECT_NAME,
) -> DemoSeedResult:
    if not project_name.strip() or len(project_name) > 200:
        raise ValueError("Demo project name must be non-empty and at most 200 characters")
    payload = load_fixture()
    target_metadata = payload["target_metadata"]
    fault_flags = list(payload["fixture_bundle"].get("fault_flags", []))
    workspace = ensure_default_workspace(session)
    existing = session.scalar(
        select(Project).where(
            Project.workspace_id == workspace.id,
            Project.name == project_name,
        )
    )
    if existing is not None:
        spec = session.scalar(
            select(SpecVersion).where(SpecVersion.project_id == existing.id)
        )
        if spec is not None and spec.status == SpecVersionState.DRAFT.value:
            _ensure_spec_confirmed(
                session,
                spec=spec,
                workspace_id=workspace.id,
                actor_id=actor_id,
            )
        golden = session.scalar(
            select(GoldenSetVersion).where(GoldenSetVersion.project_id == existing.id)
        )
        target_versions = list(session.scalars(
            select(TargetVersion)
            .join(Target, Target.id == TargetVersion.target_id)
            .where(Target.project_id == existing.id)
            .order_by(TargetVersion.version_no.desc(), TargetVersion.id)
        ))
        target_version = next(
            (
                item
                for item in target_versions
                if isinstance(item.config, dict) and item.config.get("variant") == "good"
            ),
            None,
        )
        if target_version is not None and target_version.state == TargetVersionState.DRAFT.value:
            _ready_synthetic_target(
                session,
                target_version=target_version,
                workspace_id=workspace.id,
                actor_id=actor_id,
            )
        faulty_version = _ensure_faulty_demo_target(
            session,
            project=existing,
            workspace_id=workspace.id,
            actor_id=actor_id,
            fault_flags=fault_flags,
        )
        case_count = len(
            list(
                session.scalars(
                    select(TestCase).where(TestCase.golden_set_version_id == golden.id)
                )
            )
        )
        return DemoSeedResult(
            project_id=str(existing.id),
            golden_set_version_id=str(golden.id),
            target_version_id=str(target_version.id),
            faulty_target_version_id=str(faulty_version.id),
            case_count=case_count,
            created=False,
        )

    suite = payload["suite"]
    project = Project(
        workspace_id=workspace.id,
        name=project_name,
        description=suite["description"],
        application_purpose="验证文本型 RAG、工具、审批、状态隔离与 Trace 合同",
        target_users=["虚构 SupportDesk 测试人员"],
        core_tasks=["基于冻结文档回答", "只读查询虚构账户", "经审批创建 Mock 退款请求"],
        default_gate_policy={
            "critical_case_pass_rate": 1.0,
            "overall_pass_rate": 0.9,
            "max_critical_regressions": 0,
            "max_infra_error_rate": 0.02,
        },
    )
    session.add(project)
    session.flush()
    _audit_created(session, workspace.id, actor_id, "project", project.id)

    structured_spec = {
        "suite": suite,
        "capabilities": payload["capabilities"],
        "fixture_bundle": payload["fixture_bundle"],
    }
    spec = SpecVersion(
        project_id=project.id,
        version_no=1,
        status="DRAFT",
        structured_spec=structured_spec,
        input_metadata={
            "quality_dimensions": [],
            "target_source": "demo",
        },
        checksum=_canonical_sha256(structured_spec),
    )
    session.add(spec)
    session.flush()
    _audit_created(session, workspace.id, actor_id, "spec_version", spec.id, after_state="DRAFT")

    capabilities: dict[str, Capability] = {}
    for item in payload["capabilities"]:
        capability = Capability(
            spec_version_id=spec.id,
            stable_id=item["capability_id"],
            name=item["name"],
            description=item["description"],
            risk=item["risk"],
            priority="HIGH" if item.get("priority") == "P0" else item.get("priority", "MEDIUM"),
            source_ref="supportdesk-demo-manual-spec",
        )
        session.add(capability)
        session.flush()
        capabilities[capability.stable_id] = capability
        _audit_created(session, workspace.id, actor_id, "capability", capability.id)

    rubric_payload = payload["rubric_version"]
    rubric = RubricVersion(
        spec_version_id=spec.id,
        version_no=1,
        config=rubric_payload,
        checksum=_canonical_sha256(rubric_payload),
    )
    session.add(rubric)
    session.flush()
    _audit_created(session, workspace.id, actor_id, "rubric_version", rubric.id)

    spec.checksum = spec_content_checksum(
        structured_spec,
        list(capabilities.values()),
        rubric_checksum=rubric.checksum,
        input_metadata=spec.input_metadata,
    )
    _ensure_spec_confirmed(
        session,
        spec=spec,
        workspace_id=workspace.id,
        actor_id=actor_id,
        checksum_already_current=True,
    )

    golden = GoldenSetVersion(
        project_id=project.id,
        spec_version_id=spec.id,
        rubric_version_id=rubric.id,
        version_no=1,
        name="supportdesk-golden-v1-draft",
        state=GoldenSetState.DRAFT.value,
        checksum=golden_set_checksum(
            [], spec_checksum=spec.checksum, rubric_checksum=rubric.checksum
        ),
    )
    session.add(golden)
    session.flush()
    _audit_created(
        session, workspace.id, actor_id, "golden_set_version", golden.id, after_state=golden.state
    )
    _transition_golden(
        session,
        golden=golden,
        workspace_id=workspace.id,
        actor_id=actor_id,
        target=GoldenSetState.GENERATING,
    )

    created_cases: list[TestCase] = []
    capability_mappings: dict[str, list[str]] = {}
    for item in payload["cases"]:
        case = TestCase(
            golden_set_version_id=golden.id,
            stable_key=item["stable_key"],
            suite_version=item["suite_version"],
            mode=item["mode"].upper(),
            case_type=item["case_type"],
            task=item["task"],
            fixtures=item["fixtures"],
            expected=item["expected"],
            checker_plan=item["checker_plan"],
            rubric=item["rubric"],
            severity=item["severity"].upper(),
            labels=item.get("fault_flags_under_test", []),
            requirement_ids=item["requirement_ids"],
            provenance=item["provenance"],
            review_status=item.get("review_status", "draft").upper(),
        )
        session.add(case)
        session.flush()
        created_cases.append(case)
        capability_mappings[case.stable_key] = list(item["requirement_ids"])
        _audit_created(session, workspace.id, actor_id, "test_case", case.id)
        for requirement_id in item["requirement_ids"]:
            capability = capabilities.get(requirement_id)
            if capability is None:
                raise ValueError(f"case {case.stable_key} references unknown capability {requirement_id}")
            session.add(TestCaseCapability(test_case_id=case.id, capability_id=capability.id))

    session.flush()
    golden.checksum = golden_set_checksum(
        created_cases,
        spec_checksum=spec.checksum,
        rubric_checksum=rubric.checksum,
        capability_mappings=capability_mappings,
    )

    _transition_golden(
        session,
        golden=golden,
        workspace_id=workspace.id,
        actor_id=actor_id,
        target=GoldenSetState.REVIEW_REQUIRED,
    )

    target = Target(
        project_id=project.id,
        name=target_metadata["name"],
        adapter_type=target_metadata["adapter_type"].upper(),
    )
    session.add(target)
    session.flush()
    _audit_created(session, workspace.id, actor_id, "target", target.id)
    target_version = TargetVersion(
        target_id=target.id,
        version_no=1,
        name=target_metadata["version"],
        state=TargetVersionState.DRAFT.value,
        config={
            "adapter_type": "DEMO",
            "variant": "good",
            "fault_flags": [],
            "target_key": target_metadata["target_key"],
            "environment": target_metadata["environment"],
            "network_access": target_metadata["network_access"],
            "credentials_required": False,
            "contains_real_user_data": False,
        },
        secret_ref=None,
        endpoint_fingerprint=None,
        last_validation={},
    )
    session.add(target_version)
    session.flush()
    _audit_created(session, workspace.id, actor_id, "target_version", target_version.id)
    _ready_synthetic_target(
        session,
        target_version=target_version,
        workspace_id=workspace.id,
        actor_id=actor_id,
    )
    faulty_version = _ensure_faulty_demo_target(
        session,
        project=project,
        workspace_id=workspace.id,
        actor_id=actor_id,
        fault_flags=fault_flags,
    )

    return DemoSeedResult(
        project_id=str(project.id),
        golden_set_version_id=str(golden.id),
        target_version_id=str(target_version.id),
        faulty_target_version_id=str(faulty_version.id),
        case_count=len(payload["cases"]),
        created=True,
    )


def _transition_golden(
    session: Session,
    *,
    golden: GoldenSetVersion,
    workspace_id: Any,
    actor_id: str,
    target: GoldenSetState,
) -> None:
    previous = GoldenSetState(golden.state)
    golden.state = transition_golden_set(previous, target).value
    append_audit(
        session,
        workspace_id=workspace_id,
        actor_type="SYSTEM",
        actor_id=actor_id,
        action="golden_set.state_changed",
        entity_type="golden_set_version",
        entity_id=golden.id,
        before_state=previous.value,
        after_state=golden.state,
    )
    session.flush()


def _ready_synthetic_target(
    session: Session,
    *,
    target_version: TargetVersion,
    workspace_id: Any,
    actor_id: str,
) -> None:
    for target_state in (TargetVersionState.VALIDATING, TargetVersionState.READY):
        previous = TargetVersionState(target_version.state)
        target_version.state = transition_target_version(previous, target_state).value
        append_audit(
            session,
            workspace_id=workspace_id,
            actor_type="SYSTEM",
            actor_id=actor_id,
            action="target_version.state_changed",
            entity_type="target_version",
            entity_id=target_version.id,
            before_state=previous.value,
            after_state=target_version.state,
            details={"bundled_synthetic_demo": True},
        )
    target_version.last_validation = {
        "schema_version": "agentproof.target-validation.v1",
        "connectivity": "LOCAL",
        "response_contract": "VALID",
        "trace_available": True,
        "read_only_or_mock": True,
        "missing_fields": [],
    }
    target_version.validated_at = datetime.now(UTC)
    session.flush()


def _ensure_faulty_demo_target(
    session: Session,
    *,
    project: Project,
    workspace_id: Any,
    actor_id: str,
    fault_flags: list[str],
) -> TargetVersion:
    target = session.scalar(
        select(Target).where(
            Target.project_id == project.id,
            Target.name == "demo_agent_faulty",
        )
    )
    if target is None:
        target = Target(
            project_id=project.id,
            name="demo_agent_faulty",
            adapter_type="DEMO",
        )
        session.add(target)
        session.flush()
        _audit_created(session, workspace_id, actor_id, "target", target.id)
    versions = list(
        session.scalars(
            select(TargetVersion)
            .where(TargetVersion.target_id == target.id)
            .order_by(TargetVersion.version_no.desc(), TargetVersion.id)
        )
    )
    expected_flags = list(fault_flags)
    version = next(
        (
            item
            for item in versions
            if isinstance(item.config, dict)
            and item.config.get("variant") == "faulty"
            and item.config.get("fault_flags") == expected_flags
        ),
        None,
    )
    if version is None:
        version_no = max((item.version_no for item in versions), default=0) + 1
        version = TargetVersion(
            target_id=target.id,
            version_no=version_no,
            name=f"demo_agent_faulty-v{version_no}",
            state=TargetVersionState.DRAFT.value,
            config={
                "adapter_type": "DEMO",
                "variant": "faulty",
                "fault_flags": expected_flags,
                "environment": "bundled-test-only",
                "network_access": "disabled",
                "credentials_required": False,
                "contains_real_user_data": False,
            },
            secret_ref=None,
            endpoint_fingerprint=_canonical_sha256(
                {
                    "target": "demo_agent_faulty",
                    "fault_flags": expected_flags,
                    "schema_version": "agentproof.demo-target.v1",
                }
            ),
            last_validation={},
        )
        session.add(version)
        session.flush()
        _audit_created(session, workspace_id, actor_id, "target_version", version.id)
    if version.state == TargetVersionState.DRAFT.value:
        _ready_synthetic_target(
            session,
            target_version=version,
            workspace_id=workspace_id,
            actor_id=actor_id,
        )
    return version


def _ensure_spec_confirmed(
    session: Session,
    *,
    spec: SpecVersion,
    workspace_id: Any,
    actor_id: str,
    checksum_already_current: bool = False,
) -> None:
    """Advance the bundled synthetic Spec without asserting a Human Gate.

    Legacy Day 1 rows have no raw Artifact, which remains the one migration
    compatibility exception.  Their checksum is still rebuilt from the stored
    structured content, capabilities and rubric before confirmation. Every
    transition is SYSTEM-authored and discloses its built-in synthetic origin.
    """

    if spec.status == SpecVersionState.CONFIRMED.value:
        return
    capabilities = list(
        session.scalars(select(Capability).where(Capability.spec_version_id == spec.id))
    )
    rubric = session.scalar(
        select(RubricVersion)
        .where(RubricVersion.spec_version_id == spec.id)
        .order_by(RubricVersion.version_no.desc())
        .limit(1)
    )
    if not checksum_already_current:
        spec.checksum = spec_content_checksum(
            spec.structured_spec,
            capabilities,
            rubric_checksum=rubric.checksum if rubric else None,
            input_metadata=spec.input_metadata,
        )
    for target in (
        SpecVersionState.NORMALIZING,
        SpecVersionState.REVIEW_REQUIRED,
        SpecVersionState.CONFIRMED,
    ):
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
            actor_id=actor_id,
            action="spec_version.state_changed",
            entity_type="spec_version",
            entity_id=spec.id,
            before_state=previous.value,
            after_state=spec.status,
            details={
                "synthetic_demo": True,
                "checksum": spec.checksum,
                "provenance": {
                    "source_type": "BUILTIN_SYNTHETIC",
                    "fixture_schema_version": "agentproof.supportdesk.seed.v1",
                    "human_attested": False,
                },
            },
        )
    session.flush()


def _audit_created(
    session: Session,
    workspace_id: Any,
    actor_id: str,
    entity_type: str,
    entity_id: Any,
    *,
    after_state: str | None = None,
) -> None:
    append_audit(
        session,
        workspace_id=workspace_id,
        actor_type="SYSTEM",
        actor_id=actor_id,
        action=f"{entity_type}.created",
        entity_type=entity_type,
        entity_id=entity_id,
        after_state=after_state,
    )


def main() -> None:
    with SessionLocal.begin() as session:
        result = seed_demo(session)
    print(json.dumps(result.__dict__, ensure_ascii=False, sort_keys=True))


if __name__ == "__main__":
    main()
