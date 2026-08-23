[CmdletBinding()]
param(
    [Parameter(Mandatory = $true)]
    [string]$EnvFile,
    [switch]$GenerateSampleReport,
    [switch]$AcknowledgeSyntheticFixtureReview,
    [string]$FixtureReviewerActorId,
    [Parameter(Mandatory = $true)]
    [PSCredential]$BasicAuthCredential
)

$ErrorActionPreference = "Stop"

function Assert-LastExitCode([string]$Operation) {
    if ($LASTEXITCODE -ne 0) {
        throw "$Operation failed with exit code $LASTEXITCODE"
    }
}

function Get-CleanHeadSha {
    $worktreeStatus = (git status --porcelain=v1 --untracked-files=all | Out-String)
    Assert-LastExitCode "inspecting the Git worktree"
    if (-not [string]::IsNullOrWhiteSpace($worktreeStatus)) {
        throw "Refusing a public revision-bound build from a dirty or untracked Git worktree."
    }

    $headSha = (git rev-parse --verify HEAD 2>$null | Out-String).Trim().ToLowerInvariant()
    if ($LASTEXITCODE -ne 0 -or $headSha -notmatch '^[0-9a-f]{40}$') {
        throw "A clean 40-character Git HEAD is required for a public build."
    }
    return $headSha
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
            "Refusing public deployment because process-level variables would override " +
            "the private env file: $($conflicts -join ', '). Unset them and retry; " +
            "no values were read or printed."
        )
    }
}

function Get-CanonicalPublicHost([string]$HostValue) {
    if ([string]::IsNullOrWhiteSpace($HostValue) -or $HostValue -cne $HostValue.Trim()) {
        throw "The public host must be a non-empty canonical host without surrounding whitespace."
    }
    try {
        $canonical = ([Globalization.IdnMapping]::new().GetAscii($HostValue)).ToLowerInvariant()
    } catch {
        throw "The public host is not valid IDNA."
    }
    if (
        $canonical.Length -gt 253 -or
        $canonical -notmatch '^[a-z0-9.-]+$' -or
        $canonical.StartsWith('.') -or
        $canonical.EndsWith('.') -or
        $canonical.Contains('..')
    ) {
        throw "The public host is not a canonical DNS host or IPv4 address."
    }
    foreach ($label in $canonical.Split('.')) {
        if ($label.Length -gt 63 -or $label -notmatch '^[a-z0-9](?:[a-z0-9-]*[a-z0-9])?$') {
            throw "The public host contains an invalid DNS label."
        }
    }
    return $canonical
}

function Assert-PublicOriginMatchesGatewayHost(
    [string]$PublicBaseUrl,
    [string]$GatewayPublicHost
) {
    $publicUri = $null
    if (-not [Uri]::TryCreate($PublicBaseUrl, [UriKind]::Absolute, [ref]$publicUri)) {
        throw "PUBLIC_BASE_URL must be an absolute URL."
    }
    $baseHost = Get-CanonicalPublicHost $publicUri.IdnHost
    $gatewayHost = Get-CanonicalPublicHost $GatewayPublicHost
    $canonicalOrigin = "https://$baseHost"
    if (
        $publicUri.Scheme -cne "https" -or
        -not [string]::IsNullOrEmpty($publicUri.UserInfo) -or
        -not $publicUri.IsDefaultPort -or
        $publicUri.AbsolutePath -cne "/" -or
        -not [string]::IsNullOrEmpty($publicUri.Query) -or
        -not [string]::IsNullOrEmpty($publicUri.Fragment) -or
        ($PublicBaseUrl -cne $canonicalOrigin -and $PublicBaseUrl -cne "$canonicalOrigin/") -or
        $GatewayPublicHost -cne $gatewayHost -or
        $baseHost -cne $gatewayHost
    ) {
        throw "PUBLIC_BASE_URL and gateway PUBLIC_HOST must be the same canonical HTTPS origin without credentials, port, path, query, or fragment."
    }
    return $canonicalOrigin
}

function Assert-MinimumComposeVersion {
    $versionText = (docker compose version --short | Out-String).Trim()
    Assert-LastExitCode "reading Docker Compose version"
    if ($versionText -notmatch '^v?(\d+)\.(\d+)\.(\d+)') {
        throw "Could not parse Docker Compose version: $versionText"
    }
    $detected = [Version]::new(
        [int]$Matches[1],
        [int]$Matches[2],
        [int]$Matches[3]
    )
    $minimum = [Version]::new(2, 24, 4)
    if ($detected -lt $minimum) {
        throw "Docker Compose 2.24.4 or newer is required by the public overlay."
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

function Assert-AvailableSampleReport([object]$Response) {
    $state = (@($Response.Headers["X-AgentProof-Sample-Report"])[0] | Out-String).Trim()
    $csp = (@($Response.Headers["Content-Security-Policy"]) -join ",")
    if ($Response.StatusCode -ne 200 -or $state -cne "available") {
        throw "The public endpoint did not return a verified available sample report."
    }
    if (-not $csp.Contains("default-src 'none'") -or -not $csp.Contains("frame-ancestors 'none'")) {
        throw "The public sample report is missing the required restrictive Content-Security-Policy."
    }
}

function Assert-NoRepositoryPlaceholders([object]$ComposeModel) {
    $values = @(
        $ComposeModel.services.api.environment.DATABASE_URL,
        $ComposeModel.services.api.environment.SHARE_SIGNING_KEY,
        $ComposeModel.services.postgres.environment.POSTGRES_PASSWORD,
        $ComposeModel.services.gateway.environment.DEMO_BASIC_AUTH_HASH
    )
    if (
        @($values | Where-Object {
            [string]::IsNullOrWhiteSpace([string]$_) -or
            ([string]$_).IndexOf(
                "REPLACE_",
                [StringComparison]::OrdinalIgnoreCase
            ) -ge 0
        }).Count -ne 0
    ) {
        throw "The public env file still contains a missing or repository placeholder credential."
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

function Assert-PublicDataPlane([object]$ComposeModel) {
    $appServices = @("migrate", "api", "worker-control", "worker-runner", "scheduler")
    $databaseUrl = [string]$ComposeModel.services.api.environment.DATABASE_URL
    $postgresEnvironment = $ComposeModel.services.postgres.environment
    $postgresDatabase = [string]$postgresEnvironment.POSTGRES_DB
    $postgresUser = [string]$postgresEnvironment.POSTGRES_USER
    $postgresPassword = [string]$postgresEnvironment.POSTGRES_PASSWORD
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
        throw "Every public application service DATABASE_URL must point only to the Compose postgres service."
    }
    if (
        [string]::IsNullOrWhiteSpace($databaseUrl) -or
        $databaseUri.Scheme -cne "postgresql+psycopg" -or
        $databaseUri.Host -cne "postgres" -or
        $databasePort -ne 5432 -or
        $databaseName -cne $postgresDatabase -or
        $databaseName.Contains('/') -or
        $databaseUser -cne $postgresUser -or
        $databasePassword -cne $postgresPassword -or
        $postgresDatabase -cne "agentproof" -or
        $postgresUser -cne "agentproof" -or
        [string]::IsNullOrEmpty($postgresPassword) -or
        -not [string]::IsNullOrEmpty($databaseUri.Query) -or
        -not [string]::IsNullOrEmpty($databaseUri.Fragment)
    ) {
        throw "Every public application service DATABASE_URL must point only to the Compose postgres service."
    }

    $artifactVolumeProperty = $ComposeModel.volumes.PSObject.Properties |
        Where-Object { $_.Name -ceq "artifact-data" } |
        Select-Object -First 1
    $postgresVolumeProperty = $ComposeModel.volumes.PSObject.Properties |
        Where-Object { $_.Name -ceq "postgres-data" } |
        Select-Object -First 1
    if (
        $null -eq $artifactVolumeProperty -or
        [string]$artifactVolumeProperty.Value.name -cne "agentproof-public_artifact-data" -or
        $null -eq $postgresVolumeProperty -or
        [string]$postgresVolumeProperty.Value.name -cne "agentproof-public_postgres-data"
    ) {
        throw "The public deployment must use the project-scoped Compose named data volumes."
    }

    foreach ($service in $appServices) {
        $serviceModel = $ComposeModel.services.$service
        $serviceNetworks = @($serviceModel.networks.PSObject.Properties.Name)
        $artifactMounts = @(
            $serviceModel.volumes | Where-Object {
                [string]$_.target -ceq "/data/artifacts"
            }
        )
        if (
            [string]$serviceModel.environment.DATABASE_URL -cne $databaseUrl -or
            [string]$serviceModel.environment.ARTIFACT_ROOT -cne "/data/artifacts" -or
            -not ($serviceNetworks -ccontains "data") -or
            $artifactMounts.Count -ne 1 -or
            [string]$artifactMounts[0].type -cne "volume" -or
            [string]$artifactMounts[0].source -cne "artifact-data" -or
            $artifactMounts[0].read_only -eq $true
        ) {
            throw "Public service $service must use only the Compose postgres database and the writable project Artifact named volume."
        }
    }

    $postgresMounts = @(
        $ComposeModel.services.postgres.volumes | Where-Object {
            [string]$_.target -ceq "/var/lib/postgresql/data"
        }
    )
    $postgresNetworks = @(
        $ComposeModel.services.postgres.networks.PSObject.Properties.Name
    )
    if (
        $postgresMounts.Count -ne 1 -or
        [string]$postgresMounts[0].type -cne "volume" -or
        [string]$postgresMounts[0].source -cne "postgres-data" -or
        ($postgresNetworks -join ",") -cne "data"
    ) {
        throw "The public PostgreSQL service must use its project named volume on the internal data network."
    }
}

function Assert-PublicRoleIsolation([object]$ComposeModel) {
    $appServices = @("migrate", "api", "worker-control", "worker-runner", "scheduler")
    foreach ($service in $appServices) {
        $environmentNames = @(
            $ComposeModel.services.$service.environment.PSObject.Properties.Name
        )
        if (
            $service -cne "api" -and
            ($environmentNames -ccontains "SHARE_SIGNING_KEY")
        ) {
            throw "SHARE_SIGNING_KEY must be available only to the public API service."
        }
        if (
            $service -cne "worker-control" -and
            @($environmentNames | Where-Object {
                $_ -in @(
                    "CASEGEN_PROVIDER",
                    "CASEGEN_MODEL",
                    "JUDGE_PROVIDER",
                    "JUDGE_MODEL",
                    "OPENAI_API_KEY"
                )
            }).Count -ne 0
        ) {
            throw "CaseGen/Judge provider configuration must be available only to worker-control."
        }
        if (@($environmentNames | Where-Object {
            $_.StartsWith("AGENTPROOF_TARGET_SECRET_", [StringComparison]::Ordinal)
        }).Count -ne 0) {
            throw "The read-only public synthetic deployment must not receive a Target secret."
        }
    }

    $apiEnvironmentNames = @(
        $ComposeModel.services.api.environment.PSObject.Properties.Name
    )
    $controlEnvironmentNames = @(
        $ComposeModel.services.'worker-control'.environment.PSObject.Properties.Name
    )
    if (-not ($apiEnvironmentNames -ccontains "SHARE_SIGNING_KEY")) {
        throw "The public API is missing its isolated SHARE_SIGNING_KEY."
    }
    foreach ($requiredProviderField in @(
        "CASEGEN_PROVIDER",
        "CASEGEN_MODEL",
        "JUDGE_PROVIDER",
        "JUDGE_MODEL"
    )) {
        if (-not ($controlEnvironmentNames -ccontains $requiredProviderField)) {
            throw "The public Control Worker is missing $requiredProviderField."
        }
    }
    if (
        $controlEnvironmentNames -ccontains "OPENAI_API_KEY" -or
        [string]$ComposeModel.services.'worker-control'.environment.CASEGEN_PROVIDER -cne "template" -or
        [string]$ComposeModel.services.'worker-control'.environment.JUDGE_PROVIDER -cne "template"
    ) {
        throw "The public synthetic Control Worker must use template providers without an API key."
    }

    $controlNetworks = @(
        $ComposeModel.services.'worker-control'.networks.PSObject.Properties.Name |
            Sort-Object
    )
    $runnerNetworks = @(
        $ComposeModel.services.'worker-runner'.networks.PSObject.Properties.Name |
            Sort-Object
    )
    $gatewayNetworks = @(
        $ComposeModel.services.gateway.networks.PSObject.Properties.Name |
            Sort-Object
    )
    if (($controlNetworks -join ",") -cne "data") {
        throw "The public Control Worker must be restricted to the internal data network."
    }
    if (($runnerNetworks -join ",") -cne "data,demo-target") {
        throw "The public Runner must be restricted to internal data and Demo networks."
    }
    if (($gatewayNetworks -join ",") -cne "control,gateway-egress") {
        throw "The public Gateway must use only control and its dedicated egress network."
    }
    foreach ($network in @("control", "data", "demo-target")) {
        if ($ComposeModel.networks.$network.internal -ne $true) {
            throw "Public network $network must remain internal."
        }
    }
}

function Assert-AgentProofReady(
    [object]$Response,
    [string]$ExpectedCodeSha,
    [string]$ExpectedImageId
) {
    if ($Response.StatusCode -ne 200) {
        throw "The authenticated AgentProof readiness endpoint did not return HTTP 200."
    }
    try {
        $payload = $Response.Content | ConvertFrom-Json
    } catch {
        throw "The authenticated readiness endpoint did not return AgentProof JSON."
    }
    if (
        [string]$payload.status -cne "ready" -or
        [string]$payload.code_sha -cne $ExpectedCodeSha -or
        [string]$payload.image_digest -cne $ExpectedImageId
    ) {
        throw "The authenticated endpoint did not match this AgentProof code/image release."
    }
}

function Assert-AnonymousBasicAuthChallenge([string]$Uri) {
    $lastTransportError = $null
    for ($attempt = 1; $attempt -le 12; $attempt++) {
        $response = $null
        $statusCode = $null
        try {
            $response = Invoke-WebRequest `
                -UseBasicParsing `
                -TimeoutSec 30 `
                -MaximumRedirection 0 `
                -Uri $Uri
            $statusCode = [int]$response.StatusCode
        } catch {
            $response = $_.Exception.Response
            if ($null -ne $response) {
                $statusCode = [int]$response.StatusCode
            } else {
                $lastTransportError = $_.Exception.Message
            }
        }

        if ($statusCode -eq 401) {
            return
        }
        if ($null -ne $statusCode) {
            throw "The public endpoint did not require Basic Auth; anonymous status was $statusCode instead of 401."
        }
        if ($attempt -lt 12) {
            Start-Sleep -Seconds 5
        }
    }
    throw "The public Basic Auth boundary could not be reached: $lastTransportError"
}

$repoRoot = [System.IO.Path]::GetFullPath((Join-Path -Path $PSScriptRoot -ChildPath ".."))
$resolvedEnvFile = [System.IO.Path]::GetFullPath($EnvFile)
if (-not (Test-Path -LiteralPath $resolvedEnvFile -PathType Leaf)) {
    throw "Public deployment env file does not exist: $resolvedEnvFile"
}
if ($GenerateSampleReport -and -not $AcknowledgeSyntheticFixtureReview) {
    throw "Generating the bundled sample requires a real maintainer to review the exact fixture, 10 source cases, and checksum before passing -AcknowledgeSyntheticFixtureReview. Automation must not attest this Human Gate; it is not Judge-human calibration."
}
if ($GenerateSampleReport) {
    Assert-OpaqueFixtureReviewerActorId $FixtureReviewerActorId
}
$previousCodeSha = [Environment]::GetEnvironmentVariable("AGENTPROOF_CODE_SHA", "Process")
$previousImageId = [Environment]::GetEnvironmentVariable("AGENTPROOF_IMAGE_DIGEST", "Process")
$previousAppImage = [Environment]::GetEnvironmentVariable("AGENTPROOF_APP_IMAGE", "Process")
$composeArgs = @(
    "-p", "agentproof-public",
    "--env-file", $resolvedEnvFile,
    "-f", (Join-Path $repoRoot "docker-compose.yml"),
    "-f", (Join-Path $repoRoot "docker-compose.public.yml")
)
$appServices = @("migrate", "api", "worker-control", "worker-runner", "scheduler")

Push-Location -LiteralPath $repoRoot
try {
    Assert-NoPublicEnvironmentConflicts
    Assert-MinimumComposeVersion
    $codeSha = Get-CleanHeadSha
    $appImage = "agentproof-app:git-$codeSha"

    # Compose resolves required runtime variables before building. This sentinel is
    # never used by a running container and is replaced by the inspected image ID.
    $env:AGENTPROOF_CODE_SHA = $codeSha
    $env:AGENTPROOF_IMAGE_DIGEST = "sha256:{0}" -f (('0' * 64) -join '')
    $env:AGENTPROOF_APP_IMAGE = $appImage
    $publicConfig = docker compose @composeArgs config --format json | ConvertFrom-Json
    Assert-LastExitCode "validating public Compose configuration"
    if ([string]$publicConfig.name -cne "agentproof-public") {
        throw "The public Compose model resolved to an unexpected project name."
    }
    Assert-NoRepositoryPlaceholders $publicConfig
    Assert-PublicDataPlane $publicConfig
    Assert-PublicRoleIsolation $publicConfig
    $publicBaseUrl = [string]$publicConfig.services.api.environment.PUBLIC_BASE_URL
    $configuredHost = [string]$publicConfig.services.gateway.environment.PUBLIC_HOST
    $configuredUser = [string]$publicConfig.services.gateway.environment.DEMO_BASIC_AUTH_USER
    $validatedOrigin = Assert-PublicOriginMatchesGatewayHost $publicBaseUrl $configuredHost
    if ([string]::IsNullOrWhiteSpace($configuredUser)) {
        throw "The public gateway Basic Auth username is missing."
    }
    if ($BasicAuthCredential.UserName -cne $configuredUser) {
        throw "The supplied Basic Auth username does not match the public gateway configuration."
    }

    docker compose @composeArgs build api demo-http-target
    Assert-LastExitCode "building the shared public application image and Demo target"
    docker compose @composeArgs run --rm --no-deps gateway `
        caddy validate --config /etc/caddy/Caddyfile
    Assert-LastExitCode "validating the read-only public Gateway configuration"

    $actualImageId = (
        docker image inspect --format '{{.Id}}' $appImage |
            Out-String
    ).Trim().ToLowerInvariant()
    Assert-LastExitCode "inspecting the shared public application image"
    if ($actualImageId -notmatch '^sha256:[0-9a-f]{64}$') {
        throw "The shared public application image did not resolve to a canonical Docker image ID."
    }

    $env:AGENTPROOF_IMAGE_DIGEST = $actualImageId
    docker compose @composeArgs config --quiet
    Assert-LastExitCode "validating image-bound public Compose configuration"
    docker compose @composeArgs up --no-build -d --wait --wait-timeout 180
    if ($LASTEXITCODE -ne 0) {
        Write-SafeRuntimeRoleDiagnostics $composeArgs
        throw "The image-bound public deployment did not become ready within 180 seconds."
    }

    foreach ($service in $appServices) {
        $containerId = (docker compose @composeArgs ps --all -q $service | Out-String).Trim()
        Assert-LastExitCode "resolving the running $service container"
        if ([string]::IsNullOrWhiteSpace($containerId)) {
            throw "No container was found for public service $service."
        }
        $containerInfo = docker inspect $containerId | ConvertFrom-Json
        Assert-LastExitCode "inspecting the running $service container"
        if (([string]$containerInfo[0].Config.Image) -cne $appImage) {
            throw "Running service $service does not use the clean-SHA shared image reference."
        }
        if (([string]$containerInfo[0].Image).ToLowerInvariant() -cne $actualImageId) {
            throw "Running service $service does not use the inspected application image ID."
        }
        $containerEnvironment = @($containerInfo[0].Config.Env)
        if (-not ($containerEnvironment -ccontains "AGENTPROOF_CODE_SHA=$codeSha")) {
            throw "Running service $service is not bound to the inspected Git SHA."
        }
        if (-not ($containerEnvironment -ccontains "AGENTPROOF_IMAGE_DIGEST=$actualImageId")) {
            throw "Running service $service is not bound to its actual Docker image ID."
        }
    }
    foreach ($service in @("postgres", "gateway")) {
        $expectedBaseImage = [string]$publicConfig.services.$service.image
        if ($expectedBaseImage -notmatch '@sha256:[0-9a-f]{64}$') {
            throw "Public service $service is not configured with an immutable image digest."
        }
        $expectedBaseImageId = (
            docker image inspect --format '{{.Id}}' $expectedBaseImage |
                Out-String
        ).Trim().ToLowerInvariant()
        Assert-LastExitCode "inspecting the digest-pinned public $service image"
        if ($expectedBaseImageId -notmatch '^sha256:[0-9a-f]{64}$') {
            throw "The digest-pinned public $service image did not resolve to a canonical Docker image ID."
        }
        $containerId = (docker compose @composeArgs ps -q $service | Out-String).Trim()
        Assert-LastExitCode "resolving the running public $service container"
        if ([string]::IsNullOrWhiteSpace($containerId)) {
            throw "No container was found for public service $service."
        }
        $containerInfo = docker inspect $containerId | ConvertFrom-Json
        Assert-LastExitCode "inspecting the running public $service container"
        if (([string]$containerInfo[0].Config.Image) -cne $expectedBaseImage) {
            throw "Public service $service does not use its digest-pinned image reference."
        }
        if (([string]$containerInfo[0].Image).ToLowerInvariant() -cne $expectedBaseImageId) {
            throw "Public service $service does not use the inspected digest-pinned image ID."
        }
    }

    Assert-AnonymousBasicAuthChallenge ($validatedOrigin + "/sample-report")

    if ($GenerateSampleReport) {
        $generationId = [Guid]::NewGuid().ToString("N")
        Write-Host "Synthetic evidence generation ID: $generationId"
        docker compose @composeArgs run --rm --no-deps `
            api python -m agentproof.day7_demo `
            --acknowledge-synthetic-fixture-review `
            --fixture-reviewer-actor-id $FixtureReviewerActorId `
            --generation-id $generationId `
            --output-root /data/artifacts/public/day7-demo
        Assert-LastExitCode "generating the public synthetic sample report"
    }

    $plainPassword = $BasicAuthCredential.GetNetworkCredential().Password
    $authorizationBytes = [Text.Encoding]::UTF8.GetBytes("${configuredUser}:$plainPassword")
    try {
        $authorization = "Basic " + [Convert]::ToBase64String($authorizationBytes)
        try {
            $readyResponse = Invoke-WebRequest `
                -UseBasicParsing `
                -TimeoutSec 30 `
                -MaximumRedirection 0 `
                -Headers @{ Authorization = $authorization } `
                -Uri ($validatedOrigin + "/health/ready")
        } catch {
            Write-SafeRuntimeRoleDiagnostics $composeArgs
            throw "The authenticated AgentProof readiness verification failed."
        }
        Assert-AgentProofReady $readyResponse $codeSha $actualImageId

        if ($GenerateSampleReport) {
            $sampleResponse = Invoke-WebRequest `
                -UseBasicParsing `
                -TimeoutSec 30 `
                -MaximumRedirection 0 `
                -Headers @{ Authorization = $authorization } `
                -Uri ($validatedOrigin + "/sample-report")
            Assert-AvailableSampleReport $sampleResponse
        }
    } finally {
        [Array]::Clear($authorizationBytes, 0, $authorizationBytes.Length)
        $plainPassword = $null
        $authorization = $null
    }

    Write-Host "Public deployment verified against Git SHA $codeSha and image ID $actualImageId."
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
