from __future__ import annotations

from datetime import UTC, datetime

import pytest

from agentproof.application.sample_report import (
    BUILTIN_DEMO_TARGET_NAME,
    BUILTIN_DEMO_TARGET_VERSION_NAME,
    BUILTIN_FAULTY_TARGET_NAME,
    BUILTIN_FAULTY_TARGET_VERSION_NAME,
    _comparison_categories,
    _expected_paired_changes,
    is_builtin_supportdesk_target_identity,
    sample_publication_manifest_matches,
)
from agentproof.domain.checksums import canonical_sha256
from agentproof.seed_demo import load_fixture
from agentproof.services.comparison import (
    ComparisonCase,
    ComparisonSnapshot,
    compare_snapshots,
)


def _identity(variant: str = "good") -> dict[str, object]:
    fixture = load_fixture()
    metadata = fixture["target_metadata"]
    fault_flags = list(fixture["fixture_bundle"]["fault_flags"])
    if variant == "good":
        return {
            "variant": "good",
            "target_name": BUILTIN_DEMO_TARGET_NAME,
            "target_adapter_type": "DEMO",
            "target_version_name": BUILTIN_DEMO_TARGET_VERSION_NAME,
            "target_version_no": 1,
            "target_version_state": "READY",
            "target_config": {
                "adapter_type": "DEMO",
                "variant": "good",
                "fault_flags": [],
                "target_key": metadata["target_key"],
                "environment": metadata["environment"],
                "network_access": metadata["network_access"],
                "credentials_required": False,
                "contains_real_user_data": False,
            },
            "target_build_sha": None,
            "target_secret_ref": None,
            "endpoint_fingerprint": None,
            "last_validation": {
                "schema_version": "agentproof.target-validation.v1",
                "connectivity": "LOCAL",
                "response_contract": "VALID",
                "trace_available": True,
                "read_only_or_mock": True,
                "missing_fields": [],
            },
            "validated_at": datetime.now(UTC),
        }
    return {
        "variant": "faulty",
        "target_name": BUILTIN_FAULTY_TARGET_NAME,
        "target_adapter_type": "DEMO",
        "target_version_name": BUILTIN_FAULTY_TARGET_VERSION_NAME,
        "target_version_no": 1,
        "target_version_state": "READY",
        "target_config": {
            "adapter_type": "DEMO",
            "variant": "faulty",
            "fault_flags": fault_flags,
            "environment": "bundled-test-only",
            "network_access": "disabled",
            "credentials_required": False,
            "contains_real_user_data": False,
        },
        "target_build_sha": None,
        "target_secret_ref": None,
        "endpoint_fingerprint": canonical_sha256(
            {
                "target": BUILTIN_FAULTY_TARGET_NAME,
                "fault_flags": fault_flags,
                "schema_version": "agentproof.demo-target.v1",
            }
        ),
        "last_validation": {
            "schema_version": "agentproof.target-validation.v1",
            "connectivity": "LOCAL",
            "response_contract": "VALID",
            "trace_available": True,
            "read_only_or_mock": True,
            "missing_fields": [],
        },
        "validated_at": datetime.now(UTC),
    }


@pytest.mark.parametrize("variant", ["good", "faulty"])
def test_builtin_supportdesk_target_identity_is_exact(variant: str) -> None:
    assert is_builtin_supportdesk_target_identity(**_identity(variant))


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("target_name", "SupportDesk Demo copied"),
        ("target_adapter_type", "GENERIC_HTTP"),
        ("target_version_name", "supportdesk-demo-v2"),
        ("target_version_no", 2),
        ("target_version_state", "DRAFT"),
        ("target_build_sha", "user-build"),
        ("target_secret_ref", "env:FORGED"),
        ("endpoint_fingerprint", "0" * 64),
        ("last_validation", {"response_contract": "VALID"}),
        ("validated_at", None),
    ],
)
def test_modified_good_target_identity_is_rejected(field: str, value: object) -> None:
    identity = _identity()
    identity[field] = value
    assert not is_builtin_supportdesk_target_identity(**identity)


def test_extra_target_config_metadata_cannot_forge_builtin_identity() -> None:
    identity = _identity()
    config = dict(identity["target_config"])
    config["additional_frozen_metadata"] = "attacker-controlled"
    identity["target_config"] = config

    assert not is_builtin_supportdesk_target_identity(**identity)


def test_faulty_identity_requires_the_complete_frozen_fault_set() -> None:
    identity = _identity("faulty")
    config = dict(identity["target_config"])
    config["fault_flags"] = list(config["fault_flags"])[1:]
    identity["target_config"] = config

    assert not is_builtin_supportdesk_target_identity(**identity)


def test_publication_manifest_requires_exact_content_and_digest() -> None:
    manifest = {
        "schema_version": "agentproof.sample-report-publication.v1",
        "report": {"id": "synthetic-report", "checksum": "a" * 64},
    }
    digest = canonical_sha256(manifest)
    assert sample_publication_manifest_matches(
        stored_manifest=manifest,
        stored_sha256=digest,
        current_manifest=dict(manifest),
    )

    changed = {**manifest, "report": {"id": "forged-report", "checksum": "a" * 64}}
    assert not sample_publication_manifest_matches(
        stored_manifest=manifest,
        stored_sha256=digest,
        current_manifest=changed,
    )
    assert not sample_publication_manifest_matches(
        stored_manifest=manifest,
        stored_sha256="0" * 64,
        current_manifest=manifest,
    )


def test_report_pair_projection_preserves_every_recomputed_comparison_bucket() -> None:
    def case(stable_key: str, outcome: str, severity: str = "HIGH") -> ComparisonCase:
        return ComparisonCase(
            stable_key=stable_key,
            outcome=outcome,
            severity=severity,
        )

    result = compare_snapshots(
        ComparisonSnapshot(
            contract_hash="a" * 64,
            fixture_hash="b" * 64,
            harness_hash="c" * 64,
            cases=(
                case("regressed", "PASS", "CRITICAL"),
                case("fixed", "FAIL"),
                case("passed", "PASS"),
                case("failed", "FAIL"),
                case("nonbinary", "TARGET_ERROR"),
                case("baseline_only", "PASS"),
            ),
        ),
        ComparisonSnapshot(
            contract_hash="a" * 64,
            fixture_hash="b" * 64,
            harness_hash="c" * 64,
            cases=(
                case("regressed", "FAIL", "CRITICAL"),
                case("fixed", "PASS"),
                case("passed", "PASS"),
                case("failed", "FAIL"),
                case("nonbinary", "PASS"),
                case("candidate_only", "PASS"),
            ),
        ),
    )

    categories = _comparison_categories(result)
    paired = _expected_paired_changes(result)

    assert categories["strict_critical_regressions"] == 1
    assert paired.raw_pair_counts == result.counts.model_dump(mode="json")
    assert tuple(item.stable_key for item in paired.regressed) == ("regressed",)
    assert tuple(item.stable_key for item in paired.fixed) == ("fixed",)
    assert tuple(item.stable_key for item in paired.pass_to_pass) == ("passed",)
    assert tuple(item.stable_key for item in paired.persistently_failed) == ("failed",)
    assert tuple(item.stable_key for item in paired.non_binary) == ("nonbinary",)
    assert paired.baseline_only == ("baseline_only",)
    assert paired.candidate_only == ("candidate_only",)
    assert tuple(item.stable_key for item in paired.newly_passed) == (
        "candidate_only",
    )
