from __future__ import annotations

from uuid import UUID

from fastapi.testclient import TestClient

from apps.demo_http_target.main import SYNTHETIC_ANSWER, TARGET_MODEL, app


RUN_ID = "11111111-1111-1111-1111-111111111111"
IDEMPOTENCY_KEY = "22222222-2222-2222-2222-222222222222"
HEADERS = {
    "Idempotency-Key": IDEMPOTENCY_KEY,
    "X-AgentProof-Run-Id": RUN_ID,
    "X-AgentProof-Case-Id": "synthetic_http_case_001",
    "X-AgentProof-Data-Classification": "fully_synthetic",
}
REQUEST = {
    "session_id": "session-synthetic-http-001",
    "messages": [
        {"role": "system", "content": "只使用内置合成数据。"},
        {"role": "user", "content": "SYNTHETIC-MARKER-MUST-NOT-BE-ECHOED"},
    ],
    "fixture_refs": ["supportdesk-docs-v1", "supportdesk-tools-v1"],
    "trace_requested": True,
    "test_mode": True,
}


def test_health_contract_declares_synthetic_read_only_boundaries() -> None:
    with TestClient(app) as client:
        response = client.get("/healthz")

    assert response.status_code == 200
    assert response.json() == {
        "status": "ok",
        "target": TARGET_MODEL,
        "read_only": True,
        "data_classification": "fully_synthetic",
        "external_network_access": False,
        "credentials_required": False,
    }


def test_invoke_is_deterministic_and_does_not_echo_input_or_identifiers() -> None:
    with TestClient(app) as client:
        first = client.post("/invoke", headers=HEADERS, json=REQUEST)
        second = client.post("/invoke", headers=HEADERS, json=REQUEST)

    assert first.status_code == second.status_code == 200
    assert first.json() == second.json()
    assert first.json()["answer"] == SYNTHETIC_ANSWER
    assert first.json()["structured_output"] == {
        "terminal_state": "synthetic_read_only_complete",
        "data_classification": "fully_synthetic",
        "message_count": 2,
        "fixture_ref_count": 2,
    }
    rendered = first.text
    assert "SYNTHETIC-MARKER-MUST-NOT-BE-ECHOED" not in rendered
    assert RUN_ID not in rendered
    assert IDEMPOTENCY_KEY not in rendered
    assert UUID(RUN_ID) != UUID(IDEMPOTENCY_KEY)


def test_invoke_rejects_non_synthetic_or_non_test_contracts() -> None:
    with TestClient(app) as client:
        missing_classification = client.post(
            "/invoke",
            headers={
                key: value
                for key, value in HEADERS.items()
                if key != "X-AgentProof-Data-Classification"
            },
            json=REQUEST,
        )
        non_test = client.post(
            "/invoke",
            headers=HEADERS,
            json={**REQUEST, "test_mode": False},
        )
        extra = client.post(
            "/invoke",
            headers=HEADERS,
            json={**REQUEST, "production_payload": True},
        )

    assert missing_classification.status_code == 422
    assert non_test.status_code == 422
    assert extra.status_code == 422
