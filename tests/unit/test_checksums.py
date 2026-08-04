from types import SimpleNamespace

from agentproof.domain.checksums import golden_set_checksum, spec_content_checksum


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
