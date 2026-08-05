[CmdletBinding()]
param(
    [Parameter(Mandatory = $true)]
    [string]$BackupDirectory,
    [Parameter(Mandatory = $true)]
    [string]$TargetDatabase,
    [Parameter(Mandatory = $true)]
    [string]$TargetArtifactVolume,
    [Parameter(Mandatory = $true)]
    [string]$Confirmation,
    [switch]$TrustLocalBackup
)

$ErrorActionPreference = "Stop"

function Assert-LastExitCode([string]$Operation) {
    if ($LASTEXITCODE -ne 0) {
        throw "$Operation failed with exit code $LASTEXITCODE"
    }
}

if ($Confirmation -ne "RESTORE_TO_NEW_TARGETS") {
    throw "Confirmation must be exactly RESTORE_TO_NEW_TARGETS."
}
if (-not $TrustLocalBackup) {
    throw "Pass -TrustLocalBackup only for an ACL-protected backup created by AgentProof. Checksums detect corruption, not an attacker who can replace both files and manifest."
}
if ($TargetDatabase -notmatch '^agentproof_restore_[a-z0-9_]{1,40}$') {
    throw "TargetDatabase must be a new name matching agentproof_restore_[a-z0-9_]{1,40}."
}
if ($TargetArtifactVolume -notmatch '^agentproof_restore_[A-Za-z0-9_.-]{1,80}$') {
    throw "TargetArtifactVolume must be a new name beginning with agentproof_restore_."
}

$resolvedBackup = [System.IO.Path]::GetFullPath($BackupDirectory)
$repoRoot = [System.IO.Path]::GetFullPath((Join-Path $PSScriptRoot ".."))
$composeArgs = @("-p", "agentproof", "-f", (Join-Path $repoRoot "docker-compose.yml"))
Push-Location -LiteralPath $repoRoot
try {
$manifestPath = Join-Path $resolvedBackup "manifest.json"
$databaseDump = Join-Path $resolvedBackup "database.dump"
$artifactArchive = Join-Path $resolvedBackup "artifacts.tar.gz"
foreach ($required in @($manifestPath, $databaseDump, $artifactArchive)) {
    if (-not (Test-Path -LiteralPath $required -PathType Leaf)) {
        throw "Backup file is missing: $required"
    }
    $item = Get-Item -LiteralPath $required -Force
    if (($item.Attributes -band [System.IO.FileAttributes]::ReparsePoint) -ne 0) {
        throw "Backup files must not be symbolic links or reparse points: $required"
    }
}
$backupItem = Get-Item -LiteralPath $resolvedBackup -Force
if (($backupItem.Attributes -band [System.IO.FileAttributes]::ReparsePoint) -ne 0) {
    throw "Backup directory must not be a symbolic link or reparse point."
}

$manifest = Get-Content -LiteralPath $manifestPath -Raw -Encoding utf8 | ConvertFrom-Json
if ($manifest.schema_version -ne "agentproof.backup.v1") {
    throw "Unsupported backup manifest schema."
}
$databaseHash = (Get-FileHash -LiteralPath $databaseDump -Algorithm SHA256).Hash.ToLowerInvariant()
$artifactHash = (Get-FileHash -LiteralPath $artifactArchive -Algorithm SHA256).Hash.ToLowerInvariant()
if ($databaseHash -ne $manifest.database_sha256 -or $artifactHash -ne $manifest.artifact_sha256) {
    throw "Backup checksum verification failed; nothing was restored."
}

docker run --rm `
    --volume "${resolvedBackup}:/backup:ro" `
    --volume "${PSScriptRoot}:/scripts:ro" `
    alpine:3.22 `
    sh /scripts/validate-artifact-archive.sh /backup/artifacts.tar.gz
Assert-LastExitCode "validating artifact archive structure"

$tocLines = @(
    docker run --rm `
        --volume "${resolvedBackup}:/backup:ro" `
        postgres:16.9-alpine@sha256:7c688148e5e156d0e86df7ba8ae5a05a2386aaec1e2ad8e6d11bdf10504b1fb7 `
        pg_restore --list /backup/database.dump
)
Assert-LastExitCode "validating PostgreSQL archive structure"
$safeTocPattern = '^\d+;\s+\d+\s+\d+\s+(?:TABLE DATA|FK CONSTRAINT|FUNCTION|TABLE|CONSTRAINT|INDEX|TRIGGER)\s+public\s+[A-Za-z_][A-Za-z0-9_]*(?:\(\))?(?:\s+[A-Za-z_][A-Za-z0-9_]*)*\s+agentproof$'
$unexpectedTocEntries = @(
    $tocLines | Where-Object {
        $line = $_.Trim()
        $line -and -not $line.StartsWith(';') -and $line -notmatch $safeTocPattern
    }
)
if ($unexpectedTocEntries.Count -gt 0) {
    throw "PostgreSQL archive contains an unsupported object type, schema, owner, or identifier; nothing was restored."
}

$databaseExists = (
    docker compose @composeArgs exec -T postgres psql -U agentproof -d postgres -tAc `
        "SELECT 1 FROM pg_database WHERE datname = '$TargetDatabase'" |
        Out-String
).Trim()
Assert-LastExitCode "checking target database"
if ($databaseExists -eq "1") {
    throw "Refusing to overwrite existing database $TargetDatabase."
}

$existingVolumes = @(
    docker volume ls --quiet --format "{{.Name}}" |
        Where-Object { $_ -ceq $TargetArtifactVolume }
)
Assert-LastExitCode "checking target artifact volume"
if ($existingVolumes.Count -eq 0) {
    docker volume create $TargetArtifactVolume | Out-Null
    Assert-LastExitCode "creating target artifact volume"
}
$existingArtifact = (
    docker run --rm --volume "${TargetArtifactVolume}:/restore" alpine:3.22 `
        sh -c 'find /restore -mindepth 1 -print -quit' |
        Out-String
).Trim()
Assert-LastExitCode "checking target artifact volume"
if (-not [string]::IsNullOrWhiteSpace($existingArtifact)) {
    throw "Refusing to overwrite non-empty artifact volume $TargetArtifactVolume."
}

$containerDump = "/tmp/agentproof-restore-$([Guid]::NewGuid().ToString('N')).dump"
try {
    docker compose @composeArgs cp $databaseDump "postgres:$containerDump" | Out-Null
    Assert-LastExitCode "copying restore dump"
    docker compose @composeArgs exec -T postgres createdb -U agentproof $TargetDatabase
    Assert-LastExitCode "creating target database"
    docker compose @composeArgs exec -T postgres pg_restore `
        -U agentproof -d $TargetDatabase --exit-on-error --single-transaction `
        --no-owner --no-privileges --no-comments --no-security-labels `
        --no-publications --no-subscriptions $containerDump
    Assert-LastExitCode "restoring PostgreSQL dump"

    docker run --rm `
        --volume "${TargetArtifactVolume}:/restore" `
        --volume "${resolvedBackup}:/backup:ro" `
        alpine:3.22 `
        tar -C /restore -xzf /backup/artifacts.tar.gz
    Assert-LastExitCode "restoring artifact archive"
} finally {
    docker compose @composeArgs exec -T postgres rm -f -- $containerDump 2>$null | Out-Null
}

Write-Host "Restore completed into new targets only."
Write-Host "Database: $TargetDatabase"
Write-Host "Artifact volume: $TargetArtifactVolume"
Write-Host "Validate them before changing any deployment configuration."
} finally {
    Pop-Location
}
