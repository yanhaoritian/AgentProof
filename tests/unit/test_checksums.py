from types import SimpleNamespace

import pytest

import agentproof.application.create_run as create_run_module
import agentproof.application.sample_report as sample_report_module
from agentproof.domain.checksums import (
    case_contract_checksum,
    golden_set_checksum,
    spec_content_checksum,
)


_CONTRACT_FIELDS = {
    "suite_version": "v1",
    "task": {"prompt": "synthetic task"},
    "fixtures": {"documents": ["synthetic source"]},
    "expected": {"contains": "synthetic"},
    "checker_plan": [{"checker": "contains"}],
    "rubric": [{"criterion_id": "grounding"}],
    "severity": "HIGH",
}


@pytest.mark.parametrize(
    ("field", "changed_value"),
    (
        ("suite_version", "v2"),
        ("task", {"prompt": "changed task"}),
        ("fixtures", {"documents": ["changed source"]}),
        ("expected", {"contains": "changed"}),
        ("checker_plan", [{"checker": "exact"}]),
        ("rubric", [{"criterion_id": "correctness"}]),
        ("severity", "CRITICAL"),
    ),
)
def test_case_contract_checksum_covers_every_evaluation_field(
    field: str,
    changed_value: object,
) -> None:
    baseline = SimpleNamespace(**_CONTRACT_FIELDS)
    changed = SimpleNamespace(**{**_CONTRACT_FIELDS, field: changed_value})

    assert case_contract_checksum(baseline) != case_contract_checksum(changed)


def test_create_run_and_sample_report_share_the_domain_contract_hasher() -> None:
    assert create_run_module.case_contract_checksum is case_contract_checksum
    assert sample_report_module.case_contract_checksum is case_contract_checksum


def test_spec_checksum_is_order_independent_but_content_sensitive() -> None:
    first = SimpleNamespace(
        stable_id="CAP-A", name="A", description="one", risk="risk", priority="HIGH", source_ref=None
    )
    second = SimpleNamespace(
        stable_id="CAP-B", name="B", description="two", risk="risk", priority="LOW", source_ref=None
    )

    assert spec_content_checksum({"x": 1}, [first, second]) == spec_content_checksum(
        {"x": 1}, [second, first]
    )
    second.description = "changed"
    assert spec_content_checksum({"x": 1}, [first, second]) != spec_content_checksum(
        {"x": 1}, [first]
    )


def test_spec_checksum_binds_input_metadata_without_rewriting_legacy_rows() -> None:
    legacy = spec_content_checksum({"source_name": "prd.txt"}, [])
    assert legacy == spec_content_checksum(
        {"source_name": "prd.txt"}, [], input_metadata={}
    )

    demo = {
        "quality_dimensions": ["task_understanding"],
        "target_source": "demo",
    }
    jsonl = {**demo, "target_source": "jsonl"}
    assert spec_content_checksum(
        {"source_name": "prd.txt"}, [], input_metadata=demo
    ) != spec_content_checksum(
        {"source_name": "prd.txt"}, [], input_metadata=jsonl
    )


def test_golden_checksum_is_order_independent() -> None:
    fields = {
        "suite_version": "v1",
        "mode": "DEMO",
        "case_type": "rag",
        "task": {},
        "fixtures": {},
        "expected": {},
        "checker_plan": [],
        "rubric": [],
        "severity": "LOW",
        "labels": [],
        "requirement_ids": ["CAP-A"],
        "provenance": {},
        "review_status": "DRAFT",
    }
    first = SimpleNamespace(stable_key="a", **fields)
    second = SimpleNamespace(stable_key="b", **fields)

    assert golden_set_checksum([first, second]) == golden_set_checksum([second, first])
