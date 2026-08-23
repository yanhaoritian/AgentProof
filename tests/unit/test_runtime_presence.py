from __future__ import annotations

from agentproof.config import Settings
from agentproof.infrastructure.runtime_presence import (
    RuntimePresenceObservation,
    RuntimePresenceStatus,
    RuntimeRole,
    build_runtime_application_name,
    build_runtime_fingerprint,
    control_capability_mask,
    parse_runtime_application_name,
    summarize_runtime_presence,
)


def _settings(**updates: object) -> Settings:
    return Settings(
        _env_file=None,
        agentproof_code_sha="a" * 40,
        agentproof_image_digest="sha256:" + ("b" * 64),
        **updates,
    )


def _observations(
    settings: Settings,
    *,
    ages: dict[RuntimeRole, float] | None = None,
    masks: dict[RuntimeRole, int] | None = None,
) -> list[RuntimePresenceObservation]:
    ages = ages or {}
    masks = masks or {}
    return [
        RuntimePresenceObservation(
            lock_role=role,
            application_name=build_runtime_application_name(
                settings,
                role,
                masks.get(role, 0),
            ),
            age_seconds=ages.get(role, 0.1),
        )
        for role in RuntimeRole
    ]


def test_application_name_is_short_strict_and_contains_no_sensitive_values() -> None:
    settings = _settings(
        database_url="postgresql+psycopg://secret-user:secret-password@db/agentproof",
        openai_api_key="secret-api-key-value",
        public_base_url="https://private.example.test",
    )
    mask = control_capability_mask(casegen_available=True, judge_available=False)

    value = build_runtime_application_name(settings, RuntimeRole.WORKER_CONTROL, mask)
    identity = parse_runtime_application_name(value)

    assert value.startswith("ap1:c:01:")
    assert len(value.encode("ascii")) <= 63
    assert identity is not None
    assert identity.role is RuntimeRole.WORKER_CONTROL
    assert identity.capability_mask == 1
    assert len(identity.fingerprint) == 43
    assert "secret" not in value
    assert "http" not in value


def test_application_name_parser_rejects_noncanonical_or_unsupported_values() -> None:
    settings = _settings()
    canonical = build_runtime_application_name(settings, RuntimeRole.WORKER_RUNNER)

    assert parse_runtime_application_name(canonical.upper()) is None
    assert parse_runtime_application_name(canonical + " ") is None
    assert parse_runtime_application_name(canonical.replace("ap1:r:00", "ap1:r:01")) is None
    assert parse_runtime_application_name("ap1:x:00:" + ("a" * 43)) is None
    assert parse_runtime_application_name(None) is None


def test_fingerprint_uses_full_sha256_and_role_compatible_nonsecret_config() -> None:
    settings = _settings()
    changed_secret = settings.model_copy(
        update={
            "database_url": "postgresql+psycopg://other:other@different/other",
            "openai_api_key": "different-secret",
            "share_signing_key": "different-signing-secret-with-more-than-32-bytes",
        }
    )
    changed_runner_policy = settings.model_copy(update={"allowed_target_hosts": "different"})

    for role in RuntimeRole:
        fingerprint = build_runtime_fingerprint(settings, role)
        assert len(fingerprint) == 43
        assert fingerprint == build_runtime_fingerprint(changed_secret, role)
    assert build_runtime_fingerprint(
        settings, RuntimeRole.WORKER_RUNNER
    ) != build_runtime_fingerprint(changed_runner_policy, RuntimeRole.WORKER_RUNNER)
    assert build_runtime_fingerprint(
        settings, RuntimeRole.WORKER_CONTROL
    ) == build_runtime_fingerprint(changed_runner_policy, RuntimeRole.WORKER_CONTROL)


def test_control_fingerprint_binds_canonical_evaluator_descriptor() -> None:
    settings = _settings(
        control_evaluator_mode="openai",
        control_evaluator_model="judge-model-a",
        control_evaluator_base_url="https://provider-a.example/v1",
    )
    changed_model = settings.model_copy(
        update={"control_evaluator_model": "judge-model-b"}
    )
    changed_endpoint = settings.model_copy(
        update={"control_evaluator_base_url": "https://provider-b.example/v1"}
    )
    changed_secret = settings.model_copy(
        update={"openai_api_key": "another-provider-secret"}
    )

    fingerprint = build_runtime_fingerprint(settings, RuntimeRole.WORKER_CONTROL)

    assert fingerprint != build_runtime_fingerprint(
        changed_model, RuntimeRole.WORKER_CONTROL
    )
    assert fingerprint != build_runtime_fingerprint(
        changed_endpoint, RuntimeRole.WORKER_CONTROL
    )
    assert fingerprint == build_runtime_fingerprint(
        changed_secret, RuntimeRole.WORKER_CONTROL
    )


def test_all_roles_ready_with_degraded_optional_control_providers() -> None:
    settings = _settings()
    observations = _observations(
        settings,
        masks={RuntimeRole.WORKER_CONTROL: 0},
    )

    result = summarize_runtime_presence(observations, settings)

    assert result.status is RuntimePresenceStatus.READY
    assert result.ready is True
    control = result.roles[0]
    assert control.status is RuntimePresenceStatus.READY
    assert control.capabilities == {
        "casegen_provider": False,
        "judge_provider": False,
    }


def test_role_statuses_cover_missing_stale_incompatible_malformed_and_mixed() -> None:
    settings = _settings()

    missing = summarize_runtime_presence(
        [item for item in _observations(settings) if item.lock_role is not RuntimeRole.SCHEDULER],
        settings,
    )
    assert missing.status is RuntimePresenceStatus.MIXED
    assert missing.roles[2].status is RuntimePresenceStatus.MISSING

    stale = summarize_runtime_presence(
        _observations(settings, ages={RuntimeRole.WORKER_RUNNER: 21.0}),
        settings,
    )
    assert stale.roles[1].status is RuntimePresenceStatus.STALE

    incompatible_settings = settings.model_copy(update={"agentproof_code_sha": "c" * 40})
    incompatible_rows = _observations(settings)
    incompatible_rows[1] = RuntimePresenceObservation(
        lock_role=RuntimeRole.WORKER_RUNNER,
        application_name=build_runtime_application_name(
            incompatible_settings, RuntimeRole.WORKER_RUNNER
        ),
        age_seconds=0.1,
    )
    incompatible = summarize_runtime_presence(incompatible_rows, settings)
    assert incompatible.roles[1].status is RuntimePresenceStatus.INCOMPATIBLE

    malformed_rows = _observations(settings)
    malformed_rows[1] = RuntimePresenceObservation(
        lock_role=RuntimeRole.WORKER_RUNNER,
        application_name="not-agentproof-presence",
        age_seconds=0.1,
    )
    malformed = summarize_runtime_presence(malformed_rows, settings)
    assert malformed.roles[1].status is RuntimePresenceStatus.MALFORMED

    mixed_rows = _observations(settings)
    mixed_rows.append(
        RuntimePresenceObservation(
            lock_role=RuntimeRole.WORKER_CONTROL,
            application_name=build_runtime_application_name(
                settings,
                RuntimeRole.WORKER_CONTROL,
                control_capability_mask(
                    casegen_available=True,
                    judge_available=False,
                ),
            ),
            age_seconds=0.1,
        )
    )
    mixed = summarize_runtime_presence(mixed_rows, settings)
    assert mixed.roles[0].status is RuntimePresenceStatus.MIXED


def test_unknown_lock_in_reserved_namespace_fails_closed() -> None:
    settings = _settings()
    observations = _observations(settings)
    observations.append(
        RuntimePresenceObservation(
            lock_role=None,
            application_name="ap1:c:00:" + ("a" * 43),
            age_seconds=0.1,
        )
    )

    result = summarize_runtime_presence(observations, settings)

    assert result.status is RuntimePresenceStatus.MALFORMED
    assert result.ready is False
