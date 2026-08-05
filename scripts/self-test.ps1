[CmdletBinding()]
param()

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
        throw "A clean 40-character Git HEAD is required so the self-test evidence is revision-bound."
    }
    return $headSha
}

function Assert-ComposeArtifactVolume {
    $volumeLabelsJson = (
        docker volume inspect `
            --format '{{json .Labels}}' `
            agentproof_artifact-data 2>$null |
            Out-String
    ).Trim()
    if ($LASTEXITCODE -ne 0 -or [string]::IsNullOrWhiteSpace($volumeLabelsJson)) {
        throw "The trusted agentproof_artifact-data Compose volume is missing or has unexpected provenance. Start the local stack first."
    }
    try {
        $volumeLabels = $volumeLabelsJson | ConvertFrom-Json -ErrorAction Stop
    } catch {
        throw "The trusted agentproof_artifact-data Compose volume has unreadable provenance labels."
    }
    if (
        $volumeLabels.'com.docker.compose.project' -ne "agentproof" -or
        $volumeLabels.'com.docker.compose.volume' -ne "artifact-data"
    ) {
        throw "The trusted agentproof_artifact-data Compose volume is missing or has unexpected provenance. Start the local stack first."
    }
}

$repoRoot = [System.IO.Path]::GetFullPath((Join-Path -Path $PSScriptRoot -ChildPath ".."))
$composeArgs = @("-p", "agentproof", "-f", (Join-Path $repoRoot "docker-compose.yml"))
$previousCodeSha = [Environment]::GetEnvironmentVariable("AGENTPROOF_CODE_SHA", "Process")
$previousImageId = [Environment]::GetEnvironmentVariable("AGENTPROOF_IMAGE_DIGEST", "Process")
$previousAppImage = [Environment]::GetEnvironmentVariable("AGENTPROOF_APP_IMAGE", "Process")
Push-Location -LiteralPath $repoRoot
try {
    $codeSha = Get-CleanHeadSha
    # Never retag the release image that may back an already-running stack.
    $appImage = "agentproof-app:self-test-git-$codeSha"
    $env:AGENTPROOF_CODE_SHA = $codeSha
    $env:AGENTPROOF_IMAGE_DIGEST = "sha256:{0}" -f (('0' * 64) -join '')
    $env:AGENTPROOF_APP_IMAGE = $appImage

    docker compose @composeArgs config --quiet
    if ($LASTEXITCODE -ne 0) {
        throw "docker compose config failed"
    }
    docker compose @composeArgs build api
    if ($LASTEXITCODE -ne 0) {
        throw "docker compose API build failed"
    }
    $actualImageId = (
        docker image inspect --format '{{.Id}}' $appImage |
            Out-String
    ).Trim().ToLowerInvariant()
    if ($LASTEXITCODE -ne 0 -or $actualImageId -notmatch '^sha256:[0-9a-f]{64}$') {
        throw "The clean API build did not resolve to a canonical Docker image ID."
    }
    $env:AGENTPROOF_IMAGE_DIGEST = $actualImageId
    $generationId = "self-test-$codeSha-$($actualImageId.Substring(7))"
    Assert-ComposeArtifactVolume

    # The evaluator self-test is intentionally database- and network-independent.
    # Running it through `docker compose run` can make Compose reconcile shared
    # networks while the development stack is already live.  Execute the exact
    # image directly instead, with only the immutable-evidence volume writable.
    docker run --rm `
        --network none `
        --read-only `
        --cap-drop ALL `
        --security-opt no-new-privileges:true `
        --tmpfs /tmp:rw,noexec,nosuid,size=16m `
        --mount type=volume,src=agentproof_artifact-data,dst=/data/artifacts `
        -e "AGENTPROOF_CODE_SHA=$codeSha" `
        -e "AGENTPROOF_IMAGE_DIGEST=$actualImageId" `
        $actualImageId python -m agentproof.day7_self_test `
        --code-sha $codeSha `
        --image-digest $actualImageId `
        --generation-id $generationId `
        --output-root /data/artifacts/public/day7-self-test
    if ($LASTEXITCODE -ne 0) {
        throw "Evaluator self-test failed"
    }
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
