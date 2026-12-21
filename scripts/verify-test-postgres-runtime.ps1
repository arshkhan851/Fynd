param(
    [Parameter(Mandatory = $true)]
    [ValidatePattern('^[A-Za-z0-9][A-Za-z0-9_-]*$')]
    [string]$ComposeProject,
    [string]$ExpectedContainerId = ''
)

Set-StrictMode -Version Latest
. (Join-Path $PSScriptRoot 'bounded-process.ps1')

function ConvertTo-NativeArgument {
    param([Parameter(Mandatory = $true)][string]$Value)

    '"' + $Value.Replace('"', '\"') + '"'
}

function ConvertTo-SafeRuntimeDiagnostic {
    param([AllowNull()][string]$Text)

    if ([string]::IsNullOrEmpty($Text)) {
        return ''
    }
    $safe = $Text -replace '(?i)postgres(?:ql)?(?:\+[^:/\s]+)?://[^\s"'']+', 'postgresql://<redacted>'
    $safe = $safe -replace '(?i)\b(password|passwd|pwd|token|secret|api[_-]?key|credential)\b\s*[:=]\s*(?:"[^"]*"|''[^'']*''|\S+)', '$1=<redacted>'
    $safe = ($safe -replace '(?i)\bDATABASE_URL\s*[:=]\s*\S+', 'DATABASE_URL=<redacted>').Trim()
    if ($safe.Length -gt 500) {
        $safe = $safe.Substring(0, 500)
    }
    return $safe
}

function Invoke-DockerReadOnly {
    param(
        [Parameter(Mandatory = $true)][string[]]$ArgumentList,
        [Parameter(Mandatory = $true)][string]$Operation
    )

    $startInfo = [System.Diagnostics.ProcessStartInfo]::new()
    $startInfo.FileName = 'docker'
    $startInfo.Arguments = (($ArgumentList | ForEach-Object { ConvertTo-NativeArgument $_ }) -join ' ')
    $startInfo.UseShellExecute = $false
    $startInfo.CreateNoWindow = $true
    $startInfo.RedirectStandardOutput = $true
    $startInfo.RedirectStandardError = $true

    $process = [System.Diagnostics.Process]::new()
    $process.StartInfo = $startInfo
    try {
        if (-not $process.Start()) {
            throw "Could not start Docker CLI for $Operation."
        }
        $stdoutTask = $process.StandardOutput.ReadToEndAsync()
        $stderrTask = $process.StandardError.ReadToEndAsync()
        Wait-FyndChildProcess -Process $process -StdoutTask $stdoutTask -StderrTask $stderrTask -TimeoutSeconds 30
        $stdout = $stdoutTask.GetAwaiter().GetResult()
        $stderr = $stderrTask.GetAwaiter().GetResult()
        if ($process.ExitCode -ne 0) {
            $safeStderr = ConvertTo-SafeRuntimeDiagnostic -Text $stderr
            throw "Docker $Operation failed with exit code $($process.ExitCode). $safeStderr"
        }
        return $stdout
    }
    finally {
        $process.Dispose()
    }
}

function Get-OptionalProperty {
    param(
        [AllowNull()]$Object,
        [Parameter(Mandatory = $true)][string]$Name
    )

    if ($null -eq $Object) {
        return $null
    }
    $property = $Object.PSObject.Properties[$Name]
    if ($null -eq $property) {
        return $null
    }
    return $property.Value
}

function Test-ContainerIdMatch {
    param(
        [Parameter(Mandatory = $true)][string]$ExpectedFullId,
        [Parameter(Mandatory = $true)][string]$ObservedId,
        [Parameter(Mandatory = $true)][AllowEmptyCollection()][string[]]$KnownFullIds
    )

    if ($ExpectedFullId -cnotmatch '^[0-9a-f]{64}$' -or $ObservedId -cnotmatch '^[0-9a-f]{12,64}$') {
        return $false
    }
    $candidates = @($KnownFullIds | Where-Object {
        $_ -cmatch '^[0-9a-f]{64}$' -and $_.StartsWith($ObservedId, [System.StringComparison]::Ordinal)
    } | Select-Object -Unique)
    return ($candidates.Count -eq 1 -and $candidates[0] -ceq $ExpectedFullId)
}

function Resolve-CanonicalPosixPath {
    param(
        [AllowNull()][string]$Path,
        [switch]$AllowBackslash
    )

    if ([string]::IsNullOrWhiteSpace($Path) -or $Path -cne $Path.Trim()) {
        throw 'POSIX path is missing or contains surrounding whitespace.'
    }
    if ($Path.IndexOf([char]0) -ge 0 -or (-not $AllowBackslash -and $Path.Contains('\'))) {
        throw 'POSIX path contains illegal characters.'
    }
    if (-not $Path.StartsWith('/')) {
        throw 'POSIX path must be absolute.'
    }
    $trimmed = $Path.TrimEnd('/')
    if ($trimmed -ceq '') {
        return '/'
    }
    $segments = @($trimmed.Substring(1) -split '/')
    if ($segments -contains '' -or $segments -contains '.' -or $segments -contains '..') {
        throw 'POSIX path must be canonical without empty, dot, or parent segments.'
    }
    return '/' + ($segments -join '/')
}

function Test-PosixPathPrefix {
    param(
        [Parameter(Mandatory = $true)][string]$Path,
        [Parameter(Mandatory = $true)][string]$Prefix
    )

    if ($Prefix -ceq '/') {
        return $Path.StartsWith('/', [System.StringComparison]::Ordinal)
    }
    return ($Path -ceq $Prefix -or $Path.StartsWith($Prefix + '/', [System.StringComparison]::Ordinal))
}

function Get-PostgresDataMountEvidence {
    param(
        [AllowNull()][string]$MountInfo,
        [string]$TargetPath = '/var/lib/postgresql/data'
    )

    if ([string]::IsNullOrWhiteSpace($MountInfo)) {
        throw 'Live mountinfo evidence is missing.'
    }

    $canonicalTarget = Resolve-CanonicalPosixPath -Path $TargetPath
    $records = @()
    foreach ($line in ($MountInfo -split '\r?\n' | Where-Object { -not [string]::IsNullOrWhiteSpace($_) })) {
        $fields = @($line.Trim() -split '\s+')
        if ($fields.Count -lt 10 -or $fields[0] -cnotmatch '^\d+$' -or $fields[1] -cnotmatch '^\d+$' -or $fields[2] -cnotmatch '^\d+:\d+$') {
            throw 'Live mountinfo contains a malformed record.'
        }

        $separators = @()
        for ($index = 6; $index -lt $fields.Count; $index++) {
            if ($fields[$index] -ceq '-') {
                $separators += $index
            }
        }
        if ($separators.Count -ne 1 -or $separators[0] + 3 -ge $fields.Count) {
            throw 'Live mountinfo contains a malformed filesystem separator or incomplete record.'
        }

        $mountRoot = $fields[3] -replace '\\040', ' ' -replace '\\011', "`t" -replace '\\012', "`n" -replace '\\134', '\'
        $canonicalMountRoot = Resolve-CanonicalPosixPath -Path $mountRoot -AllowBackslash
        $mountPath = $fields[4] -replace '\\040', ' ' -replace '\\011', "`t" -replace '\\012', "`n" -replace '\\134', '\'
        $canonicalMountPath = Resolve-CanonicalPosixPath -Path $mountPath -AllowBackslash
        $records += [pscustomobject]@{
            MountRoot = $canonicalMountRoot
            MountPath = $canonicalMountPath
            Filesystem = $fields[$separators[0] + 1]
            Source = $fields[$separators[0] + 2]
        }
    }

    $coveringMounts = @($records | Where-Object { Test-PosixPathPrefix -Path $canonicalTarget -Prefix $_.MountPath })
    if ($coveringMounts.Count -eq 0) {
        throw "Live mountinfo has no covering mount for $canonicalTarget."
    }
    $longestLength = ($coveringMounts | ForEach-Object { $_.MountPath.Length } | Measure-Object -Maximum).Maximum
    $effectiveMounts = @($coveringMounts | Where-Object { $_.MountPath.Length -eq $longestLength })
    if ($effectiveMounts.Count -ne 1) {
        throw "Live mountinfo has ambiguous mounts at $canonicalTarget."
    }
    if ($effectiveMounts[0].MountPath -cne $canonicalTarget) {
        throw "Live mountinfo has no mount exactly at $canonicalTarget."
    }
    $childPrefix = if ($canonicalTarget -ceq '/') { '/' } else { $canonicalTarget + '/' }
    $nestedMounts = @($records | Where-Object { $_.MountPath.StartsWith($childPrefix, [System.StringComparison]::Ordinal) })
    if ($nestedMounts.Count -gt 0) {
        throw "Live mountinfo contains nested mounts beneath $canonicalTarget."
    }

    return $effectiveMounts[0]
}

function Test-PostgresDataTmpfsMount {
    param(
        [AllowNull()][string]$MountInfo,
        [string]$TargetPath = '/var/lib/postgresql/data'
    )

    try {
        $evidence = Get-PostgresDataMountEvidence -MountInfo $MountInfo -TargetPath $TargetPath
        if ($evidence.Filesystem -cne 'tmpfs') {
            return [pscustomobject]@{
                Passed = $false
                Detail = "Expected tmpfs at $($evidence.MountPath); observed filesystem $($evidence.Filesystem)."
            }
        }
        if ($evidence.MountRoot -cne '/') {
            return [pscustomobject]@{
                Passed = $false
                Detail = "Expected mount root '/' at $($evidence.MountPath); observed mount root $($evidence.MountRoot)."
            }
        }
        return [pscustomobject]@{
            Passed = $true
            Detail = "mountpoint=$($evidence.MountPath); root=$($evidence.MountRoot); filesystem=$($evidence.Filesystem); source=$($evidence.Source)"
        }
    }
    catch {
        return [pscustomobject]@{ Passed = $false; Detail = $_.Exception.Message }
    }
}

function Test-LocalDockerEndpoint {
    param([AllowNull()][string]$Endpoint)

    if ([string]::IsNullOrWhiteSpace($Endpoint)) {
        return $false
    }
    if ($Endpoint -ceq 'npipe:////./pipe/docker_engine' -or $Endpoint -ceq 'npipe:////./pipe/dockerDesktopLinuxEngine') {
        return $true
    }
    if ($Endpoint -cmatch '^unix:///[^?#]+$') {
        $socketPath = $Endpoint.Substring('unix://'.Length)
        $segments = $socketPath -split '/'
        return ($socketPath.StartsWith('/') -and $segments -notcontains '..' -and $socketPath -notmatch '\\')
    }
    return $false
}

function Assert-PostgresStartupConfiguration {
    param(
        [Parameter(Mandatory = $true)]$Container,
        [AllowNull()][string]$ProcessCommand
    )

    $config = Get-OptionalProperty $Container 'Config'
    $entries = @(Get-OptionalProperty $config 'Env')
    $pgdata = @($entries | Where-Object { $_ -clike 'PGDATA=*' })
    $unexpectedPg = @($entries | Where-Object {
        $_ -match '^PG' -and $_ -cnotmatch '^(PGDATA|PG_MAJOR|PG_VERSION|PG_SHA256)='
    })
    if ($pgdata.Count -ne 1 -or $pgdata[0] -cne 'PGDATA=/var/lib/postgresql/data') {
        Write-Output '[FAIL] PostgreSQL startup configuration: container PGDATA mismatch'
        throw 'Unexpected PostgreSQL command, entrypoint, PGDATA or connection override.'
    }
    if ($unexpectedPg.Count -ne 0) {
        Write-Output '[FAIL] PostgreSQL startup configuration: unexpected PG environment override'
        throw 'Unexpected PostgreSQL command, entrypoint, PGDATA or connection override.'
    }
    if ((@(Get-OptionalProperty $config 'Entrypoint') -join '|') -cne 'docker-entrypoint.sh' -or
        (@(Get-OptionalProperty $config 'Cmd') -join '|') -cne 'postgres') {
        Write-Output '[FAIL] PostgreSQL startup configuration: entrypoint or cmd mismatch'
        throw 'Unexpected PostgreSQL command, entrypoint, PGDATA or connection override.'
    }
    if ([string]::IsNullOrWhiteSpace($ProcessCommand)) {
        Write-Output '[FAIL] PostgreSQL process command: missing'
        throw 'Running PostgreSQL process has unexpected PGDATA or command arguments.'
    }
    if ($ProcessCommand -cnotin @('postgres', '/usr/local/bin/postgres')) {
        Write-Output '[FAIL] PostgreSQL process command: mismatch'
        throw 'Running PostgreSQL process has unexpected PGDATA or command arguments.'
    }
}

function Assert-PostgresStorageConfiguration {
    param(
        [Parameter(Mandatory = $true)]$Container,
        [AllowNull()][string]$ProcessCommand,
        [AllowNull()][string]$SqlIdentity,
        [AllowNull()][string]$LiveMountInfo
    )

    Assert-PostgresStartupConfiguration -Container $Container -ProcessCommand $ProcessCommand

    if ([string]::IsNullOrWhiteSpace($SqlIdentity)) {
        Write-Output '[FAIL] PostgreSQL storage identity: missing SQL evidence'
        throw 'Actual PostgreSQL identity, data_directory or configuration paths differ from disposable target.'
    }
    if ($SqlIdentity -match '[\r\n]') {
        Write-Output '[FAIL] PostgreSQL storage identity: malformed multiline SQL evidence'
        throw 'Actual PostgreSQL identity, data_directory or configuration paths differ from disposable target.'
    }
    $parts = @($SqlIdentity -split '\|', -1)
    if ($parts.Count -ne 6) {
        Write-Output '[FAIL] PostgreSQL storage identity: malformed SQL evidence'
        throw 'Actual PostgreSQL identity, data_directory or configuration paths differ from disposable target.'
    }

    $actualDb = $parts[0]
    $actualUser = $parts[1]
    $actualDataDirectory = $parts[2]
    $actualConfigFile = $parts[3]
    $actualHbaFile = $parts[4]
    $actualIdentFile = $parts[5]

    if ($actualDb -cne 'fynd_test' -or $actualUser -cne 'fynd_test_user') {
        Write-Output '[FAIL] PostgreSQL storage identity: database or user mismatch'
        throw 'Actual PostgreSQL identity, data_directory or configuration paths differ from disposable target.'
    }
    if ($actualDataDirectory -cne '/var/lib/postgresql/data') {
        Write-Output '[FAIL] PostgreSQL effective PGDATA: SQL data_directory mismatch'
        Write-Output '[FAIL] PostgreSQL storage identity: data_directory mismatch'
        throw 'Actual PostgreSQL identity, data_directory or configuration paths differ from disposable target.'
    }
    if ($actualConfigFile -cne '/var/lib/postgresql/data/postgresql.conf' -or
        $actualHbaFile -cne '/var/lib/postgresql/data/pg_hba.conf' -or
        $actualIdentFile -cne '/var/lib/postgresql/data/pg_ident.conf') {
        Write-Output '[FAIL] PostgreSQL storage identity: configuration file path mismatch'
        throw 'Actual PostgreSQL identity, data_directory or configuration paths differ from disposable target.'
    }

    $dataMountCheck = Test-PostgresDataTmpfsMount -MountInfo $LiveMountInfo -TargetPath $actualDataDirectory
    if (-not $dataMountCheck.Passed) {
        Write-Output '[FAIL] Actual live data mount: SQL data_directory tmpfs verification failed'
        Write-Output '[FAIL] PostgreSQL storage identity: data_directory mount verification failed'
        throw 'Actual PostgreSQL identity, data_directory or configuration paths differ from disposable target.'
    }
}

function Get-RuntimeAssertions {
    param(
        [Parameter(Mandatory = $true)]$Container,
        [Parameter(Mandatory = $true)][string]$ExpectedProject,
        [Parameter(Mandatory = $true)][string]$ExpectedHostPort,
        [Parameter(Mandatory = $true)][string]$ExpectedContainerId,
        [Parameter(Mandatory = $true)][AllowEmptyCollection()][string[]]$ProjectContainerIds,
        [AllowNull()][string]$LiveMountInfo
    )

    $config = Get-OptionalProperty $Container 'Config'
    $labels = Get-OptionalProperty $config 'Labels'
    $envEntries = @(Get-OptionalProperty $config 'Env')
    $dbEntries = @($envEntries | Where-Object { $_ -like 'POSTGRES_DB=*' })
    $userEntries = @($envEntries | Where-Object { $_ -like 'POSTGRES_USER=*' })
    $passwordEntries = @($envEntries | Where-Object { $_ -like 'POSTGRES_PASSWORD=*' })
    $configuredDb = if ($dbEntries.Count -eq 1) { $dbEntries[0] -replace '^POSTGRES_DB=', '' } else { $null }
    $configuredUser = if ($userEntries.Count -eq 1) { $userEntries[0] -replace '^POSTGRES_USER=', '' } else { $null }
    $passwordConfigured = ($passwordEntries.Count -eq 1 -and $passwordEntries[0].Length -gt 'POSTGRES_PASSWORD='.Length)
    $networkSettings = Get-OptionalProperty $Container 'NetworkSettings'
    $publishedPorts = Get-OptionalProperty $networkSettings 'Ports'
    $portMappings = @((Get-OptionalProperty $publishedPorts '5432/tcp') | Where-Object { $null -ne $_ })
    $mounts = @(Get-OptionalProperty $Container 'Mounts' | Where-Object { $null -ne $_ })
    $hostConfig = Get-OptionalProperty $Container 'HostConfig'
    $tmpfsConfig = Get-OptionalProperty $hostConfig 'Tmpfs'
    $unexpectedPersistentMounts = @($mounts | Where-Object { (Get-OptionalProperty $_ 'Type') -cne 'tmpfs' })
    $liveDataMountAssertion = Test-PostgresDataTmpfsMount -MountInfo $LiveMountInfo
    $unexpectedBinds = @(Get-OptionalProperty $hostConfig 'Binds' | Where-Object { $_ })
    $knownFullIds = @($ProjectContainerIds | Where-Object { $_ -cmatch '^[0-9a-f]{64}$' })
    if ($ExpectedContainerId -cmatch '^[0-9a-f]{64}$') {
        $knownFullIds += $ExpectedContainerId
    }
    $matchingIds = @($ProjectContainerIds | Where-Object {
        Test-ContainerIdMatch -ExpectedFullId $ExpectedContainerId -ObservedId $_ -KnownFullIds $knownFullIds
    })
    $extraIds = @($ProjectContainerIds | Where-Object {
        -not (Test-ContainerIdMatch -ExpectedFullId $ExpectedContainerId -ObservedId $_ -KnownFullIds $knownFullIds)
    })
    $state = Get-OptionalProperty $Container 'State'
    $healthInfo = Get-OptionalProperty $state 'Health'
    $health = Get-OptionalProperty $healthInfo 'Status'
    $containerImage = Get-OptionalProperty $config 'Image'
    $serviceLabel = Get-OptionalProperty $labels 'com.docker.compose.service'
    $projectLabel = Get-OptionalProperty $labels 'com.docker.compose.project'
    $restartPolicy = Get-OptionalProperty $hostConfig 'RestartPolicy'
    $restartPolicyName = Get-OptionalProperty $restartPolicy 'Name'
    $hostPortBindings = Get-OptionalProperty (Get-OptionalProperty $hostConfig 'PortBindings') '5432/tcp'
    $containerId = Get-OptionalProperty $Container 'Id'

    $binding = if ($portMappings.Count -eq 1) { $portMappings[0] } else { $null }
    $bindingHostIp = Get-OptionalProperty $binding 'HostIp'
    $bindingHostPort = Get-OptionalProperty $binding 'HostPort'
    $configuredBindings = @($hostPortBindings | Where-Object { $null -ne $_ })
    $configuredBinding = if ($configuredBindings.Count -eq 1) { $configuredBindings[0] } else { $null }
    $configuredHostIp = Get-OptionalProperty $configuredBinding 'HostIp'
    $configuredHostPort = Get-OptionalProperty $configuredBinding 'HostPort'
    $assertions = @(
        [pscustomobject]@{ Name = 'Compose project identity'; Passed = ($projectLabel -ceq $ExpectedProject); Detail = if ($null -ne $projectLabel) { $projectLabel } else { 'missing' } }
        [pscustomobject]@{ Name = 'Compose service and test database identity'; Passed = ($serviceLabel -ceq 'db' -and $containerImage -ceq 'postgres:17.6' -and $configuredDb -ceq 'fynd_test' -and $configuredUser -ceq 'fynd_test_user'); Detail = "service=$serviceLabel; image=$containerImage; database/user=$configuredDb/$configuredUser" }
        [pscustomobject]@{ Name = 'Required database password configured'; Passed = $passwordConfigured; Detail = if ($passwordConfigured) { 'present (value suppressed)' } else { 'missing, empty, or ambiguous (value suppressed)' } }
        [pscustomobject]@{ Name = 'Container ID'; Passed = ($containerId -ceq $ExpectedContainerId -and $containerId -match '^[0-9a-f]{64}$'); Detail = if ($containerId) { $containerId } else { 'missing' } }
        [pscustomobject]@{ Name = 'Container state'; Passed = ((Get-OptionalProperty $state 'Status') -ceq 'running'); Detail = if ($state -and $state.Status) { $state.Status } else { 'missing' } }
        [pscustomobject]@{ Name = 'Host bind address'; Passed = ($null -ne $binding -and $bindingHostIp -ceq '127.0.0.1'); Detail = if ($bindingHostIp) { $bindingHostIp } else { 'missing or ambiguous binding' } }
        [pscustomobject]@{ Name = 'Selected host port'; Passed = ($null -ne $binding -and $bindingHostPort -ceq $ExpectedHostPort); Detail = if ($bindingHostPort) { $bindingHostPort } else { 'missing or ambiguous binding' } }
        [pscustomobject]@{ Name = 'Internal PostgreSQL port'; Passed = ($portMappings.Count -eq 1 -and $configuredBindings.Count -eq 1); Detail = if ($portMappings.Count -eq 1 -and $configuredBindings.Count -eq 1) { 'container TCP 5432' } else { 'missing or ambiguous 5432/tcp mapping' } }
        [pscustomobject]@{ Name = 'Configured/runtime binding agreement'; Passed = ($null -ne $binding -and $null -ne $configuredBinding -and $configuredHostIp -ceq $bindingHostIp -and $configuredHostPort -ceq $bindingHostPort); Detail = if ($configuredBinding) { "$configuredHostIp`:$configuredHostPort matches runtime" } else { 'missing or ambiguous configured binding' } }
        [pscustomobject]@{ Name = 'Tmpfs configuration'; Passed = ($null -ne $tmpfsConfig -and $null -ne $tmpfsConfig.PSObject.Properties['/var/lib/postgresql/data']); Detail = if ($tmpfsConfig) { '/var/lib/postgresql/data configured' } else { 'missing' } }
        [pscustomobject]@{ Name = 'Actual live data mount'; Passed = $liveDataMountAssertion.Passed; Detail = $liveDataMountAssertion.Detail }
        [pscustomobject]@{ Name = 'Persistent volume/bind mounts'; Passed = ($unexpectedPersistentMounts.Count -eq 0 -and $unexpectedBinds.Count -eq 0); Detail = "persistentMounts=$($unexpectedPersistentMounts.Count); binds=$($unexpectedBinds.Count)" }
        [pscustomobject]@{ Name = 'Healthcheck'; Passed = ($health -ceq 'healthy'); Detail = if ($health) { $health } else { 'missing' } }
        [pscustomobject]@{ Name = 'Restart policy'; Passed = ($restartPolicyName -ceq 'no'); Detail = if ($restartPolicyName) { $restartPolicyName } else { 'missing' } }
        [pscustomobject]@{ Name = 'Extra containers in project'; Passed = ($matchingIds.Count -eq 1 -and $extraIds.Count -eq 0 -and $ProjectContainerIds.Count -eq 1); Detail = "projectContainerCount=$($ProjectContainerIds.Count); matchingTargetCount=$($matchingIds.Count); extraCount=$($extraIds.Count)" }
    )
    return $assertions
}

function Invoke-RuntimeVerification {
    if ($env:FYND_TEST_PG_HOST_PORT -cnotmatch '^(?:[1-9]|[1-9][0-9]{1,3}|[1-5][0-9]{4}|6[0-4][0-9]{3}|65[0-4][0-9]{2}|655[0-2][0-9]|6553[0-5])$') {
        throw 'Set FYND_TEST_PG_HOST_PORT to a canonical ASCII decimal port from 1 to 65535.'
    }
    $expectedHostPort = $env:FYND_TEST_PG_HOST_PORT
    $repoRoot = Split-Path -Parent $PSScriptRoot
    $composeFile = Join-Path $repoRoot 'compose.test.yaml'

    if (-not [string]::IsNullOrWhiteSpace($env:DOCKER_HOST)) {
        Write-Output '[FAIL] Docker daemon locality: DOCKER_HOST override is set; endpoint is ambiguous.'
        throw 'Refusing to inspect containers while DOCKER_HOST overrides the selected Docker context.'
    }
    $contextOutput = Invoke-DockerReadOnly -Operation 'selected context lookup' -ArgumentList @('context', 'show')
    $selectedContext = $contextOutput.Trim()
    if ([string]::IsNullOrWhiteSpace($selectedContext)) {
        Write-Output '[FAIL] Docker daemon locality: selected context name is missing.'
        throw 'Cannot establish the selected Docker context.'
    }
    $contextJson = Invoke-DockerReadOnly -Operation 'selected context metadata lookup' -ArgumentList @('context', 'inspect', $selectedContext)
    try {
        $contextInfo = ConvertFrom-Json -InputObject $contextJson
        if ($contextInfo -isnot [array]) {
            $contextInfo = ,$contextInfo
        }
    }
    catch {
        throw "Cannot parse selected Docker context metadata: $($_.Exception.Message)"
    }
    if ($contextInfo.Count -ne 1) {
        Write-Output '[FAIL] Docker daemon locality: context metadata is missing or ambiguous.'
        throw 'Selected Docker context metadata did not contain exactly one context.'
    }
    $contextName = Get-OptionalProperty $contextInfo[0] 'Name'
    $contextEndpoints = Get-OptionalProperty $contextInfo[0] 'Endpoints'
    $dockerEndpoint = Get-OptionalProperty (Get-OptionalProperty $contextEndpoints 'docker') 'Host'
    $localEndpoint = ($contextName -ceq $selectedContext -and (Test-LocalDockerEndpoint $dockerEndpoint))
    $endpointScheme = if ($dockerEndpoint -match '^([^:]+):') { $Matches[1] } else { 'unknown' }
    $endpointStatus = if ($localEndpoint) { 'PASS' } else { 'FAIL' }
    Write-Output "[$endpointStatus] Docker daemon locality: context=$selectedContext; endpoint transport=$endpointScheme"
    if (-not $localEndpoint) {
        throw 'Selected Docker context endpoint is remote or cannot be verified as local; no container inspection was performed.'
    }
    $dockerContextArgs = @('--context', $selectedContext)

    $composeIdsOutput = Invoke-DockerReadOnly -Operation 'Compose container listing' -ArgumentList @(
        @($dockerContextArgs) + @('compose', '-p', $ComposeProject, '-f', $composeFile, 'ps', '--all', '-q', 'db')
    )
    $containerIds = @($composeIdsOutput -split '\r?\n' | Where-Object { $_ })
    if ($containerIds.Count -ne 1 -or $containerIds[0] -notmatch '^[0-9a-f]{64}$') {
        throw "Expected one db container with a full ID in Compose project '$ComposeProject'; found $($containerIds.Count)."
    }
    $containerId = $containerIds[0]
    if ($ExpectedContainerId -and $containerId -cne $ExpectedContainerId) {
        throw 'Container identity changed since creation; refusing runtime verification.'
    }

    $inspectOutput = Invoke-DockerReadOnly -Operation 'container inspection' -ArgumentList (@($dockerContextArgs) + @('inspect', $containerId))
    try {
        $inspectResult = ConvertFrom-Json -InputObject $inspectOutput
        if ($inspectResult -isnot [array]) {
            $inspectResult = ,$inspectResult
        }
    }
    catch {
        throw "Cannot parse Docker container inspection JSON: $($_.Exception.Message)"
    }
    if ($inspectResult.Count -ne 1) {
        throw 'Docker inspection did not return exactly one container object.'
    }
    $inspectedContainer = $inspectResult[0]
    $preflightConfig = Get-OptionalProperty $inspectedContainer 'Config'
    $preflightLabels = Get-OptionalProperty $preflightConfig 'Labels'
    $preflightState = Get-OptionalProperty $inspectedContainer 'State'
    if ((Get-OptionalProperty $inspectedContainer 'Id') -cne $containerId -or
        (Get-OptionalProperty $preflightLabels 'com.docker.compose.project') -cne $ComposeProject -or
        (Get-OptionalProperty $preflightLabels 'com.docker.compose.service') -cne 'db' -or
        (Get-OptionalProperty $preflightState 'Status') -cne 'running') {
        throw 'Refusing in-container mount inspection because target identity or running state did not match.'
    }
    $projectIdsOutput = Invoke-DockerReadOnly -Operation 'project container listing' -ArgumentList @(
        @($dockerContextArgs) + @('ps', '-aq', '--no-trunc', '--filter', "label=com.docker.compose.project=$ComposeProject")
    )
    $projectContainerIds = @($projectIdsOutput -split '\r?\n' | Where-Object { $_ })
    try {
        $liveMountInfo = Invoke-DockerReadOnly -Operation 'read-only PostgreSQL data mountinfo inspection' -ArgumentList (@($dockerContextArgs) + @('exec', $containerId, 'cat', '/proc/1/mountinfo'))
    }
    catch {
        Write-Output '[FAIL] Actual live data mount: mountinfo probe failed'
        throw
    }

    $assertions = @(Get-RuntimeAssertions -Container $inspectedContainer -ExpectedProject $ComposeProject -ExpectedHostPort $expectedHostPort -ExpectedContainerId $containerId -ProjectContainerIds $projectContainerIds -LiveMountInfo $liveMountInfo)
    foreach ($assertion in $assertions) {
        $status = if ($assertion.Passed) { 'PASS' } else { 'FAIL' }
        Write-Output ("[{0}] {1}: {2}" -f $status, $assertion.Name, $assertion.Detail)
    }
    $failed = @($assertions | Where-Object { -not $_.Passed })
    if ($failed.Count -gt 0) {
        throw "Runtime isolation verification failed: $($failed.Name -join '; ')"
    }
    # Validate container startup configuration and PID 1 command line before SQL.
    # Avoid /proc/1/environ because PostgreSQL PS_USE_CLOBBER_ARGV may overwrite stack environ memory on Linux.
    try {
        $processCommand = Invoke-DockerReadOnly -Operation 'PID 1 command check' -ArgumentList (@($dockerContextArgs) + @('exec', $containerId, 'sh', '-c', 'tr "\000" " " < /proc/1/cmdline'))
    }
    catch {
        Write-Output '[FAIL] PostgreSQL process command: probe failed'
        throw
    }
    $trimmedProcessCommand = if ($null -eq $processCommand) { '' } else { $processCommand.Trim() }
    Assert-PostgresStartupConfiguration -Container $inspectedContainer -ProcessCommand $trimmedProcessCommand
    $query = "BEGIN READ ONLY; SET LOCAL statement_timeout='5s'; SET LOCAL lock_timeout='2s'; SELECT current_database(), current_user, current_setting('data_directory'), current_setting('config_file'), current_setting('hba_file'), current_setting('ident_file'); ROLLBACK;"
    try {
        $sqlIdentity = Invoke-DockerReadOnly -Operation 'actual PostgreSQL storage identity' -ArgumentList (@($dockerContextArgs) + @('exec', $containerId, 'env', '-i', 'PATH=/usr/local/bin:/usr/bin:/bin', 'PGCONNECT_TIMEOUT=5', 'psql', '-X', '-q', '-A', '-t', '-v', 'ON_ERROR_STOP=1', '-h', '/var/run/postgresql', '-U', 'fynd_test_user', '-d', 'fynd_test', '-c', $query))
    }
    catch {
        Write-Output '[FAIL] PostgreSQL storage identity: SQL probe failed'
        throw
    }
    $trimmedSqlIdentity = if ($null -eq $sqlIdentity) { '' } else { $sqlIdentity.Trim() }
    Assert-PostgresStorageConfiguration -Container $inspectedContainer -ProcessCommand $trimmedProcessCommand -SqlIdentity $trimmedSqlIdentity -LiveMountInfo $liveMountInfo
    Write-Output 'Runtime isolation verification: PASS, including read-only actual data_directory, config paths, and tmpfs mount checks.'
}

if ($MyInvocation.InvocationName -ne '.') {
    try {
        Invoke-RuntimeVerification
    }
    catch {
        # There is intentionally no cleanup action in this read-only verifier;
        # preserve the original diagnostic and never replace it with cleanup output.
        [Console]::Error.WriteLine($_.Exception.Message)
        throw
    }
}
