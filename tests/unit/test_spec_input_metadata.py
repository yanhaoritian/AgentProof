from __future__ import annotations

import pytest
from pydantic import ValidationError

from agentproof.api.schemas.specs import SpecInputMetadata, SpecVersionCreate


def test_spec_input_metadata_is_validated_and_canonicalized() -> None:
    command = SpecVersionCreate(
        content="fully synthetic PRD",
        input_metadata={
            "quality_dimensions": ["efficiency", "task_understanding"],
            "target_source": "jsonl",
        },
    )

    assert command.input_metadata.model_dump(mode="json") == {
        "quality_dimensions": ["task_understanding", "efficiency"],
        "target_source": "jsonl",
    }


def test_legacy_empty_metadata_keeps_target_source_unknown() -> None:
    metadata = SpecInputMetadata.model_validate({}).model_dump(mode="json")

    assert metadata == {
        "quality_dimensions": [],
        "target_source": None,
    }


@pytest.mark.parametrize(
    "metadata",
    (
        {"quality_dimensions": ["unknown"], "target_source": "demo"},
        {"quality_dimensions": [], "target_source": "production"},
        {
            "quality_dimensions": ["recovery", "recovery"],
            "target_source": "demo",
        },
        {"quality_dimensions": [], "target_source": "demo", "secret": "not-allowed"},
    ),
)
def test_spec_input_metadata_rejects_uncontracted_values(
    metadata: dict[str, object],
) -> None:
    with pytest.raises(ValidationError):
        SpecInputMetadata.model_validate(metadata)
