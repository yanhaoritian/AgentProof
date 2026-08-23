from __future__ import annotations

import base64
import hashlib
import hmac
import json
import re
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from hmac import compare_digest
from typing import Any
from urllib.parse import urlsplit

from sqlalchemy import select
from sqlalchemy.orm import Session

from agentproof.api.schemas.reports import (
    ReportDownloadFormat,
    ReportShareCreate,
    ReportShareRevoke,
)
from agentproof.application.artifact_access import (
    ArtifactContentUnavailableError,
    load_live_artifact,
)
from agentproof.config import Settings
from agentproof.domain.enums import ReportShareState
from agentproof.domain.state_machines import transition_report_share
from agentproof.infrastructure.artifacts import ArtifactIntegrityError, LocalArtifactStore
from agentproof.infrastructure.audit import append_audit
from agentproof.infrastructure.db.models import (
    Comparison,
    EvaluationRun,
    Project,
    Report,
    ReportShare,
)
from agentproof.infrastructure.idempotency import (
    canonical_request_hash,
    find_stored_response,
    save_response,
)
from agentproof.security.redaction import is_sensitive_name, redact_text, redact_value
from agentproof.services.reporting import (
    ReportDocument,
    ReportDocumentLike,
    ReportDocumentV01,
    report_checksum,
    report_checksum_v01,
)


MAX_API_DOCUMENT_BYTES = 5_000_000
MAX_REPORT_ARTIFACT_BYTES = 5_000_000
MAX_SHARE_TTL_HOURS = 8_760
SHARE_TOKEN_MAC_BYTES = 32
_SHARE_TOKEN_PATTERN = re.compile(r"^[A-Za-z0-9_-]{64}$")
_HEADER_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:@+/-]{0,199}$")
_IDEMPOTENCY_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,199}$")
_OUTPUT_ARTIFACT_HASH_KEYS = frozenset(
    {"report_json", "report_html", "report_csv"}
)
_V02_LATER_SNAPSHOT_FIELDS = frozenset(
    {
        "budget_metric",
        "evaluation_scope",
        "selected_case_count",
        "golden_case_count",
    }
)
_UUID_VALUE = re.compile(
    r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-"
    r"[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$"
)
_SHA256_VALUE = re.compile(r"^[0-9a-f]{64}$")
_GIT_SHA_VALUE = re.compile(r"^(?:[0-9a-f]{40}|[0-9a-f]{64})$")
_TARGET_BUILD_SHA_VALUE = re.compile(
    r"^(?=[0-9a-f]{16,64}$)(?=.*[a-f])[0-9a-f]+$"
)
_IMAGE_DIGEST_VALUE = re.compile(r"^sha256:[0-9a-f]{64}$")
_SNAPSHOT_UUID_FIELDS = frozenset(
    {
        "golden_set_version_id",
        "spec_version_id",
        "rubric_version_id",
        "target_version_id",
    }
)
_SNAPSHOT_SHA256_FIELDS = frozenset(
    {
        "frozen_snapshot_sha256",
        "golden_set_checksum",
        "spec_checksum",
        "rubric_checksum",
        "target_config_sha256",
        "endpoint_fingerprint",
        "judge_prompt_sha256",
        "judge_evaluator_fingerprint",
    }
)


class ReportAccessError(ValueError):
    pass


class ReportNotFoundError(ReportAccessError):
    pass


class ReportContractError(ReportAccessError):
    pass


class ReportInputError(ReportAccessError):
    pass


@dataclass(frozen=True, slots=True)
class ReportWriteResult:
    response: dict[str, Any]
    status_code: int
    replayed: bool


@dataclass(frozen=True, slots=True)
class ReportDownload:
    content: bytes
    media_type: str
    filename: str


def _bounded_json(value: Any, *, label: str) -> Any:
    try:
        encoded = json.dumps(
            value,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
    except (TypeError, ValueError, RecursionError) as exc:
        raise ReportContractError(f"{label} is not valid bounded JSON") from exc
    if len(encoded) > MAX_API_DOCUMENT_BYTES:
        raise ReportContractError(f"{label} exceeds the read API size limit")
    return value


def _bounded_redacted(value: Any, *, label: str) -> Any:
    return _bounded_json(redact_value(value), label=label)


def _restore_typed_value(
    original: dict[str, Any],
    safe: dict[str, Any],
    key: str,
    pattern: re.Pattern[str],
) -> None:
    value = original.get(key)
    if (
        not is_sensitive_name(key)
        and isinstance(value, str)
        and pattern.fullmatch(value)
        and key in safe
    ):
        safe[key] = value


def _restore_snapshot_tokens(
    original: dict[str, Any],
    safe: dict[str, Any],
) -> None:
    for key in _SNAPSHOT_UUID_FIELDS:
        _restore_typed_value(original, safe, key, _UUID_VALUE)
    for key in _SNAPSHOT_SHA256_FIELDS:
        _restore_typed_value(original, safe, key, _SHA256_VALUE)
    _restore_typed_value(
        original,
        safe,
        "target_build_sha",
        _TARGET_BUILD_SHA_VALUE,
    )
    _restore_typed_value(original, safe, "agentproof_code_sha", _GIT_SHA_VALUE)
    for key in ("target_image_digest", "agentproof_image_digest"):
        _restore_typed_value(original, safe, key, _IMAGE_DIGEST_VALUE)


def _redacted_report_view(value: Any) -> Any:
    """Redact presentation data while restoring only schema-typed IDs/hashes."""

    safe = redact_value(value)
    if not isinstance(value, dict) or not isinstance(safe, dict):
        return safe

    scope = value.get("scope")
    safe_scope = safe.get("scope")
    if isinstance(scope, dict) and isinstance(safe_scope, dict):
        for key in ("project_id", "run_id"):
            _restore_typed_value(scope, safe_scope, key, _UUID_VALUE)

    for snapshot_key in ("version_snapshot", "baseline_version_snapshot"):
        snapshot = value.get(snapshot_key)
        safe_snapshot = safe.get(snapshot_key)
        if isinstance(snapshot, dict) and isinstance(safe_snapshot, dict):
            _restore_snapshot_tokens(snapshot, safe_snapshot)

    hashes = value.get("artifact_hashes")
    safe_hashes = safe.get("artifact_hashes")
    if isinstance(hashes, dict) and isinstance(safe_hashes, dict):
        for key in hashes:
            _restore_typed_value(hashes, safe_hashes, str(key), _SHA256_VALUE)

    for key in ("id", "workspace_id", "run_id", "comparison_id"):
        _restore_typed_value(value, safe, key, _UUID_VALUE)
    _restore_typed_value(value, safe, "checksum", _SHA256_VALUE)
    return safe


def _bounded_report_view(value: Any, *, label: str) -> Any:
    return _bounded_json(_redacted_report_view(value), label=label)


def _legacy_v02_checksum(raw: dict[str, Any]) -> str | None:
    """Reproduce the pre-guided v0.2 checksum without changing new writes."""

    if raw.get("report_version") != "0.2":
        return None
    snapshots = [raw.get("version_snapshot")]
    baseline = raw.get("baseline_version_snapshot")
    if baseline is not None:
        snapshots.append(baseline)
    if any(
        not isinstance(snapshot, dict)
        or not _V02_LATER_SNAPSHOT_FIELDS.isdisjoint(snapshot)
        for snapshot in snapshots
    ):
        return None
    safe = redact_value(raw)
    encoded = json.dumps(
        safe,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _validate_header_value(
    value: str | None,
    *,
    label: str,
    pattern: re.Pattern[str] = _HEADER_PATTERN,
    required: bool,
) -> str | None:
    if value is None:
        if required:
            raise ReportInputError(f"{label} is required")
        return None
    normalized = value.strip()
    if not pattern.fullmatch(normalized):
        raise ReportInputError(f"{label} has an invalid format")
    if redact_text(normalized) != normalized:
        raise ReportInputError(f"{label} must not contain credential-like material")
    return normalized


def _comparison_row(session: Session, comparison_id: uuid.UUID) -> Comparison:
    comparison = session.get(Comparison, comparison_id)
    if comparison is None:
        raise ReportNotFoundError("comparison not found")
    project = session.get(Project, comparison.project_id)
    baseline = session.get(EvaluationRun, comparison.baseline_run_id)
    candidate = session.get(EvaluationRun, comparison.candidate_run_id)
    if project is None or baseline is None or candidate is None:
        raise ReportContractError("comparison ownership data is incomplete")
    if (
        project.workspace_id != comparison.workspace_id
        or baseline.project_id != comparison.project_id
        or candidate.project_id != comparison.project_id
        or candidate.baseline_run_id != baseline.id
    ):
        raise ReportContractError("comparison ownership scope is inconsistent")
    return comparison


def load_comparison_payload(
    session: Session,
    comparison_id: uuid.UUID,
) -> dict[str, Any]:
    row = _comparison_row(session, comparison_id)
    payload = {
        "id": str(row.id),
        "workspace_id": str(row.workspace_id),
        "project_id": str(row.project_id),
        "baseline_run_id": str(row.baseline_run_id),
        "candidate_run_id": str(row.candidate_run_id),
        "comparison_version": row.comparison_version,
        "strictly_comparable": row.strictly_comparable,
        "baseline_frozen_hashes": dict(row.baseline_frozen_hashes),
        "candidate_frozen_hashes": dict(row.candidate_frozen_hashes),
        "comparability_reasons": list(row.comparability_reasons),
        "paired_case_count": row.paired_case_count,
        "baseline_only_case_count": row.baseline_only_case_count,
        "candidate_only_case_count": row.candidate_only_case_count,
        "raw_pair_counts": dict(row.raw_pair_counts),
        "categories": dict(row.categories),
        "statistics": dict(row.statistics),
        "created_at": row.created_at.isoformat(),
    }
    return _bounded_redacted(payload, label="comparison")


def _report_document(row: Report) -> ReportDocumentLike:
    persisted_hashes = dict(row.artifact_hashes)
    source_hashes = {
        key: value
        for key, value in persisted_hashes.items()
        if key not in _OUTPUT_ARTIFACT_HASH_KEYS
    }
    required_outputs = {"report_json", "report_html"}
    if row.csv_artifact_id is not None:
        required_outputs.add("report_csv")
    if any(
        not isinstance(persisted_hashes.get(name), str)
        or not re.fullmatch(r"[0-9a-f]{64}", persisted_hashes[name])
        for name in required_outputs
    ):
        raise ReportContractError("report output artifact hashes are incomplete")
    if row.csv_artifact_id is None and "report_csv" in persisted_hashes:
        raise ReportContractError("report CSV hash has no corresponding Artifact")
    if not compare_digest(persisted_hashes["report_json"], row.checksum):
        raise ReportContractError("report JSON hash does not match the Report checksum")
    raw = {
        "report_version": row.report_version,
        "decision": row.decision,
        "confidence": row.confidence,
        "gate_reasons": list(row.gate_reasons),
        "scope": dict(row.scope),
        "metrics": dict(row.metrics),
        "risk_summary": dict(row.risk_summary),
        "paired_changes": dict(row.paired_changes),
        "judge_calibration": dict(row.judge_calibration),
        "methodology": dict(row.methodology),
        "limitations": list(row.limitations),
        "artifact_hashes": source_hashes,
    }
    if row.report_version == "0.2":
        if row.version_snapshot is None or row.resource_statistics is None:
            raise ReportContractError("report v0.2 evidence extensions are missing")
        raw["version_snapshot"] = dict(row.version_snapshot)
        raw["baseline_version_snapshot"] = (
            dict(row.baseline_version_snapshot)
            if row.baseline_version_snapshot is not None
            else None
        )
        raw["resource_statistics"] = dict(row.resource_statistics)
    elif (
        row.version_snapshot is not None
        or row.baseline_version_snapshot is not None
        or row.resource_statistics is not None
    ):
        raise ReportContractError("legacy report contains unexpected v0.2 extensions")
    _bounded_json(raw, label="report")
    try:
        if row.report_version == "0.1":
            raw_document: ReportDocumentLike = ReportDocumentV01.model_validate(raw)
            expected_checksum = report_checksum_v01(raw_document)
        elif row.report_version == "0.2":
            raw_document = ReportDocument.model_validate(raw)
            expected_checksum = report_checksum(raw_document)
        else:
            raise ReportContractError("report version is not supported")
    except (TypeError, ValueError) as exc:
        raise ReportContractError("report content does not satisfy the report schema") from exc
    checksum_matches = compare_digest(expected_checksum, row.checksum)
    if not checksum_matches and row.report_version == "0.2":
        legacy_checksum = _legacy_v02_checksum(raw)
        checksum_matches = legacy_checksum is not None and compare_digest(
            legacy_checksum,
            row.checksum,
        )
    if not checksum_matches:
        raise ReportContractError("report checksum does not match its frozen content")
    try:
        safe = _bounded_report_view(raw, label="report")
        if row.report_version == "0.1":
            return ReportDocumentV01.model_validate(safe)
        return ReportDocument.model_validate(safe)
    except (TypeError, ValueError) as exc:
        raise ReportContractError("report content does not satisfy the report schema") from exc


def _report_row(
    session: Session,
    report_id: uuid.UUID,
    *,
    for_update: bool = False,
) -> tuple[Report, ReportDocumentLike]:
    if for_update:
        row = session.scalar(
            select(Report).where(Report.id == report_id).with_for_update()
        )
    else:
        row = session.get(Report, report_id)
    if row is None:
        raise ReportNotFoundError("report not found")
    run = session.get(EvaluationRun, row.run_id)
    project = session.get(Project, run.project_id) if run is not None else None
    if run is None or project is None:
        raise ReportContractError("report ownership data is incomplete")
    if project.workspace_id != row.workspace_id:
        raise ReportContractError("report workspace scope is inconsistent")
    if run.baseline_run_id is None:
        if row.comparison_id is not None:
            raise ReportContractError("single-run report has an unexpected comparison")
    else:
        if row.comparison_id is None:
            raise ReportContractError("baseline report is missing its comparison")
        comparison = _comparison_row(session, row.comparison_id)
        if (
            comparison.workspace_id != row.workspace_id
            or comparison.project_id != run.project_id
            or comparison.baseline_run_id != run.baseline_run_id
            or comparison.candidate_run_id != run.id
        ):
            raise ReportContractError("report comparison scope is inconsistent")
    document = _report_document(row)
    if (
        document.scope.project_id != str(run.project_id)
        or document.scope.run_id != str(run.id)
    ):
        raise ReportContractError("report document scope does not match its Run")
    return row, document


def load_report_payload(session: Session, report_id: uuid.UUID) -> dict[str, Any]:
    row, document = _report_row(session, report_id)
    content = document.model_dump(mode="json")
    available_formats: list[ReportDownloadFormat] = ["json", "html"]
    if row.csv_artifact_id is not None:
        available_formats.append("csv")
    payload = {
        "id": str(row.id),
        "workspace_id": str(row.workspace_id),
        "run_id": str(row.run_id),
        "comparison_id": str(row.comparison_id) if row.comparison_id else None,
        **content,
        "artifact_hashes": dict(row.artifact_hashes),
        "available_formats": available_formats,
        "checksum": row.checksum,
        "created_at": row.created_at.isoformat(),
    }
    return _bounded_report_view(payload, label="report response")


def load_report_document_by_run(
    session: Session,
    run_id: uuid.UUID,
) -> tuple[Report, ReportDocumentLike]:
    """Load and checksum-validate the one append-only Report for a Run."""

    row = session.scalar(select(Report).where(Report.run_id == run_id))
    if row is None:
        raise ReportNotFoundError("report not found for Run")
    return _report_row(session, row.id)


def _artifact_for_format(
    session: Session,
    *,
    row: Report,
    download_format: ReportDownloadFormat,
    artifact_store: LocalArtifactStore,
) -> bytes:
    artifact_id = {
        "json": row.json_artifact_id,
        "html": row.html_artifact_id,
        "csv": row.csv_artifact_id,
    }[download_format]
    if artifact_id is None:
        raise ReportNotFoundError("requested report format is not available")
    try:
        artifact = load_live_artifact(session, artifact_id)
    except ArtifactContentUnavailableError as exc:
        raise ReportContractError("report artifact content is unavailable") from exc
    expected_mime = {
        "json": "application/json",
        "html": "text/html",
        "csv": "text/csv",
    }[download_format]
    if (
        artifact is None
        or artifact.workspace_id != row.workspace_id
        or artifact.kind != f"report-{download_format}"
        or row.artifact_hashes.get(f"report_{download_format}") != artifact.sha256
        or artifact.mime_type.split(";", 1)[0].strip().lower() != expected_mime
        or artifact.size_bytes < 0
        or artifact.size_bytes > MAX_REPORT_ARTIFACT_BYTES
    ):
        raise ReportContractError("report artifact metadata is invalid")
    try:
        content = artifact_store.read_bytes(
            artifact.storage_uri,
            expected_sha256=artifact.sha256,
            max_bytes=MAX_REPORT_ARTIFACT_BYTES,
        )
    except (ArtifactIntegrityError, OSError, UnicodeError) as exc:
        raise ReportContractError("report artifact failed integrity validation") from exc
    if (
        len(content) != artifact.size_bytes
        or len(content) > MAX_REPORT_ARTIFACT_BYTES
        or download_format == "json" and not compare_digest(artifact.sha256, row.checksum)
    ):
        raise ReportContractError("report artifact does not match frozen report content")
    return content


def load_report_download(
    session: Session,
    *,
    report_id: uuid.UUID,
    download_format: ReportDownloadFormat,
    artifact_store: LocalArtifactStore,
) -> ReportDownload:
    row, _ = _report_row(session, report_id)
    content = _artifact_for_format(
        session,
        row=row,
        download_format=download_format,
        artifact_store=artifact_store,
    )
    media_type = {
        "json": "application/json",
        "html": "text/html",
        "csv": "text/csv",
    }[download_format]
    return ReportDownload(
        content=content,
        media_type=media_type,
        filename=f"agentproof-report-{row.id}.{download_format}",
    )


def _share_url(public_base_url: str, token: str) -> str:
    if (
        len(public_base_url) > 2_048
        or any(ord(character) < 32 or ord(character) == 127 for character in public_base_url)
    ):
        raise ReportContractError("public base URL configuration is invalid")
    try:
        parsed = urlsplit(public_base_url)
        port = parsed.port
    except ValueError as exc:
        raise ReportContractError("public base URL configuration is invalid") from exc
    if (
        parsed.scheme not in {"http", "https"}
        or not parsed.hostname
        or parsed.username is not None
        or parsed.password is not None
        or parsed.query
        or parsed.fragment
        or port is not None and not 1 <= port <= 65_535
    ):
        raise ReportContractError("public base URL configuration is invalid")
    return f"{public_base_url.rstrip('/')}/share/reports/{token}"


def _share_token(share_id: uuid.UUID, settings: Settings) -> str:
    key = settings.share_signing_key.get_secret_value().encode("utf-8")
    message = b"agentproof.report-share.v1\x00" + share_id.bytes
    signature = hmac.new(key, message, hashlib.sha256).digest()
    if len(signature) != SHARE_TOKEN_MAC_BYTES:
        raise ReportContractError("share capability signing failed")
    return base64.urlsafe_b64encode(share_id.bytes + signature).rstrip(b"=").decode("ascii")


def _share_id_from_token(share_token: str, settings: Settings) -> uuid.UUID:
    if not _SHARE_TOKEN_PATTERN.fullmatch(share_token):
        raise ReportNotFoundError("shared report unavailable")
    try:
        raw = base64.urlsafe_b64decode(share_token.encode("ascii"))
        share_id = uuid.UUID(bytes=raw[:16])
    except (ValueError, UnicodeError) as exc:
        raise ReportNotFoundError("shared report unavailable") from exc
    if len(raw) != 16 + SHARE_TOKEN_MAC_BYTES:
        raise ReportNotFoundError("shared report unavailable")
    expected = _share_token(share_id, settings)
    if not compare_digest(expected, share_token):
        raise ReportNotFoundError("shared report unavailable")
    return share_id


def _share_response(
    share: ReportShare,
    *,
    token: str,
    public_base_url: str,
) -> dict[str, Any]:
    return {
        "id": str(share.id),
        "report_id": str(share.report_id),
        "expires_at": share.expires_at.isoformat(),
        "share_token": token,
        "share_url": _share_url(public_base_url, token),
        "token_returned": True,
    }


def _replay_share_response(
    session: Session,
    *,
    stored_body: dict[str, Any],
    report: Report,
    settings: Settings,
) -> dict[str, Any]:
    try:
        share_id = uuid.UUID(str(stored_body["share_id"]))
    except (KeyError, TypeError, ValueError) as exc:
        raise ReportContractError("stored share idempotency response is invalid") from exc
    share = session.get(ReportShare, share_id)
    if (
        share is None
        or share.report_id != report.id
        or share.workspace_id != report.workspace_id
    ):
        raise ReportContractError("stored share idempotency scope is invalid")
    token = _share_token(share.id, settings)
    digest = hashlib.sha256(token.encode("ascii")).hexdigest()
    if not compare_digest(digest, share.token_sha256):
        raise ReportContractError("stored share capability cannot be reconstructed")
    return _share_response(
        share,
        token=token,
        public_base_url=settings.public_base_url,
    )


def create_report_share(
    session: Session,
    *,
    report_id: uuid.UUID,
    command: ReportShareCreate,
    settings: Settings,
    idempotency_key: str,
    actor_id: str,
    request_id: str | None,
) -> ReportWriteResult:
    actor = _validate_header_value(actor_id, label="actor ID", required=True)
    request = _validate_header_value(request_id, label="request ID", required=False)
    idempotency = _validate_header_value(
        idempotency_key,
        label="idempotency key",
        pattern=_IDEMPOTENCY_PATTERN,
        required=True,
    )
    assert actor is not None and idempotency is not None

    # Serialize share creation for one immutable Report. The idempotency lookup
    # happens after this lock, so concurrent same-key requests observe the
    # committed token-free replay record instead of creating duplicate Shares.
    row, _ = _report_row(session, report_id, for_update=True)
    configured_ttl = settings.share_link_ttl_hours
    if not 1 <= configured_ttl <= MAX_SHARE_TTL_HOURS:
        raise ReportContractError("share TTL configuration is invalid")
    ttl_hours = command.ttl_hours if command.ttl_hours is not None else configured_ttl
    if ttl_hours > configured_ttl:
        raise ReportInputError("ttl_hours exceeds the configured share TTL limit")

    request_payload = {
        "command": command.model_dump(mode="json"),
        "actor_id": actor,
    }
    request_hash = canonical_request_hash(request_payload)
    route_key = f"POST /v1/reports/{row.id}/shares"
    stored = find_stored_response(
        session,
        workspace_id=row.workspace_id,
        route_key=route_key,
        idempotency_key=idempotency,
        request_hash=request_hash,
    )
    if stored is not None:
        return ReportWriteResult(
            _replay_share_response(
                session,
                stored_body=stored.body,
                report=row,
                settings=settings,
            ),
            stored.status_code,
            True,
        )

    _artifact_for_format(
        session,
        row=row,
        download_format="html",
        artifact_store=LocalArtifactStore(settings.artifact_root),
    )
    share_id = uuid.uuid4()
    token = _share_token(share_id, settings)
    token_sha256 = hashlib.sha256(token.encode("ascii")).hexdigest()
    if session.scalar(
        select(ReportShare.id).where(ReportShare.token_sha256 == token_sha256)
    ) is not None:
        raise ReportContractError("could not allocate a unique share capability")
    now = datetime.now(UTC)
    share = ReportShare(
        id=share_id,
        workspace_id=row.workspace_id,
        report_id=row.id,
        token_sha256=token_sha256,
        expires_at=now + timedelta(hours=ttl_hours),
        created_at=now,
        created_by=actor,
        created_request_id=request,
        access_count=0,
        audit_metadata={"ttl_hours": ttl_hours},
    )
    session.add(share)
    session.flush()
    append_audit(
        session,
        workspace_id=row.workspace_id,
        actor_type="USER",
        actor_id=actor,
        action="report_share.created",
        entity_type="report_share",
        entity_id=share.id,
        after_state=ReportShareState.ACTIVE.value,
        request_id=request,
        details={
            "report_id": str(row.id),
            "expires_at": share.expires_at.isoformat(),
            "ttl_hours": ttl_hours,
        },
    )
    first_response = _share_response(
        share,
        token=token,
        public_base_url=settings.public_base_url,
    )
    save_response(
        session,
        workspace_id=row.workspace_id,
        route_key=route_key,
        idempotency_key=idempotency,
        request_hash=request_hash,
        status_code=201,
        body={"share_id": str(share.id)},
    )
    return ReportWriteResult(first_response, 201, False)


def revoke_report_share(
    session: Session,
    *,
    report_share_id: uuid.UUID,
    command: ReportShareRevoke,
    idempotency_key: str,
    actor_id: str,
    request_id: str | None,
) -> ReportWriteResult:
    actor = _validate_header_value(actor_id, label="actor ID", required=True)
    request = _validate_header_value(request_id, label="request ID", required=False)
    idempotency = _validate_header_value(
        idempotency_key,
        label="idempotency key",
        pattern=_IDEMPOTENCY_PATTERN,
        required=True,
    )
    assert actor is not None and idempotency is not None

    share = session.scalar(
        select(ReportShare)
        .where(ReportShare.id == report_share_id)
        .with_for_update()
    )
    if share is None:
        raise ReportNotFoundError("report share not found")
    report, _ = _report_row(session, share.report_id)
    if share.workspace_id != report.workspace_id:
        raise ReportContractError("report share workspace scope is inconsistent")

    request_payload = {
        "command": command.model_dump(mode="json"),
        "actor_id": actor,
    }
    request_hash = canonical_request_hash(request_payload)
    route_key = f"POST /v1/report-shares/{share.id}/revoke"
    stored = find_stored_response(
        session,
        workspace_id=share.workspace_id,
        route_key=route_key,
        idempotency_key=idempotency,
        request_hash=request_hash,
    )
    if stored is not None:
        return ReportWriteResult(stored.body, stored.status_code, True)

    if share.revoked_at is None:
        transition_report_share(ReportShareState.ACTIVE, ReportShareState.REVOKED)
        now = datetime.now(UTC)
        reason = redact_text(command.reason.strip())
        share.revoked_at = now
        share.revoked_by = actor
        share.revoke_reason = reason
        append_audit(
            session,
            workspace_id=share.workspace_id,
            actor_type="USER",
            actor_id=actor,
            action="report_share.revoked",
            entity_type="report_share",
            entity_id=share.id,
            before_state=ReportShareState.ACTIVE.value,
            after_state=ReportShareState.REVOKED.value,
            request_id=request,
            details={"report_id": str(report.id), "reason": reason},
        )
    response = {
        "id": str(share.id),
        "report_id": str(share.report_id),
        "state": ReportShareState.REVOKED.value,
        "revoked_at": share.revoked_at.isoformat(),
    }
    save_response(
        session,
        workspace_id=share.workspace_id,
        route_key=route_key,
        idempotency_key=idempotency,
        request_hash=request_hash,
        status_code=200,
        body=response,
    )
    return ReportWriteResult(response, 200, False)


def load_shared_report_html(
    session: Session,
    *,
    share_token: str,
    artifact_store: LocalArtifactStore,
    settings: Settings,
    now: datetime | None = None,
) -> tuple[bytes, uuid.UUID]:
    share_id = _share_id_from_token(share_token, settings)
    digest = hashlib.sha256(share_token.encode("ascii")).hexdigest()
    share = session.scalar(
        select(ReportShare).where(
            ReportShare.id == share_id,
            ReportShare.token_sha256 == digest,
        )
    )
    current_time = now or datetime.now(UTC)
    if (
        share is None
        or share.revoked_at is not None
        or share.expires_at <= current_time
    ):
        raise ReportNotFoundError("shared report unavailable")
    try:
        report, _ = _report_row(session, share.report_id)
        if share.workspace_id != report.workspace_id:
            raise ReportContractError("report share workspace scope is inconsistent")
        content = _artifact_for_format(
            session,
            row=report,
            download_format="html",
            artifact_store=artifact_store,
        )
    except ReportAccessError as exc:
        raise ReportNotFoundError("shared report unavailable") from exc
    return content, report.id


__all__ = [
    "MAX_API_DOCUMENT_BYTES",
    "MAX_REPORT_ARTIFACT_BYTES",
    "ReportAccessError",
    "ReportContractError",
    "ReportDownload",
    "ReportInputError",
    "ReportNotFoundError",
    "ReportWriteResult",
    "create_report_share",
    "load_comparison_payload",
    "load_report_download",
    "load_report_document_by_run",
    "load_report_payload",
    "load_shared_report_html",
    "revoke_report_share",
]
