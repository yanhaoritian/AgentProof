[CmdletBinding()]
param(
    [string]$TargetEndpoint,
    [switch]$AllowPrivateHttp
)

$ErrorActionPreference = "Stop"

function Assert-LastExitCode([string]$Operation) {
    if ($LASTEXITCODE -ne 0) {
        throw "$Operation failed with exit code $LASTEXITCODE"
    }
}

function Assert-MinimumComposeVersion {
    $versionText = (docker compose version --short | Out-String).Trim()
    Assert-LastExitCode "reading Docker Compose version"
    if ($versionText -notmatch '^v?(\d+)\.(\d+)\.(\d+)') {
        throw "Could not parse Docker Compose version."
    }
    $detected = [Version]::new(
        [int]$Matches[1],
        [int]$Matches[2],
        [int]$Matches[3]
    )
    if ($detected -lt [Version]::new(2, 24, 4)) {
        throw "Docker Compose 2.24.4 or newer is required."
    }
}

function Write-SafeRuntimeRoleDiagnostics([string[]]$composeArgs) {
    $probe = @'
import urllib.error
import urllib.request
try:
    response = urllib.request.urlopen(
        "http://127.0.0.1:8000/health/ready",
        timeout=3,
    )
except urllib.error.HTTPError as error:
    response = error
print(response.read().decode("utf-8"))
'@
    $payloadText = (
        docker compose @composeArgs exec -T api python -c $probe 2>$null |
            Out-String
    ).Trim()
    if ($LASTEXITCODE -ne 0 -or [string]::IsNullOrWhiteSpace($payloadText)) {
        Write-Warning "AgentProof readiness diagnostics are not reachable."
        return
    }
    try {
        $payload = $payloadText | ConvertFrom-Json -ErrorAction Stop
    } catch {
        Write-Warning "AgentProof readiness diagnostics were not valid JSON."
        return
    }

    $allowedStates = @(
        "READY", "MISSING", "STALE", "INCOMPATIBLE", "MALFORMED", "MIXED"
    )
    $databaseState = [string]$payload.database.status
    if ($databaseState -notin @("READY", "UNAVAILABLE")) {
        $databaseState = "UNKNOWN"
    }
    $runtimeState = [string]$payload.runtime.status
    if ($runtimeState -notin $allowedStates) {
        $runtimeState = "UNKNOWN"
    }
    Write-Warning "AgentProof readiness: database=$databaseState; runtime=$runtimeState."

    foreach ($role in @("worker-control", "worker-runner", "scheduler")) {
        $roleProperty = @(
            $payload.runtime.roles.PSObject.Properties |
                Where-Object { $_.Name -ceq $role }
        ) | Select-Object -First 1
        if ($null -eq $roleProperty) {
            Write-Warning "Required role ${role}: MISSING."
            continue
        }
        $roleState = [string]$roleProperty.Value.status
        if ($roleState -notin $allowedStates) {
            $roleState = "UNKNOWN"
        }
        if ($role -ceq "worker-control") {
            $casegenState = if (
                $roleProperty.Value.capabilities.casegen_provider -eq $true
            ) { "available" } else { "unavailable" }
            $judgeState = if (
                $roleProperty.Value.capabilities.judge_provider -eq $true
            ) { "available" } else { "unavailable" }
            Write-Warning (
                "Required role worker-control: $roleState; " +
                "CaseGen=$casegenState; Judge=$judgeState."
            )
        } else {
            Write-Warning "Required role ${role}: $roleState."
        }
    }
}

function Assert-NoLocalEnvironmentConflicts {
    $inputs = @(
        "DATABASE_URL",
        "ARTIFACT_ROOT",
        "PUBLIC_BASE_URL",
        "AGENTPROOF_GATEWAY_PORT",
        "AGENTPROOF_DEMO_HTTP_TARGET_URL",
        "AGENTPROOF_E2E",
        "AGENTPROOF_E2E_BASE_URL",
        "ALLOWED_TARGET_HOSTS",
        "ALLOWED_TARGET_PORTS",
        "ALLOWED_HTTP_TARGET_HOSTS",
        "ALLOWED_PRIVATE_TARGET_HOSTS",
        "ALLOW_HTTP_TARGETS",
        "CASEGEN_PROVIDER",
        "CASEGEN_MODEL",
        "JUDGE_PROVIDER",
        "JUDGE_MODEL",
        "CONTROL_EVALUATOR_MODE",
        "CONTROL_EVALUATOR_MODEL",
        "CONTROL_EVALUATOR_BASE_URL",
        "OPENAI_BASE_URL",
        "OPENAI_API_KEY",
        "SHARE_SIGNING_KEY",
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
            "Refusing local startup because process-level data-plane, evaluator, " +
            "Target-policy, Secret, E2E, or Compose variables are set: " +
            "$($conflicts -join ', '). Unset their names and retry; no values were used or printed."
        )
    }

    $targetSecretPresent = @(
        [Environment]::GetEnvironmentVariables("Process").Keys |
            Where-Object {
                [string]$_ -match '^AGENTPROOF_TARGET_SECRET_[A-Z0-9_]+$'
            }
    ).Count -ne 0
    if ($targetSecretPresent) {
        throw "Refusing local startup while a Target Secret environment variable is present; no value was used or printed."
    }
}

function Get-EffectiveIpAddress([Net.IPAddress]$Address) {
    if (
        $Address.AddressFamily -eq [Net.Sockets.AddressFamily]::InterNetworkV6 -and
        $Address.IsIPv4MappedToIPv6
    ) {
        return $Address.MapToIPv4()
    }
    return $Address
}

function Test-PrivateTargetAddress([Net.IPAddress]$Address) {
    $effective = Get-EffectiveIpAddress $Address
    $bytes = $effective.GetAddressBytes()
    if ($effective.AddressFamily -eq [Net.Sockets.AddressFamily]::InterNetwork) {
        return (
            $bytes[0] -eq 10 -or
            ($bytes[0] -eq 172 -and $bytes[1] -ge 16 -and $bytes[1] -le 31) -or
            ($bytes[0] -eq 192 -and $bytes[1] -eq 168)
        )
    }
    return (($bytes[0] -band 0xfe) -eq 0xfc)
}

function Test-ForbiddenTargetAddress([Net.IPAddress]$Address) {
    $effective = Get-EffectiveIpAddress $Address
    $text = $effective.ToString().ToLowerInvariant()
    if (
        $text -in @(
            "169.254.169.254",
            "169.254.170.2",
            "100.100.100.200",
            "fd00:ec2::254"
        ) -or
        [Net.IPAddress]::IsLoopback($effective)
    ) {
        return $true
    }

    $bytes = $effective.GetAddressBytes()
    if ($effective.AddressFamily -eq [Net.Sockets.AddressFamily]::InterNetwork) {
        return (
            $bytes[0] -eq 0 -or
            $bytes[0] -eq 127 -or
            ($bytes[0] -eq 100 -and $bytes[1] -ge 64 -and $bytes[1] -le 127) -or
            ($bytes[0] -eq 169 -and $bytes[1] -eq 254) -or
            ($bytes[0] -eq 192 -and $bytes[1] -eq 0 -and $bytes[2] -in @(0, 2)) -or
            ($bytes[0] -eq 198 -and $bytes[1] -in @(18, 19)) -or
            ($bytes[0] -eq 198 -and $bytes[1] -eq 51 -and $bytes[2] -eq 100) -or
            ($bytes[0] -eq 203 -and $bytes[1] -eq 0 -and $bytes[2] -eq 113) -or
            $bytes[0] -ge 224
        )
    }
    return (
        $effective.Equals([Net.IPAddress]::IPv6None) -or
        $effective.Equals([Net.IPAddress]::IPv6Loopback) -or
        $effective.IsIPv6LinkLocal -or
        $effective.IsIPv6Multicast -or
        ($bytes[0] -eq 0x20 -and $bytes[1] -eq 0x01 -and $bytes[2] -eq 0x0d -and $bytes[3] -eq 0xb8)
    )
}

function Get-CanonicalTargetHost([Uri]$Uri) {
    try {
        $idnHost = $Uri.IdnHost
        $canonicalHost = ([string]$idnHost).TrimEnd([char]'.').ToLowerInvariant()
    } catch {
        throw "Target Endpoint host is not valid IDNA."
    }
    if (
        [string]::IsNullOrWhiteSpace($canonicalHost) -or
        $canonicalHost.Length -gt 253 -or
        $canonicalHost.Contains('%') -or
        $canonicalHost.Contains('\')
    ) {
        throw "Target Endpoint host is invalid."
    }

    $literal = $null
    if ([Net.IPAddress]::TryParse($canonicalHost, [ref]$literal)) {
        return $canonicalHost
    }
    if ($canonicalHost -notmatch '^[a-z0-9.-]+$' -or $canonicalHost.Contains('..')) {
        throw "Target Endpoint host is invalid."
    }
    foreach ($label in $canonicalHost.Split('.')) {
        if (
            $label.Length -lt 1 -or
            $label.Length -gt 63 -or
            $label -notmatch '^[a-z0-9](?:[a-z0-9-]*[a-z0-9])?$'
        ) {
            throw "Target Endpoint host contains an invalid DNS label."
        }
    }
    if (
        $canonicalHost -in @("metadata", "metadata.google.internal", "instance-data", "metadata.azure.internal") -or
        $canonicalHost.EndsWith(".metadata.google.internal") -or
        $canonicalHost.EndsWith(".metadata.azure.internal")
    ) {
        throw "Target Endpoint host is a metadata service."
    }
    return $canonicalHost
}

function Get-TargetEndpointPolicy([string]$Value, [bool]$PrivateHttpAcknowledged) {
    if ([string]::IsNullOrWhiteSpace($Value) -or $Value -cne $Value.Trim()) {
        throw "TargetEndpoint must be one absolute HTTP or HTTPS URL without surrounding whitespace."
    }
    if ($Value -match '[\x00-\x20\\]' -or $Value.Contains('?') -or $Value.Contains('#')) {
        throw "TargetEndpoint cannot contain whitespace, a backslash, query, or fragment."
    }

    $uri = $null
    if (-not [Uri]::TryCreate($Value, [UriKind]::Absolute, [ref]$uri)) {
        throw "TargetEndpoint must be an absolute URL."
    }
    $scheme = $uri.Scheme.ToLowerInvariant()
    if ($scheme -notin @("https", "http")) {
        throw "TargetEndpoint must use HTTP or HTTPS."
    }
    if (-not [string]::IsNullOrEmpty($uri.UserInfo)) {
        throw "TargetEndpoint cannot contain user info."
    }

    $authorityMatch = [regex]::Match(
        $Value,
        '^(?i:https?)://(?<authority>[^/?#]+)(?:/.*)?$'
    )
    if (-not $authorityMatch.Success) {
        throw "TargetEndpoint authority is invalid."
    }
    $authority = $authorityMatch.Groups["authority"].Value
    if ($authority.Contains('@')) {
        throw "TargetEndpoint cannot contain user info."
    }
    if ($authority.StartsWith('[')) {
        $portMatch = [regex]::Match($authority, '^\[[^\]]+\](?::(?<port>.*))?$')
    } else {
        $portMatch = [regex]::Match($authority, '^[^:]+(?::(?<port>.*))?$')
    }
    if (-not $portMatch.Success) {
        throw "TargetEndpoint host or port is invalid."
    }
    $rawPort = $portMatch.Groups["port"]
    if ($rawPort.Success -and ($rawPort.Value -notmatch '^\d+$')) {
        throw "TargetEndpoint port must be an integer from 1 through 65535."
    }
    try {
        $port = $uri.Port
    } catch {
        throw "TargetEndpoint port must be an integer from 1 through 65535."
    }
    if ($port -lt 1 -or $port -gt 65535) {
        throw "TargetEndpoint port must be an integer from 1 through 65535."
    }

    $canonicalHost = Get-CanonicalTargetHost $uri
    $literal = $null
    $isLiteral = [Net.IPAddress]::TryParse($canonicalHost, [ref]$literal)
    if ($isLiteral) {
        if (Test-ForbiddenTargetAddress $literal) {
            throw "TargetEndpoint uses a forbidden loopback, metadata, link-local, reserved, or multicast address."
        }
        if (Test-PrivateTargetAddress $literal) {
            throw "Private Target endpoints must use a named service identity, not an IP literal."
        }
        $isPrivate = $false
    } elseif ($canonicalHost -ceq "host.docker.internal") {
        # Docker Desktop resolves this maintained name inside the Runner even
        # when the Windows host resolver cannot.  The runtime SSRF validator
        # still requires every container-side answer to be RFC1918/ULA and
        # rejects loopback, Metadata, public, mixed, or rebinding answers.
        $isPrivate = $true
    } else {
        try {
            $addresses = @([Net.Dns]::GetHostAddresses($canonicalHost))
        } catch {
            throw "TargetEndpoint DNS resolution failed; no policy file was changed."
        }
        if ($addresses.Count -eq 0) {
            throw "TargetEndpoint DNS returned no addresses; no policy file was changed."
        }
        if (@($addresses | Where-Object { Test-ForbiddenTargetAddress $_ }).Count -ne 0) {
            throw "TargetEndpoint DNS returned a forbidden address."
        }
        $privateCount = @(
            $addresses | Where-Object { Test-PrivateTargetAddress $_ }
        ).Count
        if ($privateCount -ne 0 -and $privateCount -ne $addresses.Count) {
            throw "TargetEndpoint DNS mixes private and non-private addresses."
        }
        $isPrivate = $privateCount -eq $addresses.Count
    }

    if (($scheme -eq "http" -or $isPrivate) -and -not $PrivateHttpAcknowledged) {
        throw "HTTP or named private Targets require the explicit -AllowPrivateHttp acknowledgement."
    }
    return [pscustomobject]@{
        Host = $canonicalHost
        Port = $port
        IsHttp = $scheme -eq "http"
        IsPrivate = $isPrivate
    }
}

function Add-UniqueValue([Collections.Generic.List[string]]$Values, [string]$Value) {
    if (-not $Values.Contains($Value)) {
        $null = $Values.Add($Value)
    }
}

function Set-LocalPolicyEnv(
    [string]$Path,
    [object]$EndpointPolicy
) {
    $hosts = [Collections.Generic.List[string]]::new()
    $httpHosts = [Collections.Generic.List[string]]::new()
    $privateHosts = [Collections.Generic.List[string]]::new()
    $ports = [Collections.Generic.List[string]]::new()
    foreach ($value in @("demo-agent", "paperpilot-test", "demo-http-target")) {
        Add-UniqueValue $hosts $value
    }
    foreach ($value in @("443", "8081")) {
        Add-UniqueValue $ports $value
    }
    Add-UniqueValue $httpHosts "demo-http-target"
    Add-UniqueValue $privateHosts "demo-http-target"

    if ($null -ne $EndpointPolicy) {
        Add-UniqueValue $hosts ([string]$EndpointPolicy.Host)
        Add-UniqueValue $ports ([string]$EndpointPolicy.Port)
        if ($EndpointPolicy.IsHttp) {
            Add-UniqueValue $httpHosts ([string]$EndpointPolicy.Host)
        }
        if ($EndpointPolicy.IsPrivate) {
            Add-UniqueValue $privateHosts ([string]$EndpointPolicy.Host)
        }
    }

    $policyLines = @(
        "# Generated by scripts/local-up.ps1. Non-secret local policy only.",
        "APP_ENV=development",
        "CASEGEN_PROVIDER=template",
        "JUDGE_PROVIDER=template",
        "CONTROL_EVALUATOR_MODE=template",
        "ALLOWED_TARGET_HOSTS=$($hosts -join ',')",
        "ALLOWED_TARGET_PORTS=$($ports -join ',')",
        "ALLOWED_HTTP_TARGET_HOSTS=$($httpHosts -join ',')",
        "ALLOWED_PRIVATE_TARGET_HOSTS=$($privateHosts -join ',')",
        "ALLOW_HTTP_TARGETS=false"
    )
    $temporaryPath = "$Path.tmp-$PID"
    try {
        [IO.File]::WriteAllLines(
            $temporaryPath,
            $policyLines,
            [Text.UTF8Encoding]::new($false)
        )
        Move-Item -LiteralPath $temporaryPath -Destination $Path -Force
    } finally {
        Remove-Item -LiteralPath $temporaryPath -Force -ErrorAction SilentlyContinue
    }
}

function Assert-LocalComposeModel(
    [object]$ComposeModel,
    [string]$ExpectedAppImage,
    [object]$EndpointPolicy
) {
    if ([string]$ComposeModel.name -cne "agentproof") {
        throw "Local Compose resolved to an unexpected project name."
    }
    if (
        [string]$ComposeModel.services.api.environment.DATABASE_URL -cne
            "postgresql+psycopg://agentproof:agentproof@postgres:5432/agentproof" -or
        [string]$ComposeModel.services.api.environment.ARTIFACT_ROOT -cne "/data/artifacts"
    ) {
        throw "Local Compose must use only its pinned PostgreSQL service and Artifact volume."
    }
    if (
        [string]$ComposeModel.services.'demo-http-target'.image -cne $ExpectedAppImage -or
        $null -ne $ComposeModel.services.'demo-http-target'.build
    ) {
        throw "The bundled Target must reuse the one shared local application image."
    }
    $apiTargetPolicy = $null
    foreach ($service in @("api", "worker-runner")) {
        $environment = $ComposeModel.services.$service.environment
        if (
            [string]$environment.ALLOW_HTTP_TARGETS -cne "false" -or
            [string]$environment.APP_ENV -cne "development"
        ) {
            throw "Local Target policy did not resolve to narrow development-only exceptions."
        }
        if ($null -ne $EndpointPolicy) {
            $hosts = @(([string]$environment.ALLOWED_TARGET_HOSTS).Split(','))
            $ports = @(([string]$environment.ALLOWED_TARGET_PORTS).Split(','))
            if (
                -not ($hosts -ccontains [string]$EndpointPolicy.Host) -or
                -not ($ports -ccontains [string]$EndpointPolicy.Port)
            ) {
                throw "Local Target Host/Port policy does not contain the requested endpoint."
            }
        }
        $resolvedPolicy = @(
            [string]$environment.ALLOWED_TARGET_HOSTS,
            [string]$environment.ALLOWED_TARGET_PORTS,
            [string]$environment.ALLOWED_HTTP_TARGET_HOSTS,
            [string]$environment.ALLOWED_PRIVATE_TARGET_HOSTS,
            [string]$environment.ALLOW_HTTP_TARGETS
        ) -join "|"
        if ($null -eq $apiTargetPolicy) {
            $apiTargetPolicy = $resolvedPolicy
        } elseif ($resolvedPolicy -cne $apiTargetPolicy) {
            throw "API and Runner resolved different Target policies."
        }
        if (
            $null -ne $environment.OPENAI_API_KEY -or
            $null -ne $environment.JUDGE_PROVIDER -or
            $null -ne $environment.CASEGEN_PROVIDER
        ) {
            throw "API and Runner must not receive provider credentials or privileged provider selectors."
        }
    }
    if (
        [string]$ComposeModel.services.'worker-control'.environment.CASEGEN_PROVIDER -cne "template" -or
        [string]$ComposeModel.services.'worker-control'.environment.JUDGE_PROVIDER -cne "template" -or
        -not [string]::IsNullOrEmpty(
            [string]$ComposeModel.services.'worker-control'.environment.OPENAI_API_KEY
        )
    ) {
        throw "Local startup must use the credential-free template evaluator."
    }

    foreach ($volume in @("artifact-data", "postgres-data")) {
        $property = $ComposeModel.volumes.PSObject.Properties |
            Where-Object { $_.Name -ceq $volume } |
            Select-Object -First 1
        if (
            $null -eq $property -or
            [string]$property.Value.name -cne "agentproof_$volume"
        ) {
            throw "Local startup must use project-scoped named data volumes."
        }
    }
}

function Assert-RunningSharedImage(
    [string[]]$ComposeArgs,
    [string]$ExpectedImage,
    [string]$ExpectedImageId,
    [string]$ExpectedCodeSha
) {
    foreach ($service in @("api", "worker-control", "worker-runner", "scheduler", "demo-http-target")) {
        $containerId = (
            docker compose @ComposeArgs ps --quiet $service | Out-String
        ).Trim()
        Assert-LastExitCode "resolving local service $service"
        if ([string]::IsNullOrWhiteSpace($containerId)) {
            throw "Local service $service is not running."
        }
        $containerInfo = docker inspect $containerId | ConvertFrom-Json
        Assert-LastExitCode "inspecting local service $service"
        if (
            [string]$containerInfo[0].Config.Image -cne $ExpectedImage -or
            [string]$containerInfo[0].Image.ToLowerInvariant() -cne $ExpectedImageId
        ) {
            throw "Local service $service is not using the one inspected application image."
        }
        if ($service -cne "demo-http-target") {
            $containerEnvironment = @($containerInfo[0].Config.Env)
            if (
                -not ($containerEnvironment -ccontains "AGENTPROOF_CODE_SHA=$ExpectedCodeSha") -or
                -not ($containerEnvironment -ccontains "AGENTPROOF_IMAGE_DIGEST=$ExpectedImageId")
            ) {
                throw "Local service $service is not bound to this application image provenance."
            }
        }
    }
}

$repoRoot = [IO.Path]::GetFullPath((Join-Path $PSScriptRoot ".."))
$baseCompose = Join-Path $repoRoot "docker-compose.yml"
$localOverlay = Join-Path $repoRoot "ops/local-up.override.yml"
$policyEnv = Join-Path $repoRoot ".env.agentproof-local-policy"
$previousCodeSha = [Environment]::GetEnvironmentVariable("AGENTPROOF_CODE_SHA", "Process")
$previousImageId = [Environment]::GetEnvironmentVariable("AGENTPROOF_IMAGE_DIGEST", "Process")
$previousAppImage = [Environment]::GetEnvironmentVariable("AGENTPROOF_APP_IMAGE", "Process")
$composeArgs = @(
    "-p", "agentproof",
    "--env-file", $policyEnv,
    "-f", $baseCompose,
    "-f", $localOverlay
)

Push-Location -LiteralPath $repoRoot
try {
    Assert-NoLocalEnvironmentConflicts
    if ($AllowPrivateHttp -and [string]::IsNullOrWhiteSpace($TargetEndpoint)) {
        throw "-AllowPrivateHttp requires -TargetEndpoint."
    }
    $endpointPolicy = if ([string]::IsNullOrWhiteSpace($TargetEndpoint)) {
        $null
    } else {
        Get-TargetEndpointPolicy $TargetEndpoint $AllowPrivateHttp.IsPresent
    }

    if ($null -eq (Get-Command docker -ErrorAction SilentlyContinue)) {
        throw "Docker Desktop is not available. Install or start it, then retry."
    }
    Assert-MinimumComposeVersion
    git check-ignore --quiet -- $policyEnv
    if ($LASTEXITCODE -ne 0) {
        throw "The generated local policy path is not ignored by Git; refusing to write it."
    }
    Set-LocalPolicyEnv $policyEnv $endpointPolicy

    $appImage = "agentproof-app:local"
    $codeSha = "local-working-tree"
    $env:AGENTPROOF_APP_IMAGE = $appImage
    $env:AGENTPROOF_CODE_SHA = $codeSha
    $env:AGENTPROOF_IMAGE_DIGEST = "sha256:{0}" -f ('0' * 64)

    $configText = docker compose @composeArgs config --format json | Out-String
    Assert-LastExitCode "validating local Compose configuration"
    try {
        $composeModel = $configText | ConvertFrom-Json
    } catch {
        throw "Local Compose did not return valid configuration JSON."
    }
    Assert-LocalComposeModel $composeModel $appImage $endpointPolicy

    # All Python roles and the bundled synthetic Target use this one image.
    docker compose @composeArgs build api
    Assert-LastExitCode "building the shared local application image"
    $actualImageId = (
        docker image inspect --format '{{.Id}}' $appImage | Out-String
    ).Trim().ToLowerInvariant()
    Assert-LastExitCode "inspecting the shared local application image"
    if ($actualImageId -notmatch '^sha256:[0-9a-f]{64}$') {
        throw "The local application image did not resolve to a canonical Docker image ID."
    }
    $env:AGENTPROOF_IMAGE_DIGEST = $actualImageId
    docker compose @composeArgs config --quiet
    Assert-LastExitCode "validating image-bound local Compose configuration"

    docker compose @composeArgs up --no-build --detach --wait --wait-timeout 120 --force-recreate postgres demo-http-target
    Assert-LastExitCode "starting the local data plane and bundled Target"
    docker compose @composeArgs run --rm --no-deps migrate
    Assert-LastExitCode "applying the local Alembic migration"
    docker compose @composeArgs up --no-build --detach --wait --wait-timeout 120 --force-recreate --no-deps api worker-control worker-runner scheduler gateway
    if ($LASTEXITCODE -ne 0) {
        Write-SafeRuntimeRoleDiagnostics $composeArgs
        throw "Starting the recreated local AgentProof services did not become ready within 120 seconds."
    }

    Assert-RunningSharedImage $composeArgs $appImage $actualImageId $codeSha
    try {
        $readyResponse = Invoke-WebRequest `
            -UseBasicParsing `
            -TimeoutSec 30 `
            -MaximumRedirection 0 `
            -Uri "http://127.0.0.1:8000/health/ready"
    } catch {
        Write-SafeRuntimeRoleDiagnostics $composeArgs
        throw "Local AgentProof readiness verification failed."
    }
    if ($readyResponse.StatusCode -ne 200) {
        throw "Local readiness did not return HTTP 200."
    }
    try {
        $ready = $readyResponse.Content | ConvertFrom-Json
    } catch {
        throw "Local readiness did not return AgentProof JSON."
    }
    if (
        [string]$ready.status -cne "ready" -or
        [string]$ready.code_sha -cne $codeSha -or
        [string]$ready.image_digest -cne $actualImageId
    ) {
        throw "Local readiness does not match the inspected application image."
    }

    Write-Host "AgentProof 已就绪：http://127.0.0.1:8000/ui/test-my-agent"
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
