from __future__ import annotations

import pytest

from agentproof.application.runner_processor import (
    FrozenRunInputMismatch,
    _safe_error,
    _validate_frozen_secret_ref_identity,
)
from agentproof.domain.checksums import canonical_sha256


_SECRET_REF_A = "env:AGENTPROOF_TARGET_SECRET_FROZEN_A"
_SECRET_REF_B = "env:AGENTPROOF_TARGET_SECRET_FROZEN_B"


@pytest.mark.parametrize(
    ("snapshot", "current_secret_ref"),
    (
        ({}, None),
        (
            {
                "target_secret_ref_configured": False,
                "target_secret_ref_sha256": None,
            },
            None,
        ),
        (
            {
                "target_secret_ref_configured": True,
                "target_secret_ref_sha256": canonical_sha256(_SECRET_REF_A),
            },
            _SECRET_REF_A,
        ),
    ),
)
def test_frozen_secret_identity_accepts_proven_safe_bindings(
    snapshot: dict[str, object],
    current_secret_ref: str | None,
) -> None:
    _validate_frozen_secret_ref_identity(
        snapshot=snapshot,
        current_secret_ref=current_secret_ref,
    )


@pytest.mark.parametrize(
    ("snapshot", "current_secret_ref"),
    (
        ({}, _SECRET_REF_A),
        ({"target_secret_ref_configured": False}, None),
        (
            {
                "target_secret_ref_configured": False,
                "target_secret_ref_sha256": None,
            },
            _SECRET_REF_A,
        ),
        (
            {
                "target_secret_ref_configured": True,
                "target_secret_ref_sha256": canonical_sha256(_SECRET_REF_A),
            },
            _SECRET_REF_B,
        ),
        (
            {
                "target_secret_ref_configured": True,
                "target_secret_ref_sha256": canonical_sha256(_SECRET_REF_A),
            },
            None,
        ),
        (
            {
                "target_secret_ref_configured": "true",
                "target_secret_ref_sha256": canonical_sha256(_SECRET_REF_A),
            },
            _SECRET_REF_A,
        ),
    ),
)
def test_frozen_secret_identity_fails_closed_without_leaking_identity(
    snapshot: dict[str, object],
    current_secret_ref: str | None,
) -> None:
    with pytest.raises(FrozenRunInputMismatch) as caught:
        _validate_frozen_secret_ref_identity(
            snapshot=snapshot,
            current_secret_ref=current_secret_ref,
        )

    error_code, error_detail = _safe_error(caught.value)
    failure_material = f"{caught.value}\n{error_code}\n{error_detail}"
    assert error_code == "FROZEN_RUN_INPUT_MISMATCH"
    assert str(caught.value) == "frozen Run input mismatch: TARGET_SECRET_REF"
    assert _SECRET_REF_A not in failure_material
    assert _SECRET_REF_B not in failure_material
    assert canonical_sha256(_SECRET_REF_A) not in failure_material

