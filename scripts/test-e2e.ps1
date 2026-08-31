[CmdletBinding()]
param(
    [ValidateSet("chromium", "chrome", "msedge")]
    [string]$Browser = "chromium",
    [switch]$InstallBrowser
)

$ErrorActionPreference = "Stop"

function Get-FreeLoopbackPort {
    $listener = [Net.Sockets.TcpListener]::new([Net.IPAddress]::Loopback, 0)
    try {
        $listener.Start()
        return ([Net.IPEndPoint]$listener.LocalEndpoint).Port
    } finally {
        $listener.Stop()
    }
}

$repoRoot = (Resolve-Path -LiteralPath (Join-Path $PSScriptRoot "..")).Path
$pythonPath = Join-Path $repoRoot ".venv\Scripts\python.exe"
$composeFile = Join-Path $repoRoot "docker-compose.yml"
$e2eComposeFile = Join-Path $repoRoot "tests\e2e\docker-compose.e2e.yml"
$runSuffix = [Guid]::NewGuid().ToString("N").Substring(0, 8)
$e2eProjectName = "agentproof-e2e-$PID-$runSuffix".ToLowerInvariant()
$gatewayPort = Get-FreeLoopbackPort
$baseUrl = "http://127.0.0.1:$gatewayPort"
$composeArguments = @(
    "compose",
    "--project-name", $e2eProjectName,
    "--file", $composeFile,
    "--file", $e2eComposeFile
)

if (-not (Test-Path -LiteralPath $pythonPath -PathType Leaf)) {
    throw "Missing .venv Python. Create the local virtual environment and install requirements-dev.txt."
}
if ($null -eq (Get-Command docker -ErrorAction SilentlyContinue)) {
    throw "Docker is not available. Install or start Docker Desktop before local E2E."
}

$environmentOverrides = [ordered]@{
    "DATABASE_URL" = "postgresql+psycopg://agentproof:agentproof@postgres:5432/agentproof_test_e2e"
    "ARTIFACT_ROOT" = "/data/artifacts"
    "APP_ENV" = "development"
    "AGENTPROOF_APP_IMAGE" = "agentproof-app:$e2eProjectName"
    "AGENTPROOF_CODE_SHA" = "e2e-unversioned-development"
    "AGENTPROOF_IMAGE_DIGEST" = "e2e-unversioned-development"
    "AGENTPROOF_GATEWAY_PORT" = [string]$gatewayPort
    "PUBLIC_BASE_URL" = $baseUrl
    "SHARE_SIGNING_KEY" = "agentproof-local-e2e-share-signing-key-public-not-secret-v1"
    "CASEGEN_PROVIDER" = "template"
    "JUDGE_PROVIDER" = "template"
    "SOURCE_AUDIT_ENABLED" = "true"
    "OPENAI_API_KEY" = ""
    "ALLOWED_TARGET_HOSTS" = "demo-agent,paperpilot-test,demo-http-target"
    "ALLOWED_TARGET_PORTS" = "443,8081"
    "ALLOWED_HTTP_TARGET_HOSTS" = "demo-http-target"
    "ALLOWED_PRIVATE_TARGET_HOSTS" = "demo-http-target"
    "ALLOW_HTTP_TARGETS" = "false"
    "AGENTPROOF_DEMO_HTTP_TARGET_URL" = "http://demo-http-target:8081/invoke"
    "AGENTPROOF_E2E" = "1"
    "AGENTPROOF_E2E_BASE_URL" = $baseUrl
    "AGENTPROOF_E2E_GOLDEN_ID" = ""
    "AGENTPROOF_E2E_PROJECT_NAME" = "E2E TEST-ONLY · NON-HUMAN · NON-PUBLIC"
}
$savedEnvironment = @{}
foreach ($name in $environmentOverrides.Keys) {
    $savedEnvironment[$name] = [Environment]::GetEnvironmentVariable($name, "Process")
    [Environment]::SetEnvironmentVariable(
        $name,
        [string]$environmentOverrides[$name],
        "Process"
    )
}

$testFailure = $null
$cleanupFailure = $null
Push-Location -LiteralPath $repoRoot
try {
    & $pythonPath -c "import playwright, pytest_playwright"
    if ($LASTEXITCODE -ne 0) {
        throw "Playwright test dependencies are missing. Run: .venv\Scripts\python.exe -m pip install -r requirements-e2e.txt"
    }

    if ($InstallBrowser) {
        if ($Browser -ne "chromium") {
            throw "-InstallBrowser only installs bundled Chromium. Install the selected system browser separately or use -Browser chromium."
        }
        & $pythonPath -m playwright install chromium --no-shell
        if ($LASTEXITCODE -ne 0) {
            throw "Bundled Chromium installation failed."
        }
    }

    $browserPreflight = @'
import sys
from playwright.sync_api import sync_playwright

channel = sys.argv[1]
with sync_playwright() as playwright:
    launch_options = dict(headless=True, channel=channel)
    browser = playwright.chromium.launch(**launch_options)
    browser.close()
'@
    & $pythonPath -c $browserPreflight $Browser
    if ($LASTEXITCODE -ne 0) {
        if ($Browser -eq "chromium") {
            throw "Bundled Chromium is unavailable. Re-run with -InstallBrowser."
        }
        throw "The '$Browser' browser channel is unavailable. Install it or use -Browser chromium -InstallBrowser."
    }

    $configArguments = $composeArguments + @("config", "--format", "json")
    $composeModel = (& docker @configArguments | Out-String) | ConvertFrom-Json
    if ($LASTEXITCODE -ne 0 -or [string]$composeModel.name -cne $e2eProjectName) {
        throw "docker-compose.yml did not pass Compose validation."
    }

    # Build the unique shared application tag exactly once. Building every
    # service concurrently can create several service-specific image IDs that
    # race to the same tag before Compose starts the isolated stack.
    $buildArguments = $composeArguments + @("build", "api", "demo-http-target")
    & docker @buildArguments
    if ($LASTEXITCODE -ne 0) {
        throw "The isolated AgentProof E2E images did not build successfully."
    }
    $startArguments = $composeArguments + @("up", "--no-build", "--detach", "--wait")
    & docker @startArguments
    if ($LASTEXITCODE -ne 0) {
        throw "The isolated AgentProof E2E Compose stack did not start successfully."
    }

    $expectedAppImage = [string]$environmentOverrides["AGENTPROOF_APP_IMAGE"]
    $actualImageId = (
        & docker image inspect --format '{{.Id}}' $expectedAppImage |
            Out-String
    ).Trim().ToLowerInvariant()
    if ($LASTEXITCODE -ne 0 -or $actualImageId -notmatch '^sha256:[0-9a-f]{64}$') {
        throw "The pinned isolated E2E application image is unavailable."
    }
    foreach ($service in @("migrate", "api", "worker-control", "worker-runner", "scheduler")) {
        $serviceIdArguments = $composeArguments + @("ps", "--all", "--quiet", $service)
        $serviceId = (& docker @serviceIdArguments | Out-String).Trim()
        if ($LASTEXITCODE -ne 0 -or [string]::IsNullOrWhiteSpace($serviceId)) {
            throw "The pinned isolated E2E '$service' container is missing."
        }
        $configuredImage = (
            & docker inspect --format '{{.Config.Image}}' $serviceId |
                Out-String
        ).Trim()
        $runningImageId = (
            & docker inspect --format '{{.Image}}' $serviceId |
                Out-String
        ).Trim().ToLowerInvariant()
        if ($configuredImage -cne $expectedAppImage -or $runningImageId -cne $actualImageId) {
            throw "The isolated E2E application services do not share the pinned image."
        }
    }

    foreach ($service in @("postgres", "gateway")) {
        $expectedBaseImage = [string]$composeModel.services.$service.image
        $expectedBaseImageId = (
            & docker image inspect --format '{{.Id}}' $expectedBaseImage |
                Out-String
        ).Trim().ToLowerInvariant()
        if ($LASTEXITCODE -ne 0 -or $expectedBaseImageId -notmatch '^sha256:[0-9a-f]{64}$') {
            throw "The digest-pinned E2E '$service' image is unavailable."
        }
        $serviceIdArguments = $composeArguments + @("ps", "--quiet", $service)
        $serviceId = (& docker @serviceIdArguments | Out-String).Trim()
        if ($LASTEXITCODE -ne 0 -or [string]::IsNullOrWhiteSpace($serviceId)) {
            throw "The digest-pinned E2E '$service' container is missing."
        }
        $configuredImage = (
            & docker inspect --format '{{.Config.Image}}' $serviceId |
                Out-String
        ).Trim()
        $runningImageId = (
            & docker inspect --format '{{.Image}}' $serviceId |
                Out-String
        ).Trim().ToLowerInvariant()
        if (
            $configuredImage -cne $expectedBaseImage -or
            $runningImageId -cne $expectedBaseImageId
        ) {
            throw "The isolated E2E '$service' container does not use its digest-pinned image."
        }
    }

    $gatewayIdArguments = $composeArguments + @("ps", "--quiet", "gateway")
    $gatewayId = (& docker @gatewayIdArguments | Out-String).Trim()
    if ($LASTEXITCODE -ne 0 -or [string]::IsNullOrWhiteSpace($gatewayId)) {
        throw "The isolated AgentProof E2E gateway is not running."
    }

    try {
        $readiness = Invoke-RestMethod -Uri "$baseUrl/health/ready" -TimeoutSec 10
    } catch {
        throw "The isolated Compose gateway did not answer $baseUrl/health/ready."
    }
    if ([string]$readiness.status -cne "ready") {
        throw "The local Compose readiness endpoint did not return status=ready."
    }
    if (
        [string]$readiness.code_sha -cne "e2e-unversioned-development" -or
        [string]$readiness.image_digest -cne "e2e-unversioned-development"
    ) {
        throw "The isolated stack is not labelled as an unversioned local E2E build."
    }

    $fixtureArguments = $composeArguments + @(
        "exec", "--no-TTY", "api",
        "python", "tests/e2e/seed_guided_fixture.py",
        "--acknowledge", "TEST-ONLY-NON-HUMAN-NON-PUBLIC"
    )
    $fixtureOutput = (& docker @fixtureArguments | Out-String).Trim()
    if ($LASTEXITCODE -ne 0 -or [string]::IsNullOrWhiteSpace($fixtureOutput)) {
        throw "The isolated E2E Golden fixture could not be created."
    }
    try {
        $fixture = $fixtureOutput | ConvertFrom-Json
    } catch {
        throw "The isolated E2E Golden fixture did not return valid JSON."
    }
    if (
        [string]$fixture.schema_version -cne "agentproof.e2e-guided-fixture.v1" -or
        [string]$fixture.project_name -cne [string]$environmentOverrides["AGENTPROOF_E2E_PROJECT_NAME"] -or
        [int]$fixture.case_count -ne 30 -or
        [bool]$fixture.test_only -ne $true -or
        [bool]$fixture.human_attested -ne $false -or
        [bool]$fixture.publication_eligible -ne $false -or
        [string]$fixture.golden_set_version_id -notmatch '^[0-9a-f-]{36}$' -or
        [string]$fixture.golden_checksum -notmatch '^[0-9a-f]{64}$'
    ) {
        throw "The isolated E2E Golden fixture provenance contract is invalid."
    }
    [Environment]::SetEnvironmentVariable(
        "AGENTPROOF_E2E_GOLDEN_ID",
        [string]$fixture.golden_set_version_id,
        "Process"
    )

    $pytestArguments = @(
        "-m", "pytest",
        "tests/e2e",
        "-m", "e2e",
        "--browser", "chromium",
        "--browser-channel", $Browser,
        "--tracing", "retain-on-failure",
        "--screenshot", "only-on-failure",
        "--output", "test-results/e2e"
    )
    & $pythonPath @pytestArguments
    if ($LASTEXITCODE -ne 0) {
        throw "Playwright E2E failed with exit code $LASTEXITCODE. Artifacts are under test-results/e2e."
    }
} catch {
    $testFailure = $_
} finally {
    $cleanupArguments = $composeArguments + @(
        "down",
        "--volumes",
        "--remove-orphans",
        "--rmi", "local"
    )
    & docker @cleanupArguments
    if ($LASTEXITCODE -ne 0) {
        $cleanupFailure = "The isolated E2E Compose project could not be fully cleaned up."
    }
    Pop-Location
    foreach ($name in $environmentOverrides.Keys) {
        [Environment]::SetEnvironmentVariable(
            $name,
            $savedEnvironment[$name],
            "Process"
        )
    }
}

if ($null -ne $testFailure) {
    throw $testFailure
}
if ($null -ne $cleanupFailure) {
    throw $cleanupFailure
}
