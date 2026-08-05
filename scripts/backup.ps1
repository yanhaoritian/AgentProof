[CmdletBinding()]
param(
    [Parameter(Mandatory = $true)]
    [string]$OutputDirectory,
    [string]$PublicEnvFile
)

$ErrorActionPreference = "Stop"

function Assert-LastExitCode([string]$Operation) {
    if ($LASTEXITCODE -ne 0) {
        throw "$Operation failed with exit code $LASTEXITCODE"
    }
}

function Get-ContainerEnvironmentValue([object]$ContainerInfo, [string]$Name) {
    $prefix = "$Name="
    $entry = @($ContainerInfo.Config.Env) |
        Where-Object { $_.StartsWith($prefix, [StringComparison]::Ordinal) } |
        Select-Object -First 1
    if ($null -eq $entry) {
        return $null
    }
    return $entry.Substring($prefix.Length)
}

function Assert-BackupDatabaseSource(
    [object]$ApiContainerInfo,
    [object]$ComposeModel
) {
    $runtimeDatabaseUrl = Get-ContainerEnvironmentValue $ApiContainerInfo "DATABASE_URL"
    $composeDatabaseUrl = [string]$ComposeModel.services.api.environment.DATABASE_URL
    $postgresEnvironment = $ComposeModel.services.postgres.environment
    $postgresDatabase = [string]$postgresEnvironment.POSTGRES_DB
    $postgresUser = [string]$postgresEnvironment.POSTGRES_USER
    $postgresPassword = [string]$postgresEnvironment.POSTGRES_PASSWORD

    if (
        [string]::IsNullOrWhiteSpace($runtimeDatabaseUrl) -or
        $runtimeDatabaseUrl -cne $composeDatabaseUrl -or
        $postgresDatabase -cne "agentproof" -or
        $postgresUser -cne "agentproof" -or
        [string]::IsNullOrEmpty($postgresPassword)
    ) {
        throw "The running API database does not match the Compose postgres/agentproof backup source."
    }

    try {
        $databaseUri = [Uri]::new($runtimeDatabaseUrl, [UriKind]::Absolute)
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
        throw "The running API database does not match the Compose postgres/agentproof backup source."
    }

    if (
        $databaseUri.Scheme -cne "postgresql+psycopg" -or
        $databaseUri.Host -cne "postgres" -or
        $databasePort -ne 5432 -or
        $databaseName -cne $postgresDatabase -or
        $databaseName.Contains('/') -or
        $databaseUser -cne $postgresUser -or
        $databasePassword -cne $postgresPassword -or
        -not [string]::IsNullOrEmpty($databaseUri.Query) -or
        -not [string]::IsNullOrEmpty($databaseUri.Fragment)
    ) {
        throw "The running API database does not match the Compose postgres/agentproof backup source."
    }
}

function Get-VerifiedBackupArtifactVolume(
    [object]$ApiContainerInfo,
    [object]$ComposeModel
) {
    $runtimeArtifactRoot = Get-ContainerEnvironmentValue $ApiContainerInfo "ARTIFACT_ROOT"
    $composeArtifactRoot = [string]$ComposeModel.services.api.environment.ARTIFACT_ROOT
    if (
        $runtimeArtifactRoot -cne "/data/artifacts" -or
        $composeArtifactRoot -cne "/data/artifacts"
    ) {
        throw "The running API Artifact root does not match the Compose backup source."
    }

    $composeMounts = @(
        $ComposeModel.services.api.volumes | Where-Object {
            [string]$_.type -ceq "volume" -and
            [string]$_.target -ceq "/data/artifacts"
        }
    )
    if ($composeMounts.Count -ne 1) {
        throw "The Compose API must have exactly one Artifact volume at /data/artifacts."
    }
    $composeVolumeKey = [string]$composeMounts[0].source
    $composeVolumeProperty = $ComposeModel.volumes.PSObject.Properties |
        Where-Object { $_.Name -ceq $composeVolumeKey } |
        Select-Object -First 1
    $expectedVolume = [string]$composeVolumeProperty.Value.name

    $runtimeMounts = @(
        $ApiContainerInfo.Mounts | Where-Object {
            $_.Type -ceq "volume" -and
            $_.Destination -ceq "/data/artifacts"
        }
    )
    if ($runtimeMounts.Count -ne 1) {
        throw "The running API must have exactly one Artifact volume at /data/artifacts."
    }
    $artifactVolume = [string]$runtimeMounts[0].Name
    if (
        [string]::IsNullOrWhiteSpace($expectedVolume) -or
        $artifactVolume -cne $expectedVolume -or
        $artifactVolume -notmatch '^[A-Za-z0-9][A-Za-z0-9_.-]+$'
    ) {
        throw "The running API Artifact volume does not match the Compose backup source."
    }
    return $artifactVolume
}

function Assert-SchedulerRunningAfterRestore(
    [object[]]$ComposeArgs,
    [string]$ExpectedContainerId
) {
    $consecutiveReadyObservations = 0
    for ($attempt = 1; $attempt -le 6; $attempt++) {
        $runningContainerId = (
            docker compose @ComposeArgs ps --status running -q scheduler |
                Out-String
        ).Trim()
        Assert-LastExitCode "checking restored retention scheduler"

        $stateReady = $false
        if ($runningContainerId -ceq $ExpectedContainerId) {
            $schedulerInfo = docker inspect $ExpectedContainerId | ConvertFrom-Json
            Assert-LastExitCode "inspecting restored retention scheduler"
            $state = $schedulerInfo[0].State
            $healthProperty = $state.PSObject.Properties["Health"]
            $healthReady = (
                $null -eq $healthProperty -or
                [string]$healthProperty.Value.Status -ceq "healthy"
            )
            $stateReady = (
                $state.Running -eq $true -and
                $state.Restarting -ne $true -and
                [string]$state.Status -ceq "running" -and
                $healthReady
            )
        }

        if ($stateReady) {
            $consecutiveReadyObservations += 1
            if ($consecutiveReadyObservations -ge 3) {
                return
            }
        } else {
            $consecutiveReadyObservations = 0
        }
        if ($attempt -lt 6) {
            Start-Sleep -Seconds 1
        }
    }
    throw "the retention scheduler did not remain running/healthy after restart"
}

function Assert-NoPublicEnvironmentConflicts {
    $publicInputs = @(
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
        "COMPOSE_ENV_FILES"
    )
    $conflicts = @(
        $publicInputs | Where-Object {
            $null -ne [Environment]::GetEnvironmentVariable($_, "Process")
        }
    )
    if ($conflicts.Count -ne 0) {
        throw (
            "Refusing public backup because process-level variables would override " +
            "the private env file: $($conflicts -join ', '). Unset them and retry; " +
            "no values were read or printed."
        )
    }
}

$resolvedPublicEnvFile = $null
if (-not [string]::IsNullOrWhiteSpace($PublicEnvFile)) {
    $resolvedPublicEnvFile = [System.IO.Path]::GetFullPath($PublicEnvFile)
    if (-not (Test-Path -LiteralPath $resolvedPublicEnvFile -PathType Leaf)) {
        throw "Public deployment env file does not exist: $resolvedPublicEnvFile"
    }
}
$previousCodeSha = [Environment]::GetEnvironmentVariable("AGENTPROOF_CODE_SHA", "Process")
$previousImageId = [Environment]::GetEnvironmentVariable("AGENTPROOF_IMAGE_DIGEST", "Process")
$previousAppImage = [Environment]::GetEnvironmentVariable("AGENTPROOF_APP_IMAGE", "Process")
$repoRoot = [System.IO.Path]::GetFullPath((Join-Path -Path $PSScriptRoot -ChildPath ".."))
Push-Location -LiteralPath $repoRoot
try {
    $composeArgs = @(
        "-p", "agentproof",
        "-f", (Join-Path $repoRoot "docker-compose.yml")
    )
    $expectedPublicApiContainer = $null
    if ($null -ne $resolvedPublicEnvFile) {
        Assert-NoPublicEnvironmentConflicts
        $publicApiContainers = @(
            docker ps --no-trunc `
                --filter "label=com.docker.compose.project=agentproof-public" `
                --filter "label=com.docker.compose.service=api" `
                --filter "status=running" `
                --format '{{.ID}}' |
                Where-Object { -not [string]::IsNullOrWhiteSpace($_) }
        )
        Assert-LastExitCode "discovering the running public API container"
        if ($publicApiContainers.Count -ne 1) {
            throw "Public backup requires exactly one running agentproof-public API container."
        }
        $expectedPublicApiContainer = $publicApiContainers[0].Trim()
        $publicApiInfo = docker inspect $expectedPublicApiContainer | ConvertFrom-Json
        Assert-LastExitCode "inspecting public runtime provenance"
        $publicImageId = ([string]$publicApiInfo[0].Image).Trim().ToLowerInvariant()
        $publicAppImage = ([string]$publicApiInfo[0].Config.Image).Trim()
        $publicDeclaredImageId = Get-ContainerEnvironmentValue $publicApiInfo[0] "AGENTPROOF_IMAGE_DIGEST"
        $publicCodeSha = Get-ContainerEnvironmentValue $publicApiInfo[0] "AGENTPROOF_CODE_SHA"
        if (
            $publicImageId -notmatch '^sha256:[0-9a-f]{64}$' -or
            $publicDeclaredImageId -cne $publicImageId -or
            $publicCodeSha -notmatch '^[0-9a-f]{40}$' -or
            $publicAppImage -cne "agentproof-app:git-$publicCodeSha"
        ) {
            throw "The running public API container has unverified code or image provenance."
        }
        $env:AGENTPROOF_CODE_SHA = $publicCodeSha
        $env:AGENTPROOF_IMAGE_DIGEST = $publicImageId
        $env:AGENTPROOF_APP_IMAGE = $publicAppImage
        $composeArgs = @(
            "-p", "agentproof-public",
            "--env-file", $resolvedPublicEnvFile,
            "-f", (Join-Path $repoRoot "docker-compose.yml"),
            "-f", (Join-Path $repoRoot "docker-compose.public.yml")
        )
        docker compose @composeArgs config --quiet
        Assert-LastExitCode "validating public backup Compose context"
        $publicComposeModel = docker compose @composeArgs config --format json | ConvertFrom-Json
        Assert-LastExitCode "inspecting public backup Compose context"
        if (([string]$publicComposeModel.services.api.image) -cne $publicAppImage) {
            throw "The public backup Compose context does not match the running shared image reference."
        }
        foreach ($service in @("migrate", "api", "worker-control", "worker-runner", "scheduler")) {
            $publicContainerId = (docker compose @composeArgs ps --all -q $service | Out-String).Trim()
            Assert-LastExitCode "resolving public $service provenance"
            if ([string]::IsNullOrWhiteSpace($publicContainerId)) {
                throw "Public backup could not resolve the $service container."
            }
            $publicContainerInfo = docker inspect $publicContainerId | ConvertFrom-Json
            Assert-LastExitCode "inspecting public $service provenance"
            $publicContainerEnvironment = @($publicContainerInfo[0].Config.Env)
            if (
                ([string]$publicContainerInfo[0].Config.Image -cne $publicAppImage) -or
                ([string]$publicContainerInfo[0].Image).ToLowerInvariant() -cne $publicImageId -or
                -not ($publicContainerEnvironment -ccontains "AGENTPROOF_CODE_SHA=$publicCodeSha") -or
                -not ($publicContainerEnvironment -ccontains "AGENTPROOF_IMAGE_DIGEST=$publicImageId")
            ) {
                throw "Public $service provenance does not match the shared application image."
            }
        }
    }

    $backupComposeModel = docker compose @composeArgs config --format json | ConvertFrom-Json
    Assert-LastExitCode "inspecting backup Compose source"
    $expectedComposeProject = if ($null -eq $resolvedPublicEnvFile) {
        "agentproof"
    } else {
        "agentproof-public"
    }
    if ([string]$backupComposeModel.name -cne $expectedComposeProject) {
        throw "The backup Compose model resolved to an unexpected project name."
    }

    $apiContainer = (docker compose @composeArgs ps -q api | Out-String).Trim()
    Assert-LastExitCode "resolving the running API backup source"
    if ([string]::IsNullOrWhiteSpace($apiContainer)) {
        throw "The API container is not running; start the Compose stack before backup."
    }
    if ($null -ne $expectedPublicApiContainer -and $apiContainer -cne $expectedPublicApiContainer) {
        throw "The public Compose context resolved a different API container than provenance discovery."
    }
    $containerInfo = docker inspect $apiContainer | ConvertFrom-Json
    Assert-LastExitCode "inspecting the running API backup source"
    Assert-BackupDatabaseSource $containerInfo[0] $backupComposeModel
    $artifactVolume = Get-VerifiedBackupArtifactVolume $containerInfo[0] $backupComposeModel

    $outputRoot = [System.IO.Path]::GetFullPath($OutputDirectory)
    [System.IO.Directory]::CreateDirectory($outputRoot) | Out-Null
    $stamp = [DateTimeOffset]::UtcNow.ToString("yyyyMMddTHHmmssZ")
    $backupDirectory = Join-Path $outputRoot "agentproof-backup-$stamp"
    if (Test-Path -LiteralPath $backupDirectory) {
        throw "Refusing to overwrite existing backup directory: $backupDirectory"
    }
    [System.IO.Directory]::CreateDirectory($backupDirectory) | Out-Null

    $containerDump = "/tmp/agentproof-$([Guid]::NewGuid().ToString('N')).dump"
    $schedulerContainer = (docker compose @composeArgs ps --status running -q scheduler | Out-String).Trim()
    Assert-LastExitCode "checking retention scheduler state"
    $schedulerWasRunning = -not [string]::IsNullOrWhiteSpace($schedulerContainer)

    $backupError = $null
    $schedulerRestoreError = $null
    try {
        if ($schedulerWasRunning) {
            docker compose @composeArgs stop scheduler | Out-Null
            Assert-LastExitCode "stopping retention scheduler"
        }

        docker compose @composeArgs exec -T postgres pg_dump `
            -U agentproof -d agentproof --format=custom --file=$containerDump
        Assert-LastExitCode "PostgreSQL dump"

        $databaseDump = Join-Path $backupDirectory "database.dump"
        docker compose @composeArgs cp "postgres:$containerDump" $databaseDump | Out-Null
        Assert-LastExitCode "copying PostgreSQL dump"

        $artifactArchive = Join-Path $backupDirectory "artifacts.tar.gz"
        docker run --rm `
            --volume "${artifactVolume}:/source:ro" `
            --volume "${backupDirectory}:/backup" `
            alpine:3.22 `
            tar -C /source -czf /backup/artifacts.tar.gz .
        Assert-LastExitCode "artifact archive"

        $runningImageId = ([string]$containerInfo[0].Image).Trim().ToLowerInvariant()
        $runningImageReference = ([string]$containerInfo[0].Config.Image).Trim()
        if ($runningImageId -notmatch '^sha256:[0-9a-f]{64}$') {
            throw "The running API container did not expose a canonical image ID."
        }
        $runningCodeSha = Get-ContainerEnvironmentValue $containerInfo[0] "AGENTPROOF_CODE_SHA"
        if ($runningCodeSha -notmatch '^[0-9a-fA-F]{40}$') {
            $runningCodeSha = $null
        } else {
            $runningCodeSha = $runningCodeSha.ToLowerInvariant()
        }
        $declaredImageId = Get-ContainerEnvironmentValue $containerInfo[0] "AGENTPROOF_IMAGE_DIGEST"
        $imageBindingVerified = (
            -not [string]::IsNullOrWhiteSpace($declaredImageId) -and
            $declaredImageId.ToLowerInvariant() -ceq $runningImageId
        )
        $manifest = [ordered]@{
            schema_version = "agentproof.backup.v1"
            created_at = [DateTimeOffset]::UtcNow.ToString("o")
            database_file = "database.dump"
            database_sha256 = (Get-FileHash -LiteralPath $databaseDump -Algorithm SHA256).Hash.ToLowerInvariant()
            artifact_file = "artifacts.tar.gz"
            artifact_sha256 = (Get-FileHash -LiteralPath $artifactArchive -Algorithm SHA256).Hash.ToLowerInvariant()
            source_artifact_volume = $artifactVolume
            git_head = $runningCodeSha
            running_image_id = $runningImageId
            running_image_reference = $runningImageReference
            declared_image_id = $declaredImageId
            image_binding_verified = $imageBindingVerified
            consistency = "pg_dump snapshot; immutable artifact archive; retention scheduler paused"
        }
        $manifestPath = Join-Path $backupDirectory "manifest.json"
        $manifest | ConvertTo-Json -Depth 4 | Set-Content -LiteralPath $manifestPath -Encoding utf8
    } catch {
        $backupError = $_
    } finally {
        docker compose @composeArgs exec -T postgres rm -f -- $containerDump 2>$null | Out-Null
        if ($schedulerWasRunning) {
            docker compose @composeArgs start scheduler | Out-Null
            if ($LASTEXITCODE -ne 0) {
                $schedulerRestoreError = "restoring retention scheduler failed with exit code $LASTEXITCODE"
            } else {
                try {
                    Assert-SchedulerRunningAfterRestore $composeArgs $schedulerContainer
                } catch {
                    $schedulerRestoreError = "restoring retention scheduler failed: $($_.Exception.Message)"
                }
            }
        }
    }

    if ($null -ne $backupError) {
        if ($null -ne $schedulerRestoreError) {
            throw "Backup failed: $($backupError.Exception.Message); additionally, $schedulerRestoreError"
        }
        throw $backupError
    }
    if ($null -ne $schedulerRestoreError) {
        throw $schedulerRestoreError
    }
    Write-Host "Backup created: $backupDirectory"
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
