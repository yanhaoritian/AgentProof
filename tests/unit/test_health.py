from __future__ import annotations

from agentproof.api.routes.health import ready
from agentproof.config import Settings


class _HealthySession:
    def execute(self, _statement: object) -> None:
        return None


def test_ready_response_is_bound_to_runtime_code_and_image() -> None:
    settings = Settings(
        _env_file=None,
        agentproof_code_sha="synthetic-test-code-sha",
        agentproof_image_digest="synthetic-test-image-digest",
    )

    response = ready(session=_HealthySession(), settings=settings)  # type: ignore[arg-type]

    assert response == {
        "status": "ready",
        "code_sha": "synthetic-test-code-sha",
        "image_digest": "synthetic-test-image-digest",
    }
