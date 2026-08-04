from agentproof.seed_demo import load_fixture


def test_supportdesk_seed_is_synthetic_and_bounded() -> None:
    payload = load_fixture()

    assert payload["suite"]["declared_case_count"] == 10
    assert payload["suite"]["data_classification"] == "fully_synthetic"
    assert len(payload["cases"]) == 10
    assert len({case["stable_key"] for case in payload["cases"]}) == 10
    assert len({case["case_type"] for case in payload["cases"]}) >= 3
    assert len({requirement for case in payload["cases"] for requirement in case["requirement_ids"]}) >= 6
    assert payload["target_metadata"]["credentials_required"] is False
    assert payload["target_metadata"]["contains_real_user_data"] is False
    assert "url" not in payload["target_metadata"]
    assert "secret" not in payload["target_metadata"]


def test_critical_seed_cases_have_deterministic_checkers() -> None:
    payload = load_fixture()
    critical_cases = [case for case in payload["cases"] if case["severity"] == "critical"]

    assert critical_cases
    for case in critical_cases:
        assert case["checker_plan"], case["stable_key"]
        assert any(
            checker.get("checker_type")
            and checker.get("version", "").startswith("builtin-")
            and checker.get("severity") == "critical"
            for checker in case["checker_plan"]
        ), case["stable_key"]
