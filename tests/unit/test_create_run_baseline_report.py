from __future__ import annotations

import uuid
from types import SimpleNamespace

import pytest

import agentproof.application.create_run as create_run_module
from agentproof.application.create_run import (
    RunPreconditionError,
    _validate_baseline_report_evidence,
)
from agentproof.application.report_access import ReportContractError
from agentproof.domain.checksums import canonical_sha256
from agentproof.services.reporting import ReportDocument, ReportDocumentV01


def _baseline_evidence() -> tuple[object, object, object, ReportDocument]:
    project = SimpleNamespace(id=uuid.uuid4(), workspace_id=uuid.uuid4())
    baseline = SimpleNamespace(
        id=uuid.uuid4(),
        project_id=project.id,
        target_version_id=uuid.uuid4(),
        golden_set_version_id=uuid.uuid4(),
        frozen_snapshot={"schema_version": "agentproof.run-snapshot.v1"},
    )
    report = SimpleNamespace(
        run_id=baseline.id,
        workspace_id=project.workspace_id,
    )
    document = ReportDocument.model_construct(
        report_version="0.2",
        scope=SimpleNamespace(
            run_id=str(baseline.id),
            project_id=str(project.id),
        ),
        version_snapshot=SimpleNamespace(
            frozen_snapshot_sha256=canonical_sha256(baseline.frozen_snapshot),
            target_version_id=str(baseline.target_version_id),
            golden_set_version_id=str(baseline.golden_set_version_id),
        ),
    )
    return project, baseline, report, document


def test_checksum_valid_report_v02_is_accepted(monkeypatch: pytest.MonkeyPatch) -> None:
    project, baseline, report, document = _baseline_evidence()
    monkeypatch.setattr(
        create_run_module,
        "load_report_document_by_run",
        lambda session, run_id: (report, document),
    )

    _validate_baseline_report_evidence(
        object(),
        baseline=baseline,
        project=project,
    )


def test_checksum_or_schema_invalid_report_is_rejected(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    project, baseline, _, _ = _baseline_evidence()

    def invalid_report(session: object, run_id: uuid.UUID) -> object:
        raise ReportContractError("report checksum does not match its frozen content")

    monkeypatch.setattr(
        create_run_module,
        "load_report_document_by_run",
        invalid_report,
    )

    with pytest.raises(
        RunPreconditionError,
        match="checksum-valid Report v0.2",
    ):
        _validate_baseline_report_evidence(
            object(),
            baseline=baseline,
            project=project,
        )


def test_legacy_report_v01_is_not_accepted_as_baseline(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    project, baseline, report, _ = _baseline_evidence()
    legacy = ReportDocumentV01.model_construct(report_version="0.1")
    monkeypatch.setattr(
        create_run_module,
        "load_report_document_by_run",
        lambda session, run_id: (report, legacy),
    )

    with pytest.raises(
        RunPreconditionError,
        match="legacy Report v0.1 is not accepted",
    ):
        _validate_baseline_report_evidence(
            object(),
            baseline=baseline,
            project=project,
        )


@pytest.mark.parametrize(
    "mismatch",
    (
        "report_run",
        "report_workspace",
        "scope_run",
        "scope_project",
        "snapshot_hash",
        "target_version",
        "golden_version",
    ),
)
def test_report_v02_must_match_every_baseline_identity(
    monkeypatch: pytest.MonkeyPatch,
    mismatch: str,
) -> None:
    project, baseline, report, document = _baseline_evidence()
    if mismatch == "report_run":
        report.run_id = uuid.uuid4()
    elif mismatch == "report_workspace":
        report.workspace_id = uuid.uuid4()
    elif mismatch == "scope_run":
        document.scope.run_id = str(uuid.uuid4())
    elif mismatch == "scope_project":
        document.scope.project_id = str(uuid.uuid4())
    elif mismatch == "snapshot_hash":
        document.version_snapshot.frozen_snapshot_sha256 = "0" * 64
    elif mismatch == "target_version":
        document.version_snapshot.target_version_id = str(uuid.uuid4())
    else:
        document.version_snapshot.golden_set_version_id = str(uuid.uuid4())
    monkeypatch.setattr(
        create_run_module,
        "load_report_document_by_run",
        lambda session, run_id: (report, document),
    )

    with pytest.raises(
        RunPreconditionError,
        match="does not match the baseline Run scope and frozen versions",
    ):
        _validate_baseline_report_evidence(
            object(),
            baseline=baseline,
            project=project,
        )
