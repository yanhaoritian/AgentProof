import hashlib
import json
from typing import Any


def canonical_sha256(value: Any) -> str:
    encoded = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def capability_snapshot(capability: Any) -> dict[str, Any]:
    return {
        "stable_id": capability.stable_id,
        "name": capability.name,
        "description": capability.description,
        "risk": capability.risk,
        "priority": capability.priority,
        "source_ref": capability.source_ref,
    }


def case_snapshot(case: Any) -> dict[str, Any]:
    return {
        "stable_key": case.stable_key,
        "suite_version": case.suite_version,
        "mode": case.mode,
        "case_type": case.case_type,
        "task": case.task,
        "fixtures": case.fixtures,
        "expected": case.expected,
        "checker_plan": case.checker_plan,
        "rubric": case.rubric,
        "severity": case.severity,
        "labels": case.labels,
        "requirement_ids": case.requirement_ids,
        "provenance": case.provenance,
    }


def case_contract_checksum(case: Any) -> str:
    """Hash the frozen fields that determine one Case's evaluation contract."""

    return canonical_sha256(
        {
            "suite_version": case.suite_version,
            "task": case.task,
            "fixtures": case.fixtures,
            "expected": case.expected,
            "checker_plan": case.checker_plan,
            "rubric": case.rubric,
            "severity": case.severity,
        }
    )


def spec_content_checksum(
    structured_spec: dict[str, Any],
    capabilities: list[Any],
    *,
    raw_artifact_sha256: str | None = None,
    rubric_checksum: str | None = None,
    input_metadata: dict[str, Any] | None = None,
) -> str:
    payload = {
        "schema_version": "agentproof.spec-checksum.v1",
        "raw_artifact_sha256": raw_artifact_sha256,
        "rubric_checksum": rubric_checksum,
        "structured_spec": structured_spec,
        "capabilities": [
            capability_snapshot(item)
            for item in sorted(capabilities, key=lambda item: item.stable_id)
        ],
    }
    # Migrated historical rows use an empty object and retain the exact v1
    # checksum contract. New setup flows always persist non-empty, validated
    # metadata and bind it under a new checksum schema version.
    if input_metadata:
        payload["schema_version"] = "agentproof.spec-checksum.v2"
        payload["input_metadata"] = input_metadata
    return canonical_sha256(payload)


def golden_set_checksum(
    cases: list[Any],
    *,
    spec_checksum: str | None = None,
    rubric_checksum: str | None = None,
    capability_mappings: dict[str, list[str]] | None = None,
) -> str:
    mappings = capability_mappings or {
        item.stable_key: list(item.requirement_ids) for item in cases
    }
    return canonical_sha256(
        {
            "schema_version": "agentproof.golden-checksum.v1",
            "spec_checksum": spec_checksum,
            "rubric_checksum": rubric_checksum,
            "cases": [case_snapshot(item) for item in sorted(cases, key=lambda item: item.stable_key)],
            "capability_mappings": {
                stable_key: sorted(set(stable_ids))
                for stable_key, stable_ids in sorted(mappings.items())
            },
        }
    )
