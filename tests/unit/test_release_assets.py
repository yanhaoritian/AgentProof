from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest


ROOT = Path(__file__).resolve().parents[2]


def _read(relative_path: str) -> str:
    return (ROOT / relative_path).read_text(encoding="utf-8")


def _service_block(compose: str, service: str) -> str:
    match = re.search(
        rf"(?ms)^  {re.escape(service)}:\n(?P<body>.*?)(?=^  [A-Za-z0-9_-]+:\n|\Z)",
        compose,
    )
    assert match is not None, f"missing Compose service: {service}"
    return match.group("body")


def _top_level_block(compose: str, key: str) -> str:
    match = re.search(
        rf"(?ms)^{re.escape(key)}:\s*(?:&[A-Za-z0-9_-]+)?\n(?P<body>.*?)(?=^[A-Za-z0-9_-]+:|\Z)",
        compose,
    )
    assert match is not None, f"missing Compose block: {key}"
    return match.group("body")


def _render_local_compose(tmp_path: Path) -> dict[str, object]:
    if shutil.which("docker") is None:
        pytest.skip("Docker CLI is required to render the release Compose contract")
    empty_env = tmp_path / "empty.env"
    empty_env.write_text("", encoding="utf-8")
    process_env = os.environ.copy()
    process_env.update(
        {
            "JUDGE_PROVIDER": "openai",
            "JUDGE_MODEL": "synthetic-judge-v1",
            "OPENAI_BASE_URL": "https://judge.example/v1",
            "OPENAI_API_KEY": "synthetic-compose-key",
        }
    )
    completed = subprocess.run(
        [
            "docker",
            "compose",
            "--env-file",
            str(empty_env),
            "-f",
            str(ROOT / "docker-compose.yml"),
            "config",
            "--format",
            "json",
        ],
        cwd=ROOT,
        env=process_env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert completed.returncode == 0, "docker compose config failed"
    rendered = json.loads(completed.stdout)
    assert isinstance(rendered, dict)
    return rendered


def test_public_overlay_isolated_from_local_project_and_dotenv() -> None:
    overlay = _read("docker-compose.public.yml")
    base = _read("docker-compose.yml")

    assert overlay.startswith("name: agentproof-public\n")
    assert "image: ${AGENTPROOF_APP_IMAGE:-agentproof-app:development}" in base
    assert overlay.count("env_file: !reset []") == 5
    assert overlay.count("environment: !override") == 5
    for service in ("migrate", "api", "worker-control", "worker-runner", "scheduler"):
        service_block = _service_block(overlay, service)
        assert "env_file: !reset []" in service_block


def test_compose_secrets_and_egress_are_role_scoped() -> None:
    base = _read("docker-compose.yml")
    public = _read("docker-compose.public.yml")
    caddy = _read("ops/caddy/Caddyfile.public")

    common = _top_level_block(base, "x-common-app-environment")
    assert "SHARE_SIGNING_KEY" not in common
    assert "OPENAI_API_KEY" not in common
    assert "CASEGEN_PROVIDER" not in common
    assert "JUDGE_PROVIDER" not in common
    assert "CONTROL_EVALUATOR_MODE" in common
    assert "CONTROL_EVALUATOR_MODEL" in common
    assert "CONTROL_EVALUATOR_BASE_URL" in common

    api = _service_block(base, "api")
    control = _service_block(base, "worker-control")
    runner = _service_block(base, "worker-runner")
    assert "SHARE_SIGNING_KEY" in api
    assert "OPENAI_API_KEY" not in api
    assert "CASEGEN_PROVIDER" not in api
    assert "JUDGE_PROVIDER" not in api
    assert "OPENAI_API_KEY" in control
    assert "CASEGEN_PROVIDER" in control
    assert "JUDGE_PROVIDER" in control
    assert "SHARE_SIGNING_KEY" not in control
    assert "SHARE_SIGNING_KEY" not in runner
    assert "OPENAI_API_KEY" not in runner
    assert "CASEGEN_PROVIDER" not in runner
    assert "JUDGE_PROVIDER" not in runner

    public_common = _top_level_block(public, "x-public-common-environment")
    public_api = _top_level_block(public, "x-public-api-environment")
    public_control = _top_level_block(public, "x-public-control-environment")
    public_runner = _top_level_block(public, "x-public-runner-environment")
    assert "SHARE_SIGNING_KEY" not in public_common
    assert "OPENAI_API_KEY" not in public_common
    assert "CONTROL_EVALUATOR_MODE: template" in public_common
    assert "CONTROL_EVALUATOR_MODEL: offline-exact-evidence-v1" in public_common
    assert "SHARE_SIGNING_KEY" in public_api
    assert "CASEGEN_PROVIDER" not in public_api
    assert "JUDGE_PROVIDER" not in public_api
    assert "CASEGEN_PROVIDER: template" in public_control
    assert "JUDGE_PROVIDER: template" in public_control
    assert "JUDGE_MODEL: offline-exact-evidence-v1" in public_control
    assert "SHARE_SIGNING_KEY" not in public_control
    assert "SHARE_SIGNING_KEY" not in public_runner
    assert "OPENAI_API_KEY" not in public_runner

    assert "networks: [data, control-provider-egress]" in control
    assert "networks: [data, runner-egress, demo-target]" in runner
    assert "networks: [control, gateway-egress]" in _service_block(base, "gateway")
    assert "control:\n    internal: true" in base
    assert "data:\n    internal: true" in base
    assert "demo-target:\n    internal: true" in base
    api_healthcheck = _service_block(base, "api")
    assert "http://localhost:8000/health/ready" in api_healthcheck
    assert "http://localhost:8000/health/live" not in api_healthcheck

    public_control_service = _service_block(public, "worker-control")
    public_runner_service = _service_block(public, "worker-runner")
    assert "networks: !override\n      - data" in public_control_service
    assert "control-provider-egress" not in public_control_service
    assert "networks: !override\n      - data\n      - demo-target" in public_runner_service
    assert "runner-egress" not in public_runner_service
    assert "not method GET HEAD" in caddy
    assert "respond @notReadOnly 405" in caddy


def test_rendered_compose_shares_descriptor_without_sharing_judge_credentials(
    tmp_path: Path,
) -> None:
    rendered = _render_local_compose(tmp_path)
    services = rendered["services"]
    assert isinstance(services, dict)
    descriptor = {
        "CONTROL_EVALUATOR_MODE": "openai",
        "CONTROL_EVALUATOR_MODEL": "synthetic-judge-v1",
        "CONTROL_EVALUATOR_BASE_URL": "https://judge.example/v1",
    }
    for service_name in ("api", "worker-runner", "worker-control"):
        environment = services[service_name]["environment"]
        for key, value in descriptor.items():
            assert environment[key] == value

    for service_name in ("api", "worker-runner", "migrate", "scheduler"):
        environment = services[service_name]["environment"]
        assert "OPENAI_API_KEY" not in environment
        assert "JUDGE_PROVIDER" not in environment

    control_environment = services["worker-control"]["environment"]
    assert control_environment["OPENAI_API_KEY"] == "synthetic-compose-key"
    assert control_environment["JUDGE_PROVIDER"] == "openai"


def test_target_runtime_secret_example_injects_only_the_runner() -> None:
    example = _read("ops/examples/runner-secret.override.example.yml")

    assert "worker-runner:" in example
    assert example.count("AGENTPROOF_TARGET_SECRET_EXAMPLE") == 2
    assert "${AGENTPROOF_TARGET_SECRET_EXAMPLE:?set in the invoking process only}" in example
    assert "api:" not in example
    assert "worker-control:" not in example
    assert "SHARE_SIGNING_KEY" not in example
    assert "OPENAI_API_KEY" not in example


def test_revision_bound_evidence_entrypoints_reject_dirty_worktrees() -> None:
    for relative_path in ("scripts/demo.ps1", "scripts/self-test.ps1"):
        script = _read(relative_path)
        assert "git status --porcelain=v1 --untracked-files=all" in script
        assert "$PSScriptRoot" in script
        assert "dirty or untracked Git worktree" in script
        assert "docker image inspect --format '{{.Id}}'" in script
        assert "AGENTPROOF_IMAGE_DIGEST=$actualImageId" in script
        assert "$previousAppImage" in script

    assert '"agentproof-app:git-$codeSha"' in _read("scripts/demo.ps1")
    assert (
        '"agentproof-app:self-test-git-$codeSha"'
        in _read("scripts/self-test.ps1")
    )

    self_test_script = _read("scripts/self-test.ps1")
    assert "--output-root /data/artifacts/public/day7-self-test" in self_test_script
    assert "--generation-id $generationId" in self_test_script
    assert "--image-digest $actualImageId" in self_test_script
    assert "--output /data/artifacts/public/day7-demo/evaluator-self-test.json" not in self_test_script
    assert "docker run --rm" in self_test_script
    assert "--network none" in self_test_script
    assert "--read-only" in self_test_script
    assert "--cap-drop ALL" in self_test_script
    assert "--security-opt no-new-privileges:true" in self_test_script
    assert "--mount type=volume,src=agentproof_artifact-data,dst=/data/artifacts" in self_test_script
    assert "com.docker.compose.project" in self_test_script
    assert "com.docker.compose.volume" in self_test_script
    assert "ConvertFrom-Json -ErrorAction Stop" in self_test_script
    assert "volumeLabels.'com.docker.compose.project'" in self_test_script
    assert "$actualImageId python -m agentproof.day7_self_test" in self_test_script
    assert "$appImage python -m agentproof.day7_self_test" not in self_test_script
    assert "docker compose @composeArgs run" not in self_test_script

    makefile = _read("Makefile")
    assert "git status --porcelain=v1 --untracked-files=all" in makefile
    assert "eval-demo: ensure-clean" in makefile
    assert "self-test: ensure-clean" in makefile
    assert "app_image=agentproof-app:git-$$code_sha" in makefile
    assert "app_image=agentproof-app:self-test-git-$$code_sha" in makefile
    assert "$(AP_COMPOSE) build api demo-http-target" in makefile
    assert "$(AP_COMPOSE) build api" in makefile
    assert "automation must not attest this Human Gate" in makefile
    assert "FIXTURE_REVIEWER_ACTOR_ID" in makefile
    assert "--fixture-reviewer-actor-id" in makefile
    assert "generation_id=self-test-$$code_sha-$${image_id#sha256:}" in makefile
    assert "--image-digest $$image_id" in makefile
    assert "--generation-id $$generation_id" in makefile
    assert "--output-root /data/artifacts/public/day7-self-test" in makefile
    assert "--output /data/artifacts/public/day7-demo/evaluator-self-test.json" not in makefile
    assert "docker run --rm --network none --read-only --cap-drop ALL" in makefile
    assert "volume_identity" in makefile
    assert "'agentproof|artifact-data'" in makefile
    assert "$$image_id python -m agentproof.day7_self_test" in makefile
    assert "$$app_image python -m agentproof.day7_self_test" not in makefile

    dockerignore = _read(".dockerignore")
    for ignored_build_artifact in (
        "*.py[cod]",
        "*.egg-info",
        ".mypy_cache",
        ".ruff_cache",
        "dist",
        "build",
    ):
        assert ignored_build_artifact in dockerignore


def test_compose_base_images_are_digest_pinned_and_verified() -> None:
    compose = _read("docker-compose.yml")
    dockerfile = _read("Dockerfile")
    digest_pattern = r"@sha256:[0-9a-f]{64}"

    assert re.search(
        rf"ARG PYTHON_IMAGE=python:3\.12\.11-slim{digest_pattern}",
        dockerfile,
    )
    assert '"setuptools==83.0.0" "wheel==0.47.0"' in dockerfile
    assert "setuptools>=" not in dockerfile
    assert re.search(rf"image: postgres:16\.9-alpine{digest_pattern}", compose)
    assert re.search(rf"image: caddy:2\.10\.0-alpine{digest_pattern}", compose)
    assert "${AGENTPROOF_GATEWAY_PORT:-8000}:8000" in compose
    assert re.search(
        rf"postgres:16\.9-alpine{digest_pattern}",
        _read("scripts/restore.ps1"),
    )
    for relative_path in (
        "scripts/demo.ps1",
        "scripts/public-up.ps1",
        "scripts/test-e2e.ps1",
    ):
        script = _read(relative_path)
        assert 'foreach ($service in @("postgres", "gateway"))' in script
        assert "$expectedBaseImage" in script
        assert "$expectedBaseImageId" in script
        assert ".Config.Image" in script
        assert ".Image" in script


def test_compose_entrypoints_pin_project_and_files() -> None:
    makefile = _read("Makefile")
    assert "override AP_COMPOSE := docker compose -p agentproof -f docker-compose.yml" in makefile
    assert "\tdocker compose " not in makefile

    for relative_path in (
        "scripts/demo.ps1",
        "scripts/self-test.ps1",
        "scripts/restore.ps1",
    ):
        script = _read(relative_path)
        assert '"-p", "agentproof", "-f"' in script
        compose_calls = [
            line
            for line in script.splitlines()
            if re.search(r"^\s*docker compose ", line)
        ]
        assert compose_calls
        assert all("docker compose @composeArgs" in line for line in compose_calls)

    public_up = _read("scripts/public-up.ps1")
    assert '"-p", "agentproof-public"' in public_up
    assert '"-f", (Join-Path $repoRoot "docker-compose.yml")' in public_up
    assert '"-f", (Join-Path $repoRoot "docker-compose.public.yml")' in public_up
    public_calls = [
        line
        for line in public_up.splitlines()
        if re.search(r"^\s*docker compose ", line)
        and "docker compose version" not in line
    ]
    assert public_calls
    assert all("docker compose @composeArgs" in line for line in public_calls)
    assert "--wait-timeout 180" in public_up


def test_local_up_is_one_build_secret_free_and_fail_closed() -> None:
    script = _read("scripts/local-up.ps1")
    overlay = _read("ops/local-up.override.yml")

    parameter_block = script[: script.index(")\n\n$ErrorActionPreference")]
    assert "[string]$TargetEndpoint" in parameter_block
    assert "[switch]$AllowPrivateHttp" in parameter_block
    for forbidden_parameter in ("Secret", "Credential", "ApiKey", "Token"):
        assert forbidden_parameter not in parameter_block

    assert '".env.agentproof-local-policy"' in script
    assert "git check-ignore --quiet -- $policyEnv" in script
    assert '"--env-file", $policyEnv' in script
    assert '"-p", "agentproof"' in script
    assert '"-f", $baseCompose' in script
    assert '"-f", $localOverlay' in script
    assert "build: !reset null" in overlay
    assert "image: ${AGENTPROOF_APP_IMAGE:-agentproof-app:local}" in overlay
    assert overlay.count('"host.docker.internal:host-gateway"') == 2

    for ambient_conflict in (
        "DATABASE_URL",
        "ARTIFACT_ROOT",
        "AGENTPROOF_E2E",
        "AGENTPROOF_E2E_BASE_URL",
        "COMPOSE_PROJECT_NAME",
        "COMPOSE_FILE",
        "COMPOSE_PROFILES",
        "COMPOSE_ENV_FILES",
    ):
        assert f'"{ambient_conflict}"' in script
    assert "^AGENTPROOF_TARGET_SECRET_[A-Z0-9_]+$" in script
    assert "no value was used or printed" in script

    endpoint_validation = script.index("function Get-TargetEndpointPolicy")
    policy_write = script.index("Set-LocalPolicyEnv $policyEnv $endpointPolicy")
    docker_build = script.index("docker compose @composeArgs build api")
    migration = script.index("docker compose @composeArgs run --rm --no-deps migrate")
    app_start = script.index(
        "docker compose @composeArgs up --no-build --detach --wait --wait-timeout 120 "
        "--force-recreate --no-deps api"
    )
    readiness = script.index('Uri "http://127.0.0.1:8000/health/ready"')
    final_link = script.index(
        "http://127.0.0.1:8000/ui/test-my-agent", readiness
    )
    assert endpoint_validation < policy_write < docker_build < migration < app_start
    assert app_start < readiness < final_link
    assert script.count("--wait-timeout 120") == 2
    assert script.count("docker compose @composeArgs build api") == 1
    assert "build api demo-http-target" not in script

    for rejected_component in (
        "TargetEndpoint cannot contain whitespace, a backslash, query, or fragment",
        "TargetEndpoint cannot contain user info",
        "TargetEndpoint port must be an integer from 1 through 65535",
        "Private Target endpoints must use a named service identity",
        "TargetEndpoint DNS mixes private and non-private addresses",
        "HTTP or named private Targets require the explicit -AllowPrivateHttp",
    ):
        assert rejected_component in script
    assert '"ALLOW_HTTP_TARGETS=false"' in script
    assert '$canonicalHost -ceq "host.docker.internal"' in script
    assert "runtime SSRF validator" in script
    assert "API and Runner resolved different Target policies" in script
    assert "API and Runner must not receive provider credentials" in script
    assert '"CASEGEN_PROVIDER=template"' in script
    assert '"JUDGE_PROVIDER=template"' in script
    assert "OPENAI_API_KEY=" not in script
    assert "Read-Host" not in script
    assert "Start-Process" not in script


def test_startup_readiness_waits_are_bounded_and_diagnostics_are_allowlisted() -> None:
    local = _read("scripts/local-up.ps1")
    public = _read("scripts/public-up.ps1")

    assert local.count("--wait-timeout 120") == 2
    assert "--wait-timeout 180" in public
    for script in (local, public):
        start = script.index("function Write-SafeRuntimeRoleDiagnostics")
        end = script.index("\nfunction ", start + 1)
        diagnostic = script[start:end]
        assert 'exec -T api python -c $probe' in diagnostic
        assert "ConvertFrom-Json -ErrorAction Stop" in diagnostic
        assert '@("worker-control", "worker-runner", "scheduler")' in diagnostic
        assert "casegen_provider" in diagnostic
        assert "judge_provider" in diagnostic
        assert "Write-Warning $payloadText" not in diagnostic
        assert "expected_fingerprint" not in diagnostic
        assert "observed_fingerprints" not in diagnostic
        assert "capability_masks" not in diagnostic
        for sensitive_name in (
            "TargetEndpoint",
            "PUBLIC_BASE_URL",
            "OPENAI_API_KEY",
            "SHARE_SIGNING_KEY",
            "application_name",
            ".pid",
        ):
            assert sensitive_name not in diagnostic


def test_demo_requires_available_sample_marker_and_restrictive_csp() -> None:
    script = _read("scripts/demo.ps1")
    compose = _read("docker-compose.yml")

    assert "Automation must not attest this Human Gate" in script
    assert "[string]$FixtureReviewerActorId" in script
    assert "Assert-OpaqueFixtureReviewerActorId $FixtureReviewerActorId" in script
    assert "--fixture-reviewer-actor-id $FixtureReviewerActorId" in script
    assert 'Headers["X-AgentProof-Sample-Report"]' in script
    assert '$sampleState -cne "available"' in script
    assert "default-src 'none'" in script
    assert "frame-ancestors 'none'" in script
    assert "docker image inspect --format '{{.Id}}'" in script
    assert "docker compose @composeArgs up --no-build" in script
    assert "AGENTPROOF_IMAGE_DIGEST=$actualImageId" in script
    assert 'docker compose @composeArgs build api demo-http-target' in script
    assert 'Config.Image) -cne $appImage' in script
    assert "AGENTPROOF_CODE_SHA: ${AGENTPROOF_CODE_SHA:-unversioned-development}" in compose
    assert (
        "AGENTPROOF_IMAGE_DIGEST: "
        "${AGENTPROOF_IMAGE_DIGEST:-unversioned-development}"
    ) in compose


def test_demo_and_make_fail_closed_on_ambient_data_plane_configuration() -> None:
    script = _read("scripts/demo.ps1")
    makefile = _read("Makefile")

    for variable in (
        "DATABASE_URL",
        "ARTIFACT_ROOT",
        "COMPOSE_PROJECT_NAME",
        "COMPOSE_FILE",
        "COMPOSE_PROFILES",
        "COMPOSE_ENV_FILES",
    ):
        assert f'"{variable}"' in script
        assert variable in makefile
    conflict_check = script.index("Assert-NoDemoEnvironmentConflicts\n")
    config_read = script.index("config --format json")
    data_plane_check = script.index("Assert-LocalDemoDataPlane $demoConfig")
    build = script.index("build api demo-http-target")
    start = script.index("up --no-build")
    assert conflict_check < config_read < data_plane_check < build < start
    assert 'databaseUri.Host -cne "postgres"' in script
    assert 'environment.ARTIFACT_ROOT -cne "/data/artifacts"' in script
    assert 'Value.name -cne "agentproof_artifact-data"' in script
    assert "ensure-compose-isolation" in makefile
    assert "config --format json | python -c" in makefile
    assert 'c.get("name")=="agentproof"' in makefile
    assert '"agentproof_artifact-data"' in makefile
    assert "eval-demo: ensure-clean ensure-compose-isolation ensure-human-gate" in makefile


def test_backup_success_follows_verified_scheduler_restore_and_uses_runtime_image() -> None:
    script = _read("scripts/backup.ps1")
    scheduler_start = script.index("docker compose @composeArgs start scheduler")
    scheduler_error = script.index(
        '$schedulerRestoreError = "restoring retention scheduler failed',
        scheduler_start,
    )
    aggregate_error = script.index(
        "if ($null -ne $schedulerRestoreError)",
        scheduler_error,
    )
    success = script.index('Write-Host "Backup created:')

    assert scheduler_start < scheduler_error < aggregate_error < success
    assert "additionally, $schedulerRestoreError" in script
    assert "git rev-parse" not in script
    assert "running_image_id" in script
    assert "image_binding_verified" in script
    scheduler_stability_check = script.index(
        "Assert-SchedulerRunningAfterRestore $composeArgs $schedulerContainer",
        scheduler_start,
    )
    assert scheduler_start < scheduler_error < scheduler_stability_check < aggregate_error


def test_backup_rejects_runtime_sources_that_do_not_match_dump_and_archive() -> None:
    script = _read("scripts/backup.ps1")

    database_check = script.index(
        "Assert-BackupDatabaseSource $containerInfo[0] $backupComposeModel"
    )
    artifact_check = script.index(
        "Get-VerifiedBackupArtifactVolume $containerInfo[0] $backupComposeModel"
    )
    database_dump = script.index("docker compose @composeArgs exec -T postgres pg_dump")
    artifact_archive = script.index("tar -C /source -czf /backup/artifacts.tar.gz .")

    assert database_check < database_dump
    assert artifact_check < artifact_archive
    assert '$runtimeDatabaseUrl -cne $composeDatabaseUrl' in script
    assert '$databaseUri.Host -cne "postgres"' in script
    assert '$databaseName -cne $postgresDatabase' in script
    assert '-not [string]::IsNullOrEmpty($databaseUri.Query)' in script
    assert '-not [string]::IsNullOrEmpty($databaseUri.Fragment)' in script
    assert '$runtimeArtifactRoot -cne "/data/artifacts"' in script
    assert '$artifactVolume -cne $expectedVolume' in script
    assert "did not remain running/healthy after restart" in script


def test_browser_e2e_uses_one_pinned_application_image() -> None:
    script = _read("scripts/test-e2e.ps1")
    overlay = _read("tests/e2e/docker-compose.e2e.yml")
    fixture = _read("tests/e2e/seed_guided_fixture.py")

    assert '"agentproof-e2e-$PID-$runSuffix"' in script
    assert '"--project-name", $e2eProjectName' in script
    assert '"--file", $e2eComposeFile' in script
    assert "agentproof_test_e2e" in overlay
    assert "agentproof_test_e2e" in script
    assert '"AGENTPROOF_GATEWAY_PORT" = [string]$gatewayPort' in script
    assert '"AGENTPROOF_APP_IMAGE" = "agentproof-app:$e2eProjectName"' in script
    assert '@("build", "api", "demo-http-target")' in script
    assert '@("up", "--no-build", "--detach", "--wait")' in script
    assert '"down",' in script
    assert '"--volumes",' in script
    assert '"--remove-orphans",' in script
    assert '"--rmi", "local"' in script
    assert "NoStart" not in script
    assert "docker image inspect --format '{{.Id}}'" in script
    assert '@("migrate", "api", "worker-control", "worker-runner", "scheduler")' in script
    assert "configuredImage -cne $expectedAppImage" in script
    assert "runningImageId -cne $actualImageId" in script
    assert '"--acknowledge", "TEST-ONLY-NON-HUMAN-NON-PUBLIC"' in script
    assert 'actor_type="SYSTEM"' in fixture
    assert 'actor_type="HUMAN"' not in fixture
    assert 'action="golden_set.approved"' not in fixture
    assert '"human_attested": False' in fixture
    assert '"publication_eligible": False' in fixture


def test_backup_requires_explicit_verified_public_compose_context() -> None:
    script = _read("scripts/backup.ps1")

    assert "[string]$PublicEnvFile" in script
    assert "com.docker.compose.project=agentproof-public" in script
    assert "com.docker.compose.service=api" in script
    assert "Public backup requires exactly one running" in script
    assert "$publicDeclaredImageId -cne $publicImageId" in script
    assert '$publicApiInfo[0].Config.Image' in script
    assert '$env:AGENTPROOF_APP_IMAGE = $publicAppImage' in script
    assert 'Config.Image -cne $publicAppImage' in script
    assert 'Public $service provenance does not match the shared application image' in script
    for variable in (
        "COMPOSE_PROJECT_NAME",
        "COMPOSE_FILE",
        "COMPOSE_PROFILES",
        "COMPOSE_ENV_FILES",
    ):
        assert f'"{variable}"' in script
    assert '"--env-file", $resolvedPublicEnvFile' in script
    assert "docker compose @composeArgs config --quiet" in script
    assert "Assert-NoPublicEnvironmentConflicts" in script


def test_public_start_derives_and_verifies_actual_image_id() -> None:
    script = _read("scripts/public-up.ps1")
    public_env_example = _read(".env.public.example")

    assert "docker image inspect --format '{{.Id}}'" in script
    assert "docker compose @composeArgs up --no-build" in script
    assert "Running service $service does not use the inspected application image ID" in script
    assert "AGENTPROOF_IMAGE_DIGEST=$actualImageId" in script
    assert 'docker compose @composeArgs build api demo-http-target' in script
    assert "caddy validate --config /etc/caddy/Caddyfile" in script
    assert "validating the read-only public Gateway configuration" in script
    caddy_validation = script.index("caddy validate --config /etc/caddy/Caddyfile")
    public_start = script.index("docker compose @composeArgs up --no-build")
    assert caddy_validation < public_start
    assert 'Config.Image) -cne $appImage' in script
    assert "-GenerateSampleReport" not in public_env_example
    assert "AGENTPROOF_CODE_SHA=" not in public_env_example
    assert "AGENTPROOF_IMAGE_DIGEST=" not in public_env_example
    assert "Automation must not attest this Human Gate" in script
    assert "[string]$FixtureReviewerActorId" in script
    assert "--fixture-reviewer-actor-id $FixtureReviewerActorId" in script


def test_public_start_validates_compose_database_and_named_volumes_before_migration() -> None:
    script = _read("scripts/public-up.ps1")

    config_read = script.index("config --format json")
    data_plane_check = script.index("Assert-PublicDataPlane $publicConfig")
    first_build = script.index("build api demo-http-target")
    migration_start = script.index("up --no-build")
    assert config_read < data_plane_check < first_build < migration_start
    assert 'databaseUri.Host -cne "postgres"' in script
    assert 'databaseUri.Scheme -cne "postgresql+psycopg"' in script
    assert 'environment.ARTIFACT_ROOT -cne "/data/artifacts"' in script
    assert 'Value.name -cne "agentproof-public_artifact-data"' in script
    assert 'Value.name -cne "agentproof-public_postgres-data"' in script
    assert '[string]$artifactMounts[0].type -cne "volume"' in script
    assert '[string]$artifactMounts[0].source -cne "artifact-data"' in script


def test_public_start_binds_authenticated_readiness_to_this_release() -> None:
    script = _read("scripts/public-up.ps1")

    assert '[string]$payload.code_sha -cne $ExpectedCodeSha' in script
    assert '[string]$payload.image_digest -cne $ExpectedImageId' in script
    assert '$validatedOrigin + "/health/ready"' in script
    assert "Assert-AgentProofReady $readyResponse $codeSha $actualImageId" in script


def test_public_start_fails_closed_on_process_environment_and_auth_origin() -> None:
    script = _read("scripts/public-up.ps1")

    conflict_variables = {
        "DATABASE_URL",
        "PUBLIC_BASE_URL",
        "SHARE_SIGNING_KEY",
        "POSTGRES_PASSWORD",
        "PUBLIC_HOST",
        "DEMO_BASIC_AUTH_USER",
        "DEMO_BASIC_AUTH_HASH",
        "ALLOWED_TARGET_HOSTS",
        "ALLOWED_TARGET_PORTS",
        "ARTIFACT_ROOT",
        "AGENTPROOF_DEMO_HTTP_TARGET_URL",
        "COMPOSE_PROJECT_NAME",
        "COMPOSE_FILE",
        "COMPOSE_PROFILES",
        "COMPOSE_ENV_FILES",
    }
    for variable in conflict_variables:
        assert f'"{variable}"' in script

    public_overlay = _read("docker-compose.public.yml")
    interpolated = set(re.findall(r"\$\{([A-Z][A-Z0-9_]*)", public_overlay))
    interpolated.add("AGENTPROOF_APP_IMAGE")
    script_managed = {
        "AGENTPROOF_CODE_SHA",
        "AGENTPROOF_IMAGE_DIGEST",
        "AGENTPROOF_APP_IMAGE",
    }
    assert interpolated - script_managed <= conflict_variables

    conflict_check = script.index("Assert-NoPublicEnvironmentConflicts\n")
    first_compose_call = script.index(
        "docker compose @composeArgs config --format json"
    )
    origin_check = script.index(
        "Assert-PublicOriginMatchesGatewayHost $publicBaseUrl $configuredHost"
    )
    role_isolation_check = script.index("Assert-PublicRoleIsolation $publicConfig")
    first_build = script.index("docker compose @composeArgs build api demo-http-target")
    password_read = script.index("GetNetworkCredential().Password")
    authorization_build = script.index("[Text.Encoding]::UTF8.GetBytes")

    assert conflict_check < first_compose_call
    assert role_isolation_check < origin_check < first_build
    assert role_isolation_check < password_read < authorization_build
    assert "-MaximumRedirection 0" in script
    assert "$validatedOrigin + \"/sample-report\"" in script
