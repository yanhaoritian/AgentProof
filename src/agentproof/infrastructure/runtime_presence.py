"""PostgreSQL-backed runtime role presence and compatibility checks.

The three P0 background roles hold session-level shared advisory locks on
dedicated connections.  PostgreSQL releases the lock when either the process
or the connection dies, so readiness does not depend on an unaudited heartbeat
table or on workers writing health rows into the domain database.
"""

from __future__ import annotations

import hashlib
import json
import logging
import math
import re
import threading
from base64 import urlsafe_b64encode
from dataclasses import dataclass
from enum import IntFlag, StrEnum
from typing import Sequence

from sqlalchemy import Engine, create_engine, text
from sqlalchemy.engine import Connection
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session
from sqlalchemy.pool import NullPool

from agentproof.config import Settings


logger = logging.getLogger("agentproof.runtime_presence")

RUNTIME_PRESENCE_PROTOCOL = "ap1"
# Signed int32 0x41505250 (ASCII "APRP": AgentProof Runtime Presence).
RUNTIME_PRESENCE_NAMESPACE = 1_095_782_992
RUNTIME_PRESENCE_HEARTBEAT_SECONDS = 5.0
RUNTIME_PRESENCE_FRESH_SECONDS = 20.0


class RuntimeRole(StrEnum):
    WORKER_CONTROL = "worker-control"
    WORKER_RUNNER = "worker-runner"
    SCHEDULER = "scheduler"


REQUIRED_RUNTIME_ROLES: tuple[RuntimeRole, ...] = (
    RuntimeRole.WORKER_CONTROL,
    RuntimeRole.WORKER_RUNNER,
    RuntimeRole.SCHEDULER,
)

_ROLE_LOCK_KEYS: dict[RuntimeRole, int] = {
    RuntimeRole.WORKER_CONTROL: 1,
    RuntimeRole.WORKER_RUNNER: 2,
    RuntimeRole.SCHEDULER: 3,
}
_LOCK_KEY_ROLES = {key: role for role, key in _ROLE_LOCK_KEYS.items()}
_ROLE_CODES: dict[RuntimeRole, str] = {
    RuntimeRole.WORKER_CONTROL: "c",
    RuntimeRole.WORKER_RUNNER: "r",
    RuntimeRole.SCHEDULER: "s",
}
_CODE_ROLES = {code: role for role, code in _ROLE_CODES.items()}


class RuntimeCapability(IntFlag):
    """Optional capability signals; base role work is represented by the lock."""

    NONE = 0
    CASEGEN_PROVIDER = 1 << 0
    JUDGE_PROVIDER = 1 << 1


_ALLOWED_CAPABILITIES: dict[RuntimeRole, RuntimeCapability] = {
    RuntimeRole.WORKER_CONTROL: (
        RuntimeCapability.CASEGEN_PROVIDER | RuntimeCapability.JUDGE_PROVIDER
    ),
    RuntimeRole.WORKER_RUNNER: RuntimeCapability.NONE,
    RuntimeRole.SCHEDULER: RuntimeCapability.NONE,
}


class RuntimePresenceStatus(StrEnum):
    READY = "READY"
    MISSING = "MISSING"
    STALE = "STALE"
    INCOMPATIBLE = "INCOMPATIBLE"
    MALFORMED = "MALFORMED"
    MIXED = "MIXED"


class RuntimePresenceError(RuntimeError):
    """The runtime role could not establish its dedicated presence session."""


@dataclass(frozen=True, slots=True)
class RuntimeIdentity:
    role: RuntimeRole
    capability_mask: int
    fingerprint: str


@dataclass(frozen=True, slots=True)
class RuntimePresenceObservation:
    lock_role: RuntimeRole | None
    application_name: str
    age_seconds: float


@dataclass(frozen=True, slots=True)
class RuntimeRoleReadiness:
    role: RuntimeRole
    status: RuntimePresenceStatus
    expected_fingerprint: str
    instance_count: int
    fresh_instance_count: int
    observed_fingerprints: tuple[str, ...]
    observed_capability_masks: tuple[int, ...]

    @property
    def capabilities(self) -> dict[str, bool]:
        mask = (
            self.observed_capability_masks[0]
            if len(self.observed_capability_masks) == 1
            else 0
        )
        if self.role is RuntimeRole.WORKER_CONTROL:
            return {
                "casegen_provider": bool(
                    mask & int(RuntimeCapability.CASEGEN_PROVIDER)
                ),
                "judge_provider": bool(mask & int(RuntimeCapability.JUDGE_PROVIDER)),
            }
        return {}

    def as_dict(self) -> dict[str, object]:
        return {
            "status": self.status.value,
            "instances": self.instance_count,
            "fresh_instances": self.fresh_instance_count,
            "expected_fingerprint": self.expected_fingerprint,
            "observed_fingerprints": list(self.observed_fingerprints),
            "capability_masks": [f"{mask:02x}" for mask in self.observed_capability_masks],
            "capabilities": self.capabilities,
        }


@dataclass(frozen=True, slots=True)
class RuntimeReadiness:
    status: RuntimePresenceStatus
    roles: tuple[RuntimeRoleReadiness, ...]
    fresh_after_seconds: float

    @property
    def ready(self) -> bool:
        return self.status is RuntimePresenceStatus.READY

    def as_dict(self) -> dict[str, object]:
        return {
            "status": self.status.value,
            "fresh_after_seconds": self.fresh_after_seconds,
            "roles": {item.role.value: item.as_dict() for item in self.roles},
        }


def control_capability_mask(
    *,
    casegen_available: bool,
    judge_available: bool,
) -> int:
    mask = RuntimeCapability.NONE
    if casegen_available:
        mask |= RuntimeCapability.CASEGEN_PROVIDER
    if judge_available:
        mask |= RuntimeCapability.JUDGE_PROVIDER
    return int(mask)


def _compatibility_payload(settings: Settings, role: RuntimeRole) -> dict[str, object]:
    common: dict[str, object] = {
        "protocol": RUNTIME_PRESENCE_PROTOCOL,
        "role": role.value,
        "code_sha": settings.agentproof_code_sha,
        "image_digest": settings.agentproof_image_digest,
        "artifact_root": str(settings.artifact_root),
        "max_run_cases": settings.max_run_cases,
        "max_run_concurrency": settings.max_run_concurrency,
        "max_response_bytes": settings.max_response_bytes,
        "run_budget_units": settings.run_budget_units,
    }
    if role is RuntimeRole.WORKER_CONTROL:
        # CONTROL_EVALUATOR_* is the existing non-secret descriptor shared with
        # the API.  Privileged provider selectors and credentials remain absent.
        common["control_evaluator_mode"] = settings.control_evaluator_mode
        common["control_evaluator_model"] = settings.control_evaluator_model
        try:
            from agentproof.adapters.judges import build_judge_descriptor

            descriptor = build_judge_descriptor(settings)
            common.update(
                {
                    "control_evaluator_fingerprint": descriptor.evaluator_fingerprint,
                    "control_evaluator_prompt_sha256": descriptor.prompt_sha256,
                    "control_evaluator_endpoint_sha256": (
                        descriptor.provider_endpoint_sha256
                    ),
                }
            )
        except ValueError:
            # Invalid optional Judge configuration must not hide a live control
            # worker.  Hash the non-secret descriptor inputs so API and worker
            # still prove they are running the same unusable configuration.
            descriptor_payload = json.dumps(
                {
                    "mode": settings.control_evaluator_mode,
                    "model": settings.control_evaluator_model,
                    "base_url": settings.control_evaluator_base_url,
                },
                ensure_ascii=True,
                sort_keys=True,
                separators=(",", ":"),
            ).encode("utf-8")
            common["control_evaluator_invalid_sha256"] = hashlib.sha256(
                descriptor_payload
            ).hexdigest()
    elif role is RuntimeRole.WORKER_RUNNER:
        common.update(
            {
                "allowed_target_hosts": sorted(settings.allowed_target_host_set),
                "allowed_target_ports": sorted(settings.allowed_target_port_set),
                "allowed_http_target_hosts": sorted(
                    settings.allowed_http_target_host_set
                ),
                "allowed_private_target_hosts": sorted(
                    settings.allowed_private_target_host_set
                ),
                "allow_http_targets": settings.allow_http_targets,
                "default_case_timeout_ms": settings.default_case_timeout_ms,
            }
        )
    elif role is RuntimeRole.SCHEDULER:
        common["content_retention_days"] = settings.content_retention_days
    return common


def build_runtime_fingerprint(settings: Settings, role: RuntimeRole | str) -> str:
    resolved_role = RuntimeRole(role)
    payload = json.dumps(
        _compatibility_payload(settings, resolved_role),
        ensure_ascii=True,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    return urlsafe_b64encode(hashlib.sha256(payload).digest()).decode("ascii").rstrip("=")


_APPLICATION_NAME_RE = re.compile(
    r"\Aap1:([crs]):([0-9a-f]{2}):([A-Za-z0-9_-]{43})\Z"
)


def build_runtime_application_name(
    settings: Settings,
    role: RuntimeRole | str,
    capability_mask: int = 0,
) -> str:
    resolved_role = RuntimeRole(role)
    _validate_capability_mask(resolved_role, capability_mask)
    application_name = (
        f"{RUNTIME_PRESENCE_PROTOCOL}:{_ROLE_CODES[resolved_role]}:"
        f"{capability_mask:02x}:{build_runtime_fingerprint(settings, resolved_role)}"
    )
    if len(application_name.encode("ascii")) > 63:
        raise RuntimePresenceError("runtime presence application_name is too long")
    return application_name


def parse_runtime_application_name(value: object) -> RuntimeIdentity | None:
    if type(value) is not str:
        return None
    match = _APPLICATION_NAME_RE.fullmatch(value)
    if match is None:
        return None
    role = _CODE_ROLES[match.group(1)]
    capability_mask = int(match.group(2), 16)
    try:
        _validate_capability_mask(role, capability_mask)
    except (TypeError, ValueError):
        return None
    return RuntimeIdentity(
        role=role,
        capability_mask=capability_mask,
        fingerprint=match.group(3),
    )


def _validate_capability_mask(role: RuntimeRole, capability_mask: int) -> None:
    if type(capability_mask) is not int or not 0 <= capability_mask <= 0xFF:
        raise ValueError("runtime capability mask must be one byte")
    allowed = int(_ALLOWED_CAPABILITIES[role])
    if capability_mask & ~allowed:
        raise ValueError("runtime capability mask contains unsupported bits")


def _role_readiness(
    *,
    role: RuntimeRole,
    observations: Sequence[RuntimePresenceObservation],
    expected_fingerprint: str,
    fresh_after_seconds: float,
) -> RuntimeRoleReadiness:
    if not observations:
        return RuntimeRoleReadiness(
            role=role,
            status=RuntimePresenceStatus.MISSING,
            expected_fingerprint=expected_fingerprint,
            instance_count=0,
            fresh_instance_count=0,
            observed_fingerprints=(),
            observed_capability_masks=(),
        )

    valid_age_observations = [
        item
        for item in observations
        if math.isfinite(item.age_seconds) and item.age_seconds >= 0
    ]
    fresh = [
        item
        for item in valid_age_observations
        if item.age_seconds <= fresh_after_seconds
    ]
    if not fresh:
        return RuntimeRoleReadiness(
            role=role,
            status=(
                RuntimePresenceStatus.STALE
                if len(valid_age_observations) == len(observations)
                else RuntimePresenceStatus.MALFORMED
            ),
            expected_fingerprint=expected_fingerprint,
            instance_count=len(observations),
            fresh_instance_count=0,
            observed_fingerprints=(),
            observed_capability_masks=(),
        )

    parsed: list[RuntimeIdentity] = []
    for observation in fresh:
        identity = parse_runtime_application_name(observation.application_name)
        if identity is None or identity.role is not role:
            return RuntimeRoleReadiness(
                role=role,
                status=RuntimePresenceStatus.MALFORMED,
                expected_fingerprint=expected_fingerprint,
                instance_count=len(observations),
                fresh_instance_count=len(fresh),
                observed_fingerprints=(),
                observed_capability_masks=(),
            )
        parsed.append(identity)

    identities = {(item.fingerprint, item.capability_mask) for item in parsed}
    fingerprints = tuple(sorted({item.fingerprint for item in parsed}))
    masks = tuple(sorted({item.capability_mask for item in parsed}))
    if len(identities) > 1:
        role_status = RuntimePresenceStatus.MIXED
    elif fingerprints != (expected_fingerprint,):
        role_status = RuntimePresenceStatus.INCOMPATIBLE
    else:
        role_status = RuntimePresenceStatus.READY
    return RuntimeRoleReadiness(
        role=role,
        status=role_status,
        expected_fingerprint=expected_fingerprint,
        instance_count=len(observations),
        fresh_instance_count=len(fresh),
        observed_fingerprints=fingerprints,
        observed_capability_masks=masks,
    )


def summarize_runtime_presence(
    observations: Sequence[RuntimePresenceObservation],
    settings: Settings,
    *,
    fresh_after_seconds: float = RUNTIME_PRESENCE_FRESH_SECONDS,
) -> RuntimeReadiness:
    if not math.isfinite(fresh_after_seconds) or fresh_after_seconds <= 0:
        raise ValueError("fresh_after_seconds must be positive and finite")
    role_results: list[RuntimeRoleReadiness] = []
    for role in REQUIRED_RUNTIME_ROLES:
        role_observations = [item for item in observations if item.lock_role is role]
        role_results.append(
            _role_readiness(
                role=role,
                observations=role_observations,
                expected_fingerprint=build_runtime_fingerprint(settings, role),
                fresh_after_seconds=fresh_after_seconds,
            )
        )
    statuses = {item.status for item in role_results}
    if any(item.lock_role is None for item in observations):
        aggregate = RuntimePresenceStatus.MALFORMED
    else:
        aggregate = (
            next(iter(statuses))
            if len(statuses) == 1
            else RuntimePresenceStatus.MIXED
        )
    return RuntimeReadiness(
        status=aggregate,
        roles=tuple(role_results),
        fresh_after_seconds=fresh_after_seconds,
    )


_READ_PRESENCE_SQL = text(
    """
    SELECT
        locks.objid::bigint AS role_key,
        locks.objsubid::integer AS key_shape,
        locks.mode AS lock_mode,
        activity.application_name AS application_name,
        EXTRACT(
            EPOCH FROM (
                clock_timestamp() - COALESCE(
                    activity.state_change,
                    activity.query_start,
                    activity.backend_start
                )
            )
        )::double precision AS age_seconds
    FROM pg_locks AS locks
    JOIN pg_stat_activity AS activity ON activity.pid = locks.pid
    WHERE locks.locktype = 'advisory'
      AND locks.classid = :namespace
      AND locks.granted
      AND locks.database = activity.datid
      AND activity.datid = (
          SELECT oid FROM pg_database WHERE datname = current_database()
      )
      AND activity.state IN ('active', 'idle')
    """
)


def read_runtime_readiness(
    session: Session,
    settings: Settings,
    *,
    fresh_after_seconds: float = RUNTIME_PRESENCE_FRESH_SECONDS,
) -> RuntimeReadiness:
    rows = session.execute(
        _READ_PRESENCE_SQL,
        {"namespace": RUNTIME_PRESENCE_NAMESPACE},
    ).mappings()
    observations: list[RuntimePresenceObservation] = []
    for row in rows:
        is_expected_lock = (
            row["lock_mode"] == "ShareLock" and int(row["key_shape"]) == 2
        )
        role = (
            _LOCK_KEY_ROLES.get(int(row["role_key"]))
            if is_expected_lock
            else None
        )
        try:
            age_seconds = float(row["age_seconds"])
        except (TypeError, ValueError):
            age_seconds = math.nan
        observations.append(
            RuntimePresenceObservation(
                lock_role=role,
                application_name=row["application_name"],
                age_seconds=age_seconds,
            )
        )
    return summarize_runtime_presence(
        observations,
        settings,
        fresh_after_seconds=fresh_after_seconds,
    )


_SET_APPLICATION_NAME_SQL = text(
    "SELECT set_config('application_name', :application_name, false)"
)
_TRY_LOCK_SQL = text(
    "SELECT pg_try_advisory_lock_shared(:namespace, :role_key)"
)
_UNLOCK_SQL = text(
    "SELECT pg_advisory_unlock_shared(:namespace, :role_key)"
)


class RuntimePresenceLease:
    """Own a reconnecting dedicated PostgreSQL session for one runtime role."""

    def __init__(
        self,
        *,
        settings: Settings,
        role: RuntimeRole | str,
        capability_mask: int = 0,
        heartbeat_interval_seconds: float = RUNTIME_PRESENCE_HEARTBEAT_SECONDS,
        startup_timeout_seconds: float = 10.0,
    ) -> None:
        self.settings = settings
        self.role = RuntimeRole(role)
        _validate_capability_mask(self.role, capability_mask)
        if (
            not math.isfinite(heartbeat_interval_seconds)
            or heartbeat_interval_seconds <= 0
        ):
            raise ValueError("heartbeat_interval_seconds must be positive and finite")
        if not math.isfinite(startup_timeout_seconds) or startup_timeout_seconds <= 0:
            raise ValueError("startup_timeout_seconds must be positive and finite")
        self.capability_mask = capability_mask
        self.heartbeat_interval_seconds = heartbeat_interval_seconds
        self.startup_timeout_seconds = startup_timeout_seconds
        self.application_name = build_runtime_application_name(
            settings,
            self.role,
            capability_mask,
        )
        self._stop = threading.Event()
        self._registered = threading.Event()
        self._startup_finished = threading.Event()
        self._startup_error: BaseException | None = None
        self._thread: threading.Thread | None = None
        self._engine: Engine | None = None

    def start(self) -> None:
        if self._thread is not None:
            raise RuntimePresenceError("runtime presence lease is already started")
        self._engine = create_engine(
            self.settings.database_url,
            poolclass=NullPool,
            isolation_level="AUTOCOMMIT",
            pool_pre_ping=True,
        )
        self._thread = threading.Thread(
            target=self._run,
            name=f"runtime-presence-{self.role.value}",
            daemon=True,
        )
        self._thread.start()
        if not self._startup_finished.wait(self.startup_timeout_seconds):
            self.close()
            raise RuntimePresenceError("runtime presence registration timed out")
        if self._startup_error is not None:
            error = self._startup_error
            self.close()
            raise RuntimePresenceError("runtime presence registration failed") from error
        if not self._registered.is_set():
            self.close()
            raise RuntimePresenceError("runtime presence registration failed")

    def close(self) -> None:
        self._stop.set()
        thread = self._thread
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=max(self.heartbeat_interval_seconds + 2.0, 3.0))
        engine = self._engine
        if engine is not None:
            engine.dispose()
        self._thread = None
        self._engine = None

    def __enter__(self) -> "RuntimePresenceLease":
        self.start()
        return self

    def __exit__(self, *_exc_info: object) -> None:
        self.close()

    def _register(self, connection: Connection) -> None:
        connection.execute(
            _SET_APPLICATION_NAME_SQL,
            {"application_name": self.application_name},
        )
        acquired = connection.execute(
            _TRY_LOCK_SQL,
            {
                "namespace": RUNTIME_PRESENCE_NAMESPACE,
                "role_key": _ROLE_LOCK_KEYS[self.role],
            },
        ).scalar_one()
        if acquired is not True:
            raise RuntimePresenceError("runtime presence advisory lock unavailable")

    def _unlock(self, connection: Connection) -> None:
        try:
            connection.execute(
                _UNLOCK_SQL,
                {
                    "namespace": RUNTIME_PRESENCE_NAMESPACE,
                    "role_key": _ROLE_LOCK_KEYS[self.role],
                },
            )
        except SQLAlchemyError:
            # Closing the session is the authoritative unlock path.
            pass

    def _run(self) -> None:
        engine = self._engine
        if engine is None:
            self._startup_error = RuntimePresenceError(
                "runtime presence engine is unavailable"
            )
            self._startup_finished.set()
            return
        first_attempt = True
        while not self._stop.is_set():
            try:
                with engine.connect() as connection:
                    self._register(connection)
                    self._registered.set()
                    if first_attempt:
                        self._startup_finished.set()
                    first_attempt = False
                    connection.execute(text("SELECT 1"))
                    while not self._stop.wait(self.heartbeat_interval_seconds):
                        connection.execute(text("SELECT 1"))
                    self._unlock(connection)
                    return
            except (SQLAlchemyError, RuntimePresenceError) as exc:
                self._registered.clear()
                if first_attempt:
                    self._startup_error = exc
                    self._startup_finished.set()
                    return
                logger.warning(
                    "runtime presence connection lost role=%s; retrying",
                    self.role.value,
                )
                if self._stop.wait(min(self.heartbeat_interval_seconds, 5.0)):
                    return


__all__ = [
    "REQUIRED_RUNTIME_ROLES",
    "RUNTIME_PRESENCE_NAMESPACE",
    "RUNTIME_PRESENCE_FRESH_SECONDS",
    "RUNTIME_PRESENCE_HEARTBEAT_SECONDS",
    "RuntimeCapability",
    "RuntimeIdentity",
    "RuntimePresenceError",
    "RuntimePresenceLease",
    "RuntimePresenceObservation",
    "RuntimePresenceStatus",
    "RuntimeReadiness",
    "RuntimeRole",
    "RuntimeRoleReadiness",
    "build_runtime_application_name",
    "build_runtime_fingerprint",
    "control_capability_mask",
    "parse_runtime_application_name",
    "read_runtime_readiness",
    "summarize_runtime_presence",
]
