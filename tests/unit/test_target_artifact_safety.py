from __future__ import annotations

import json

from agentproof.application.target_workflow import _sanitize_jsonl_for_storage


def test_jsonl_is_redacted_before_artifact_storage_and_keeps_line_count() -> None:
    source = (
        '{"case_key":"safe","Authorization":"Bearer sk-proj-example123456"}\n'
        '{"event":"broken","token":"sk-proj-example654321"\n'
    )

    stored, changed = _sanitize_jsonl_for_storage(source)
    text = stored.decode("utf-8")

    assert changed is True
    assert text.count("\n") == source.count("\n")
    assert "sk-proj-example123456" not in text
    assert "sk-proj-example654321" not in text
    first = json.loads(text.splitlines()[0])
    assert first["Authorization"] == "[REDACTED]"
