[CmdletBinding()]
param(
    [switch]$AcknowledgeSyntheticFixtureReview,
    [string]$FixtureReviewerActorId
)

$ErrorActionPreference = "Stop"

function Get-CleanHeadSha {
    $worktreeStatus = (git status --porcelain=v1 --untracked-files=all | Out-String)
    if ($LASTEXITCODE -ne 0) {
        throw "Could not inspect the Git worktree."
    }
    if (-not [string]::IsNullOrWhiteSpace($worktreeStatus)) {
        throw "Refusing to generate revision-bound evidence from a dirty or untracked Git worktree. Commit or remove the changes first."
    }

    $headSha = (git rev-parse --verify HEAD 2>$null | Out-String).Trim().ToLowerInvariant()
    if ($LASTEXITCODE -ne 0 -or $headSha -notmatch '^[0-9a-f]{40}$') {
        throw "A clean 40-character Git HEAD is required so the generated evidence is revision-bound."
    }
    return $headSha
}

function Assert-NoDemoEnvironmentConflicts {
    $inputs = @(
        "DATABASE_URL",
        "ARTIFACT_ROOT",
        "COMPOSE_PROJECT_NAME",
        "COMPOSE_FILE",
        "COMPOSE_PROFILES",
        "COMPOSE_ENV_FILES"
    )
    $conflicts = @(
        $inputs | Where-Object {
            $null -ne [Environment]::GetEnvironmentVariable($_, "Process")
        }
    )
    if ($conflicts.Count -ne 0) {
        throw (
            "Refusing Demo evidence generation because process-level database, " +
            "Artifact, or Compose variables are set: $($conflicts -join ', '). " +
            "Unset them and use the pinned Compose project; no values were read or printed."
        )
    }
    $dotenvPath = Join-Path $repoRoot ".env"
    if (
        (Test-Path -LiteralPath $dotenvPath -PathType Leaf) -and
        (Select-String -LiteralPath $dotenvPath -Quiet -Pattern '^[\s]*(?:export[\s]+)?(?:COMPOSE_PROJECT_NAME|COMPOSE_FILE|COMPOSE_PROFILES|COMPOSE_ENV_FILES)[\s]*=')
    ) {
        throw "Refusing Demo evidence generation because .env contains Compose control variables; remove those names and use the pinned project/file arguments."
    }
}

function Assert-OpaqueFixtureReviewerActorId([string]$ActorId) {
    if (
        [string]::IsNullOrWhiteSpace($ActorId) -or
        $ActorId -cne $ActorId.Trim() -or
        $ActorId -notmatch '^[A-Za-z0-9][A-Za-z0-9._:-]{0,199}$'
    ) {
        throw "FixtureReviewerActorId must be an explicit opaque identity reference of at most 200 characters; do not pass a name, email address, credential, or automation placeholder."
    }
}

function Assert-LocalDemoDataPlane([object]$ComposeModel) {
    $appServices = @("migrate", "api", "worker-control", "worker-runner", "scheduler")
    $databaseUrl = [string]$ComposeModel.services.api.environment.DATABASE_URL
    $postgresEnvironment = $ComposeModel.services.postgres.environment
    try {
        $databaseUri = [Uri]::new($databaseUrl, [UriKind]::Absolute)
        $userinfo = [string]$databaseUri.UserInfo
        $separator = $userinfo.IndexOf(':')
        if ($separator -lt 1) {
            throw "missing database credentials"
        }
        $databaseUser = [Uri]::UnescapeDataString($userinfo.Substring(0, $separator))
        $databasePassword = [Uri]::UnescapeDataString($userinfo.Substring($separator + 1))
        $databaseName = [Uri]::UnescapeDataString($databaseUri.AbsolutePath.TrimStart('/'))
        $databasePort = if ($databaseUri.Port -lt 0) { 5432 } else { $databaseUri.Port }
    } catch {
        throw "The Demo DATABASE_URL must point only to the pinned Compose postgres service."
    }
    if (
        $databaseUri.Scheme -cne "postgresql+psycopg" -or
        $databaseUri.Host -cne "postgres" -or
        $databasePort -ne 5432 -or
        $databaseName -cne [string]$postgresEnvironment.POSTGRES_DB -or
        $databaseName.Contains('/') -or
        $databaseUser -cne [string]$postgresEnvironment.POSTGRES_USER -or
        $databasePassword -cne [string]$postgresEnvironment.POSTGRES_PASSWORD -or
        -not [string]::IsNullOrEmpty($databaseUri.Query) -or
        -not [string]::IsNullOrEmpty($databaseUri.Fragment)
    ) {
        throw "The Demo DATABASE_URL must point only to the pinned Compose postgres service."
    }

    $artifactVolume = $ComposeModel.volumes.PSObject.Properties |
        Where-Object { $_.Name -ceq "artifact-data" } |
        Select-Object -First 1
    $postgresVolume = $ComposeModel.volumes.PSObject.Properties |
        Where-Object { $_.Name -ceq "postgres-data" } |
        Select-Object -First 1
    if (
        $null -eq $artifactVolume -or
        [string]$artifactVolume.Value.name -cne "agentproof_artifact-data" -or
        $null -eq $postgresVolume -or
        [string]$postgresVolume.Value.name -cne "agentproof_postgres-data"
    ) {
        throw "The Demo must use the pinned Compose project named data volumes."
    }
    foreach ($service in $appServices) {
        $serviceModel = $ComposeModel.services.$service
        $artifactMounts = @(
            $serviceModel.volumes | Where-Object {
                [string]$_.target -ceq "/data/artifacts"
            }
        )
        if (
            [string]$serviceModel.environment.DATABASE_URL -cne $databaseUrl -or
            [string]$serviceModel.environment.ARTIFACT_ROOT -cne "/data/artifacts" -or
            $artifactMounts.Count -ne 1 -or
            [string]$artifactMounts[0].type -cne "volume" -or
            [string]$artifactMounts[0].source -cne "artifact-data" -or
            $artifactMounts[0].read_only -eq $true
        ) {
            throw "Demo service $service does not use the pinned database and Artifact named volume."
        }
    }
}

$repoRoot = [System.IO.Path]::GetFullPath((Join-Path -Path $PSScriptRoot -ChildPath ".."))
$composeArgs = @("-p", "agentproof", "-f", (Join-Path $repoRoot "docker-compose.yml"))
$previousCodeSha = [Environment]::GetEnvironmentVariable("AGENTPROOF_CODE_SHA", "Process")
$previousImageId = [Environment]::GetEnvironmentVariable("AGENTPROOF_IMAGE_DIGEST", "Process")
$previousAppImage = [Environment]::GetEnvironmentVariable("AGENTPROOF_APP_IMAGE", "Process")
Push-Location -LiteralPath $repoRoot
try {
    Assert-NoDemoEnvironmentConflicts
    if (-not $AcknowledgeSyntheticFixtureReview) {
        throw "Only after a real maintainer reviews the exact fixture, 10 source cases, and checksum may -AcknowledgeSyntheticFixtureReview be passed. Automation must not attest this Human Gate; it is not Judge-human calibration."
    }
    Assert-OpaqueFixtureReviewerActorId $FixtureReviewerActorId

    $codeSha = Get-CleanHeadSha
    $appImage = "agentproof-app:git-$codeSha"
    $env:AGENTPROOF_CODE_SHA = $codeSha
    $env:AGENTPROOF_IMAGE_DIGEST = "sha256:{0}" -f (('0' * 64) -join '')
    $env:AGENTPROOF_APP_IMAGE = $appImage

    $demoConfig = docker compose @composeArgs config --format json | ConvertFrom-Json
    if ($LASTEXITCODE -ne 0) {
        throw "docker compose config failed"
    }
    if ([string]$demoConfig.name -cne "agentproof") {
        throw "The Demo Compose model resolved to an unexpected project name."
    }
    Assert-LocalDemoDataPlane $demoConfig
    docker compose @composeArgs build api demo-http-target
    if ($LASTEXITCODE -ne 0) {
        throw "docker compose build failed"
    }

    $actualImageId = (
        docker image inspect --format '{{.Id}}' $appImage |
            Out-String
    ).Trim().ToLowerInvariant()
    if ($LASTEXITCODE -ne 0 -or $actualImageId -notmatch '^sha256:[0-9a-f]{64}$') {
        throw "The clean API build did not resolve to a canonical Docker image ID."
    }

    $env:AGENTPROOF_IMAGE_DIGEST = $actualImageId
    docker compose @composeArgs up --no-build -d --wait
    if ($LASTEXITCODE -ne 0) {
        throw "docker compose up failed"
    }
    foreach ($service in @("migrate", "api", "worker-control", "worker-runner", "scheduler")) {
        $containerId = (docker compose @composeArgs ps --all -q $service | Out-String).Trim()
        if ($LASTEXITCODE -ne 0 -or [string]::IsNullOrWhiteSpace($containerId)) {
            throw "The running $service container could not be resolved."
        }
        $containerInfo = docker inspect $containerId | ConvertFrom-Json
        if ($LASTEXITCODE -ne 0) {
            throw "The running $service container could not be inspected."
        }
        if (([string]$containerInfo[0].Config.Image) -cne $appImage) {
            throw "Service $service does not use the clean-SHA shared image reference."
        }
        if (([string]$containerInfo[0].Image).ToLowerInvariant() -cne $actualImageId) {
            throw "Service $service does not use the inspected shared application image ID."
        }
        $containerEnvironment = @($containerInfo[0].Config.Env)
        if (-not ($containerEnvironment -ccontains "AGENTPROOF_CODE_SHA=$codeSha")) {
            throw "Service $service is not bound to the clean Git SHA."
        }
        if (-not ($containerEnvironment -ccontains "AGENTPROOF_IMAGE_DIGEST=$actualImageId")) {
            throw "Service $service is not bound to the shared Docker image ID."
        }
    }
    foreach ($service in @("postgres", "gateway")) {
        $expectedBaseImage = [string]$demoConfig.services.$service.image
        if ($expectedBaseImage -notmatch '@sha256:[0-9a-f]{64}$') {
            throw "Service $service is not configured with an immutable image digest."
        }
        $expectedBaseImageId = (
            docker image inspect --format '{{.Id}}' $expectedBaseImage |
                Out-String
        ).Trim().ToLowerInvariant()
        if ($LASTEXITCODE -ne 0 -or $expectedBaseImageId -notmatch '^sha256:[0-9a-f]{64}$') {
            throw "The digest-pinned $service image could not be inspected."
        }
        $containerId = (docker compose @composeArgs ps -q $service | Out-String).Trim()
        if ($LASTEXITCODE -ne 0 -or [string]::IsNullOrWhiteSpace($containerId)) {
            throw "The running $service container could not be resolved."
        }
        $containerInfo = docker inspect $containerId | ConvertFrom-Json
        if ($LASTEXITCODE -ne 0) {
            throw "The running $service container could not be inspected."
        }
        if (([string]$containerInfo[0].Config.Image) -cne $expectedBaseImage) {
            throw "Service $service does not use its digest-pinned image reference."
        }
        if (([string]$containerInfo[0].Image).ToLowerInvariant() -cne $expectedBaseImageId) {
            throw "Service $service does not use the inspected digest-pinned image ID."
        }
    }

    $generationId = [Guid]::NewGuid().ToString("N")
    Write-Host "Synthetic evidence generation ID: $generationId"
    docker compose @composeArgs run --rm --no-deps `
        -e "AGENTPROOF_CODE_SHA=$codeSha" `
        -e "AGENTPROOF_IMAGE_DIGEST=$actualImageId" `
        api python -m agentproof.day7_demo `
        --acknowledge-synthetic-fixture-review `
        --fixture-reviewer-actor-id $FixtureReviewerActorId `
        --generation-id $generationId `
        --repetitions 4 `
        --output-root /data/artifacts/public/day7-demo
    if ($LASTEXITCODE -ne 0) {
        throw "AgentProof synthetic demonstration failed"
    }

    $sample = Invoke-WebRequest `
        -UseBasicParsing `
        -TimeoutSec 30 `
        -Uri "http://127.0.0.1:8000/sample-report"
    $sampleState = (@($sample.Headers["X-AgentProof-Sample-Report"])[0] | Out-String).Trim()
    $contentSecurityPolicy = (@($sample.Headers["Content-Security-Policy"]) -join ",")
    if ($sample.StatusCode -ne 200 -or $sampleState -cne "available") {
        throw "The local sample report endpoint did not return a verified available report."
    }
    if (
        -not $contentSecurityPolicy.Contains("default-src 'none'") -or
        -not $contentSecurityPolicy.Contains("frame-ancestors 'none'")
    ) {
        throw "The available sample report is missing the required restrictive Content-Security-Policy."
    }

    Write-Host "Synthetic demo complete: http://127.0.0.1:8000/sample-report"
    Write-Host "Evidence is stored immutably by generation ID and manifest checksum under the Compose Artifact volume at public/day7-demo."
} finally {
    if ($null -eq $previousCodeSha) {
        Remove-Item Env:AGENTPROOF_CODE_SHA -ErrorAction SilentlyContinue
    } else {
        $env:AGENTPROOF_CODE_SHA = $previousCodeSha
    }
    if ($null -eq $previousImageId) {
        Remove-Item Env:AGENTPROOF_IMAGE_DIGEST -ErrorAction SilentlyContinue
    } else {
        $env:AGENTPROOF_IMAGE_DIGEST = $previousImageId
    }
    if ($null -eq $previousAppImage) {
        Remove-Item Env:AGENTPROOF_APP_IMAGE -ErrorAction SilentlyContinue
    } else {
        $env:AGENTPROOF_APP_IMAGE = $previousAppImage
    }
    Pop-Location
}
