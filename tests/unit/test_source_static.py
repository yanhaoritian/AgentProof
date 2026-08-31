from __future__ import annotations

import io
import zipfile

import pytest

from agentproof.security.source_archive import inspect_source_archive
from agentproof.services.source_static import inspect_source_snapshot


def snapshot_for(source: str, name: str = "main.py"):
    stream = io.BytesIO()
    with zipfile.ZipFile(stream, "w") as archive:
        archive.writestr(name, source)
    return inspect_source_archive(stream.getvalue())


@pytest.mark.parametrize("source", [
    "def answer():\n    pass\n", "async def answer():\n    ...\n",
    'def answer():\n    """Synthetic pending implementation."""\n    pass\n',
])
def test_empty_function_body_is_only_low_priority_static_observation(source):
    snapshot = snapshot_for(source)
    findings = inspect_source_snapshot(snapshot)
    assert len(findings) == 1
    assert findings[0].rule_id.endswith(":EMPTY_FUNCTION_BODY")
    assert findings[0].severity == "low"
    assert findings[0].verification == "static_observation"
    assert findings[0].category == "STATIC_RISK"
    assert findings[0].evidence_ids == [snapshot.chunks[0].evidence_id]
    assert "不代表业务功能一定未实现" in findings[0].summary


@pytest.mark.parametrize("source", [
    "from abc import abstractmethod\nclass Agent:\n    @abstractmethod\n    def answer(self):\n        pass\n",
    "from typing import Protocol\nclass Agent(Protocol):\n    def answer(self): ...\n",
    "from typing import Protocol as P\nclass Agent(P):\n    def answer(self): raise NotImplementedError\n",
    "import typing as t\nclass Agent(t.Protocol):\n    def answer(self): ...\n",
    "from abc import ABC\nclass Agent(ABC):\n    def answer(self): pass\n",
    "from abc import abstractmethod as marker\nclass Agent:\n    @marker\n    def answer(self): raise NotImplementedError\n",
    "import abc\nclass Agent(metaclass=abc.ABCMeta):\n    def answer(self): pass\n",
    "class EmptyMarker: pass\n", "try:\n    value = 1\nexcept ValueError:\n    pass\n",
    "def answer():\n    return None\n", "def answer():\n    return 42\n",
])
def test_abstract_protocol_legal_pass_and_ordinary_returns_are_not_claimed_as_defects(source):
    assert inspect_source_snapshot(snapshot_for(source)) == []


def test_python_stub_declarations_not_flagged():
    assert inspect_source_snapshot(snapshot_for("def answer() -> str: ...\n", "types.pyi")) == []


@pytest.mark.parametrize("source", [
    "def answer():\n    raise NotImplementedError\n",
    'def answer(value):\n    if value:\n        raise NotImplementedError("synthetic")\n    return 42\n',
])
def test_explicit_notimplemented_path_keeps_reachability_uncertain(source):
    findings = inspect_source_snapshot(snapshot_for(source))
    assert len(findings) == 1
    assert findings[0].rule_id.endswith(":NOT_IMPLEMENTED_PATH")
    assert "未执行" in findings[0].summary
    assert "可达" in findings[0].summary
    assert findings[0].category == "STATIC_RISK"


def test_shadowed_error_name_is_not_assumed_builtin():
    source = "class NotImplementedError(Exception): pass\ndef answer():\n    raise NotImplementedError\n"
    assert inspect_source_snapshot(snapshot_for(source)) == []


def test_nested_function_raise_is_not_double_attributed():
    source = "def outer():\n    def inner():\n        raise NotImplementedError\n    return inner\n"
    findings = inspect_source_snapshot(snapshot_for(source))
    assert len(findings) == 1
    assert findings[0].rule_id.endswith(":NOT_IMPLEMENTED_PATH")


def test_syntax_parse_error_does_not_echo_parser_or_source_text():
    source = "def synthetic_invalid(:\n    pass\n"
    findings = inspect_source_snapshot(snapshot_for(source))
    assert len(findings) == 1
    assert findings[0].rule_id.endswith(":SYNTAX_PARSE_ERROR")
    assert "版本不兼容" in findings[0].summary
    assert "synthetic_invalid" not in findings[0].model_dump_json()


def test_nonpython_is_not_given_python_claims():
    snapshot = snapshot_for("function answer() { throw new Error('not implemented'); }\n", "main.js")
    assert inspect_source_snapshot(snapshot) == []


def test_ast_analysis_does_not_execute_or_import_uploaded_source(monkeypatch):
    import os
    def forbidden(*_args, **_kwargs):
        raise AssertionError("uploaded code executed")
    monkeypatch.setattr(os, "system", forbidden)
    source = 'import os\nos.system("not executed")\nraise RuntimeError("not executed")\ndef pending(): pass\n'
    assert len(inspect_source_snapshot(snapshot_for(source))) == 1


def test_finding_ids_stable_and_evidence_overlaps_exact_observation():
    source = "# synthetic padding\n" * 250 + "def pending():\n    raise NotImplementedError\n"
    snapshot = snapshot_for(source)
    first = inspect_source_snapshot(snapshot)
    assert first == inspect_source_snapshot(snapshot)
    cited = [chunk for chunk in snapshot.chunks if chunk.evidence_id in first[0].evidence_ids]
    assert len(cited) == 1
    assert cited[0].start_line <= 252 <= cited[0].end_line


def test_utf8_bom_does_not_create_false_syntax_finding():
    assert inspect_source_snapshot(snapshot_for("\ufeffdef answer():\n    return 42\n")) == []
