$ErrorActionPreference = 'Stop'
. (Join-Path $PSScriptRoot 'verify-test-postgres-runtime.ps1') -ComposeProject 'offline-mountinfo-tests'

function Assert-MountResult {
    param(
        [Parameter(Mandatory = $true)][string]$Name,
        [AllowNull()][string]$MountInfo,
        [Parameter(Mandatory = $true)][bool]$ExpectedPass
    )

    $result = Test-PostgresDataTmpfsMount -MountInfo $MountInfo
    if ($result.Passed -ne $ExpectedPass) {
        throw "$Name failed: expected Passed=$ExpectedPass; actual Passed=$($result.Passed); detail=$($result.Detail)"
    }
    Write-Output "PASS: $Name"
}

$rootOverlay = '36 25 0:32 / / rw,relatime - overlay overlay rw,lowerdir=/lower,upperdir=/upper,workdir=/work'
$dataTmpfs = '41 36 0:45 / /var/lib/postgresql/data rw,nosuid,nodev - tmpfs tmpfs rw,size=65536k'
$expectedMountInfo = "$rootOverlay`n$dataTmpfs`n"

Assert-MountResult -Name 'expected data directory backed by tmpfs' -MountInfo $expectedMountInfo -ExpectedPass $true

$otherFilesystem = '41 36 0:45 / /var/lib/postgresql/data rw,relatime - ext4 /dev/sda1 rw'
Assert-MountResult -Name 'data directory backed by another filesystem' -MountInfo "$rootOverlay`n$otherFilesystem`n" -ExpectedPass $false

Assert-MountResult -Name 'missing mount evidence' -MountInfo '' -ExpectedPass $false

$duplicateMountInfo = "$rootOverlay`n$dataTmpfs`n41 36 0:46 / /var/lib/postgresql/data rw - tmpfs tmpfs rw,size=65536k`n"
Assert-MountResult -Name 'ambiguous duplicate mount evidence' -MountInfo $duplicateMountInfo -ExpectedPass $false

Assert-MountResult -Name 'malformed mountinfo record' -MountInfo "$rootOverlay`nmalformed record`n" -ExpectedPass $false

$wrongPath = '41 36 0:45 / /var/lib/postgresql rw,nosuid,nodev - tmpfs tmpfs rw,size=65536k'
Assert-MountResult -Name 'wrong mount path' -MountInfo "$rootOverlay`n$wrongPath`n" -ExpectedPass $false

$nestedExt4 = '42 41 8:1 / /var/lib/postgresql/data/pg_wal rw,relatime - ext4 /dev/sda1 rw'
Assert-MountResult -Name 'nested persistent mount beneath data directory fails' -MountInfo "$rootOverlay`n$dataTmpfs`n$nestedExt4`n" -ExpectedPass $false

$siblingExt4 = '43 36 8:1 / /var/lib/postgresql/data2 rw,relatime - ext4 /dev/sda1 rw'
Assert-MountResult -Name 'sibling directory mount does not trigger false failure' -MountInfo "$rootOverlay`n$dataTmpfs`n$siblingExt4`n" -ExpectedPass $true

$nonRootTargetMount = '44 36 0:45 /shared-pgdata /var/lib/postgresql/data rw,nosuid,nodev - tmpfs tmpfs rw,size=65536k'
Assert-MountResult -Name 'non-root mount root at data directory fails' -MountInfo "$rootOverlay`n$nonRootTargetMount`n" -ExpectedPass $false

$unrelatedContainerBind = '45 36 8:1 /var/lib/docker/containers/abc/hosts /etc/hosts rw,relatime - ext4 /dev/sda1 rw'
Assert-MountResult -Name 'non-root mount root on unrelated container mount passes' -MountInfo "$rootOverlay`n$unrelatedContainerBind`n$dataTmpfs`n" -ExpectedPass $true

$escapedUnrelatedMount = '46 36 8:1 /mnt/src\040dir /mnt/my\040dir\011tab\134slash rw,relatime - ext4 /dev/sda1 rw'
Assert-MountResult -Name 'escaped mountinfo fields on unrelated mount pass' -MountInfo "$rootOverlay`n$escapedUnrelatedMount`n$dataTmpfs`n" -ExpectedPass $true

$escapedTargetFake = '47 36 0:45 / /var/lib/postgresql/data\040fake rw,nosuid,nodev - tmpfs tmpfs rw,size=65536k'
Assert-MountResult -Name 'escaped space in target mount path fails' -MountInfo "$rootOverlay`n$escapedTargetFake`n" -ExpectedPass $false

$badMountRoot = '48 36 0:45 ../escape /var/lib/postgresql/data rw,nosuid,nodev - tmpfs tmpfs rw,size=65536k'
Assert-MountResult -Name 'non-canonical mount root fails closed' -MountInfo "$rootOverlay`n$badMountRoot`n" -ExpectedPass $false

foreach ($badPath in @('', 'relative/path', '/var/lib/postgresql/../data', '\var\lib\postgresql\data', '/var/lib/postgresql//data')) {
    $badPathResult = Test-PostgresDataTmpfsMount -MountInfo $expectedMountInfo -TargetPath $badPath
    if ($badPathResult.Passed) {
        throw "Expected non-canonical target path '$badPath' to fail."
    }
}
Write-Output 'PASS: non-canonical POSIX target paths fail closed'

function New-TestContainer {
    param(
        [string[]]$Env = @(
            'POSTGRES_DB=fynd_test',
            'POSTGRES_USER=fynd_test_user',
            'POSTGRES_PASSWORD=synthetic-secret-password',
            'PGDATA=/var/lib/postgresql/data'
        ),
        [string[]]$Entrypoint = @('docker-entrypoint.sh'),
        [string[]]$Cmd = @('postgres'),
        [object[]]$Mounts = @(),
        [hashtable]$Tmpfs = @{ '/var/lib/postgresql/data' = '' },
        [string[]]$Binds = @()
    )

    return [pscustomobject]@{
        Id = ('a' * 64)
        Config = [pscustomobject]@{
            Image = 'postgres:17.6'
            Env = $Env
            Entrypoint = $Entrypoint
            Cmd = $Cmd
            Labels = [pscustomobject]@{
                'com.docker.compose.project' = 'offline-mountinfo-tests'
                'com.docker.compose.service' = 'db'
            }
        }
        State = [pscustomobject]@{
            Status = 'running'
            Health = [pscustomobject]@{ Status = 'healthy' }
        }
        NetworkSettings = [pscustomobject]@{
            Ports = [pscustomobject]@{
                '5432/tcp' = @([pscustomobject]@{ HostIp = '127.0.0.1'; HostPort = '54321' })
            }
        }
        Mounts = $Mounts
        HostConfig = [pscustomobject]@{
            Tmpfs = [pscustomobject]$Tmpfs
            Binds = $Binds
            RestartPolicy = [pscustomobject]@{ Name = 'no' }
            PortBindings = [pscustomobject]@{
                '5432/tcp' = @([pscustomobject]@{ HostIp = '127.0.0.1'; HostPort = '54321' })
            }
        }
    }
}

function Assert-StorageFailure {
    param(
        [Parameter(Mandatory = $true)][string]$Name,
        [Parameter(Mandatory = $true)][scriptblock]$Action,
        [Parameter(Mandatory = $true)][string]$ExpectedMessage,
        [Parameter(Mandatory = $true)][string]$ExpectedFailPrefix
    )

    $threw = $false
    $captured = [System.Collections.Generic.List[string]]::new()
    try {
        & $Action | ForEach-Object { $captured.Add([string]$_) }
    }
    catch {
        $threw = $true
        if ($_.Exception.Message -cne $ExpectedMessage) {
            throw "$Name failed with unexpected exception message: $($_.Exception.Message)"
        }
    }
    if (-not $threw) {
        throw "$Name succeeded when failure was expected."
    }
    $outputText = ($captured -join "`n")
    if ($outputText -notmatch [regex]::Escape($ExpectedFailPrefix)) {
        throw "$Name did not emit expected fail marker '$ExpectedFailPrefix'. Output: $outputText"
    }
    Write-Output "PASS: $Name"
}

$validSql = 'fynd_test|fynd_test_user|/var/lib/postgresql/data|/var/lib/postgresql/data/postgresql.conf|/var/lib/postgresql/data/pg_hba.conf|/var/lib/postgresql/data/pg_ident.conf'
$validContainer = New-TestContainer

# 1. Correct configuration + SQL data_directory + tmpfs mount passes
foreach ($procCmd in @('postgres', '/usr/local/bin/postgres')) {
    Assert-PostgresStorageConfiguration -Container $validContainer -ProcessCommand $procCmd -SqlIdentity $validSql -LiveMountInfo $expectedMountInfo
}
Write-Output 'PASS: correct PostgreSQL configuration, SQL data_directory, and tmpfs mount'

# 3. Incorrect SQL data_directory or config paths fail
Assert-StorageFailure -Name 'incorrect SQL data_directory fails' -ExpectedMessage 'Actual PostgreSQL identity, data_directory or configuration paths differ from disposable target.' -ExpectedFailPrefix '[FAIL] PostgreSQL effective PGDATA:' -Action {
    Assert-PostgresStorageConfiguration -Container $validContainer -ProcessCommand 'postgres' -SqlIdentity 'fynd_test|fynd_test_user|/var/lib/postgresql/other|/var/lib/postgresql/data/postgresql.conf|/var/lib/postgresql/data/pg_hba.conf|/var/lib/postgresql/data/pg_ident.conf' -LiveMountInfo $expectedMountInfo
}
Assert-StorageFailure -Name 'incorrect SQL config_file path fails' -ExpectedMessage 'Actual PostgreSQL identity, data_directory or configuration paths differ from disposable target.' -ExpectedFailPrefix '[FAIL] PostgreSQL storage identity: configuration file path mismatch' -Action {
    Assert-PostgresStorageConfiguration -Container $validContainer -ProcessCommand 'postgres' -SqlIdentity 'fynd_test|fynd_test_user|/var/lib/postgresql/data|/tmp/postgresql.conf|/var/lib/postgresql/data/pg_hba.conf|/var/lib/postgresql/data/pg_ident.conf' -LiveMountInfo $expectedMountInfo
}
Assert-StorageFailure -Name 'incorrect SQL hba_file path fails' -ExpectedMessage 'Actual PostgreSQL identity, data_directory or configuration paths differ from disposable target.' -ExpectedFailPrefix '[FAIL] PostgreSQL storage identity: configuration file path mismatch' -Action {
    Assert-PostgresStorageConfiguration -Container $validContainer -ProcessCommand 'postgres' -SqlIdentity 'fynd_test|fynd_test_user|/var/lib/postgresql/data|/var/lib/postgresql/data/postgresql.conf|/tmp/pg_hba.conf|/var/lib/postgresql/data/pg_ident.conf' -LiveMountInfo $expectedMountInfo
}
Assert-StorageFailure -Name 'incorrect SQL ident_file path fails' -ExpectedMessage 'Actual PostgreSQL identity, data_directory or configuration paths differ from disposable target.' -ExpectedFailPrefix '[FAIL] PostgreSQL storage identity: configuration file path mismatch' -Action {
    Assert-PostgresStorageConfiguration -Container $validContainer -ProcessCommand 'postgres' -SqlIdentity 'fynd_test|fynd_test_user|/var/lib/postgresql/data|/var/lib/postgresql/data/postgresql.conf|/var/lib/postgresql/data/pg_hba.conf|/tmp/pg_ident.conf' -LiveMountInfo $expectedMountInfo
}

# 4. Unexpected process command arguments or startup overrides fail
foreach ($badCmd in @('', 'postgres -D /tmp/evil', 'postgres -c data_directory=/tmp/evil', 'bash')) {
    Assert-StorageFailure -Name "unexpected process command '$badCmd' fails" -ExpectedMessage 'Running PostgreSQL process has unexpected PGDATA or command arguments.' -ExpectedFailPrefix '[FAIL] PostgreSQL process command:' -Action {
        Assert-PostgresStorageConfiguration -Container $validContainer -ProcessCommand $badCmd -SqlIdentity $validSql -LiveMountInfo $expectedMountInfo
    }
}
Assert-StorageFailure -Name 'unexpected PG env override fails' -ExpectedMessage 'Unexpected PostgreSQL command, entrypoint, PGDATA or connection override.' -ExpectedFailPrefix '[FAIL] PostgreSQL startup configuration: unexpected PG environment override' -Action {
    $badEnvContainer = New-TestContainer -Env @('POSTGRES_DB=fynd_test', 'POSTGRES_USER=fynd_test_user', 'POSTGRES_PASSWORD=secret', 'PGDATA=/var/lib/postgresql/data', 'PGHOST=10.0.0.5')
    Assert-PostgresStorageConfiguration -Container $badEnvContainer -ProcessCommand 'postgres' -SqlIdentity $validSql -LiveMountInfo $expectedMountInfo
}
Assert-StorageFailure -Name 'container PGDATA mismatch fails' -ExpectedMessage 'Unexpected PostgreSQL command, entrypoint, PGDATA or connection override.' -ExpectedFailPrefix '[FAIL] PostgreSQL startup configuration: container PGDATA mismatch' -Action {
    $badPgDataContainer = New-TestContainer -Env @('POSTGRES_DB=fynd_test', 'POSTGRES_USER=fynd_test_user', 'POSTGRES_PASSWORD=secret', 'PGDATA=/tmp/pgdata')
    Assert-PostgresStorageConfiguration -Container $badPgDataContainer -ProcessCommand 'postgres' -SqlIdentity $validSql -LiveMountInfo $expectedMountInfo
}
Assert-StorageFailure -Name 'container Entrypoint mismatch fails' -ExpectedMessage 'Unexpected PostgreSQL command, entrypoint, PGDATA or connection override.' -ExpectedFailPrefix '[FAIL] PostgreSQL startup configuration: entrypoint or cmd mismatch' -Action {
    $badEntrypointContainer = New-TestContainer -Entrypoint @('/bin/sh')
    Assert-PostgresStorageConfiguration -Container $badEntrypointContainer -ProcessCommand 'postgres' -SqlIdentity $validSql -LiveMountInfo $expectedMountInfo
}
Assert-StorageFailure -Name 'container Cmd mismatch fails' -ExpectedMessage 'Unexpected PostgreSQL command, entrypoint, PGDATA or connection override.' -ExpectedFailPrefix '[FAIL] PostgreSQL startup configuration: entrypoint or cmd mismatch' -Action {
    $badCmdContainer = New-TestContainer -Cmd @('postgres', '-D', '/tmp')
    Assert-PostgresStorageConfiguration -Container $badCmdContainer -ProcessCommand 'postgres' -SqlIdentity $validSql -LiveMountInfo $expectedMountInfo
}

# 5, 6, 7. Volume, bind, missing tmpfs, and nested mount checks in Get-RuntimeAssertions & storage check
$volumeContainer = New-TestContainer -Mounts @([pscustomobject]@{ Type = 'volume'; Destination = '/var/lib/postgresql/data' })
$volumeAssertions = @(Get-RuntimeAssertions -Container $volumeContainer -ExpectedProject 'offline-mountinfo-tests' -ExpectedHostPort '54321' -ExpectedContainerId ('a' * 64) -ProjectContainerIds @('a' * 64) -LiveMountInfo $expectedMountInfo)
if (($volumeAssertions | Where-Object { $_.Name -eq 'Persistent volume/bind mounts' }).Passed) {
    throw 'Anonymous or named volume mount must be rejected.'
}
$bindContainer = New-TestContainer -Mounts @([pscustomobject]@{ Type = 'bind'; Destination = '/var/lib/postgresql/data' }) -Binds @('/host/data:/var/lib/postgresql/data')
$bindAssertions = @(Get-RuntimeAssertions -Container $bindContainer -ExpectedProject 'offline-mountinfo-tests' -ExpectedHostPort '54321' -ExpectedContainerId ('a' * 64) -ProjectContainerIds @('a' * 64) -LiveMountInfo $expectedMountInfo)
if (($bindAssertions | Where-Object { $_.Name -eq 'Persistent volume/bind mounts' }).Passed) {
    throw 'Bind mount must be rejected.'
}
$bindsOnlyContainer = New-TestContainer -Mounts @() -Binds @('/host/data:/var/lib/postgresql/data')
$bindsOnlyAssertions = @(Get-RuntimeAssertions -Container $bindsOnlyContainer -ExpectedProject 'offline-mountinfo-tests' -ExpectedHostPort '54321' -ExpectedContainerId ('a' * 64) -ProjectContainerIds @('a' * 64) -LiveMountInfo $expectedMountInfo)
if (($bindsOnlyAssertions | Where-Object { $_.Name -eq 'Persistent volume/bind mounts' }).Passed) {
    throw 'Populated HostConfig.Binds with empty Mounts must be rejected.'
}
foreach ($nonTmpfsType in @('npipe', 'cluster', '')) {
    $nonTmpfsMountContainer = New-TestContainer -Mounts @([pscustomobject]@{ Type = $nonTmpfsType; Destination = '/var/lib/postgresql/data' })
    $nonTmpfsMountAssertions = @(Get-RuntimeAssertions -Container $nonTmpfsMountContainer -ExpectedProject 'offline-mountinfo-tests' -ExpectedHostPort '54321' -ExpectedContainerId ('a' * 64) -ProjectContainerIds @('a' * 64) -LiveMountInfo $expectedMountInfo)
    if (($nonTmpfsMountAssertions | Where-Object { $_.Name -eq 'Persistent volume/bind mounts' }).Passed) {
        throw "Non-tmpfs mount type '$nonTmpfsType' must be rejected."
    }
}
$tmpfsMountEntryContainer = New-TestContainer -Mounts @([pscustomobject]@{ Type = 'tmpfs'; Destination = '/var/lib/postgresql/data' })
$tmpfsMountEntryAssertions = @(Get-RuntimeAssertions -Container $tmpfsMountEntryContainer -ExpectedProject 'offline-mountinfo-tests' -ExpectedHostPort '54321' -ExpectedContainerId ('a' * 64) -ProjectContainerIds @('a' * 64) -LiveMountInfo $expectedMountInfo)
if (-not ($tmpfsMountEntryAssertions | Where-Object { $_.Name -eq 'Persistent volume/bind mounts' }).Passed) {
    throw 'Explicit tmpfs entry in Mounts must be accepted.'
}
$noTmpfsContainer = New-TestContainer -Tmpfs @{}
$noTmpfsAssertions = @(Get-RuntimeAssertions -Container $noTmpfsContainer -ExpectedProject 'offline-mountinfo-tests' -ExpectedHostPort '54321' -ExpectedContainerId ('a' * 64) -ProjectContainerIds @('a' * 64) -LiveMountInfo $expectedMountInfo)
if (($noTmpfsAssertions | Where-Object { $_.Name -eq 'Tmpfs configuration' }).Passed) {
    throw 'Missing Tmpfs configuration must fail.'
}
Assert-StorageFailure -Name 'SQL data_directory on non-tmpfs mount fails' -ExpectedMessage 'Actual PostgreSQL identity, data_directory or configuration paths differ from disposable target.' -ExpectedFailPrefix '[FAIL] Actual live data mount:' -Action {
    Assert-PostgresStorageConfiguration -Container $validContainer -ProcessCommand 'postgres' -SqlIdentity $validSql -LiveMountInfo "$rootOverlay`n$otherFilesystem`n"
}
Assert-StorageFailure -Name 'SQL data_directory on non-root tmpfs mount fails' -ExpectedMessage 'Actual PostgreSQL identity, data_directory or configuration paths differ from disposable target.' -ExpectedFailPrefix '[FAIL] Actual live data mount:' -Action {
    Assert-PostgresStorageConfiguration -Container $validContainer -ProcessCommand 'postgres' -SqlIdentity $validSql -LiveMountInfo "$rootOverlay`n$nonRootTargetMount`n"
}
Write-Output 'PASS: volume, bind, non-tmpfs, and missing/non-root mount checks fail closed'

# 8 & 9. Wrong database/user identity and missing/malformed SQL evidence fail closed
Assert-StorageFailure -Name 'wrong SQL database identity fails' -ExpectedMessage 'Actual PostgreSQL identity, data_directory or configuration paths differ from disposable target.' -ExpectedFailPrefix '[FAIL] PostgreSQL storage identity: database or user mismatch' -Action {
    Assert-PostgresStorageConfiguration -Container $validContainer -ProcessCommand 'postgres' -SqlIdentity 'fynd_dev|fynd_test_user|/var/lib/postgresql/data|/var/lib/postgresql/data/postgresql.conf|/var/lib/postgresql/data/pg_hba.conf|/var/lib/postgresql/data/pg_ident.conf' -LiveMountInfo $expectedMountInfo
}
Assert-StorageFailure -Name 'wrong SQL user identity fails' -ExpectedMessage 'Actual PostgreSQL identity, data_directory or configuration paths differ from disposable target.' -ExpectedFailPrefix '[FAIL] PostgreSQL storage identity: database or user mismatch' -Action {
    Assert-PostgresStorageConfiguration -Container $validContainer -ProcessCommand 'postgres' -SqlIdentity 'fynd_test|postgres|/var/lib/postgresql/data|/var/lib/postgresql/data/postgresql.conf|/var/lib/postgresql/data/pg_hba.conf|/var/lib/postgresql/data/pg_ident.conf' -LiveMountInfo $expectedMountInfo
}
foreach ($badSql in @('', '   ', 'fynd_test|fynd_test_user', "$validSql`nextra_line")) {
    Assert-StorageFailure -Name 'missing or malformed SQL evidence fails closed' -ExpectedMessage 'Actual PostgreSQL identity, data_directory or configuration paths differ from disposable target.' -ExpectedFailPrefix '[FAIL] PostgreSQL storage identity:' -Action {
        Assert-PostgresStorageConfiguration -Container $validContainer -ProcessCommand 'postgres' -SqlIdentity $badSql -LiveMountInfo $expectedMountInfo
    }
}

# 2 & 10. Full Invoke-RuntimeVerification flow (mocked Docker CLI) succeeds without /proc/1/environ
$savedPort = $env:FYND_TEST_PG_HOST_PORT
$savedDockerHost = $env:DOCKER_HOST
try {
    $env:FYND_TEST_PG_HOST_PORT = '54321'
    $env:DOCKER_HOST = ''
    $script:mockOperations = @()
    $script:mockContainerJson = ($validContainer | ConvertTo-Json -Depth 8)

    function Invoke-DockerReadOnly {
        param(
            [Parameter(Mandatory = $true)][string[]]$ArgumentList,
            [Parameter(Mandatory = $true)][string]$Operation
        )
        $script:mockOperations += $Operation
        switch ($Operation) {
            'selected context lookup' { return "desktop-linux`n" }
            'selected context metadata lookup' { return '[{"Name":"desktop-linux","Endpoints":{"docker":{"Host":"npipe:////./pipe/docker_engine"}}}]' }
            'Compose container listing' { return ('a' * 64) + "`n" }
            'container inspection' { return $script:mockContainerJson }
            'project container listing' { return ('a' * 64) + "`n" }
            'read-only PostgreSQL data mountinfo inspection' { return $expectedMountInfo }
            'PID 1 command check' { return "postgres`n" }
            'actual PostgreSQL storage identity' { return "$validSql`n" }
            default { throw "Unexpected mocked Docker operation: $Operation" }
        }
    }

    $verifyOutput = (@(& { Invoke-RuntimeVerification }) -join "`n")
    if ($script:mockOperations -contains 'PID 1 PGDATA check') {
        throw 'Runtime verification must not rely on /proc/1/environ PGDATA extraction.'
    }
    if ($verifyOutput -notmatch 'Runtime isolation verification: PASS') {
        throw "Expected runtime verification pass output; got: $verifyOutput"
    }
    Write-Output 'PASS: Invoke-RuntimeVerification succeeds without /proc/1/environ check'

    # Failed SQL probe emits distinguishable fixed fail marker without leaking probe error details
    function Invoke-DockerReadOnly {
        param(
            [Parameter(Mandatory = $true)][string[]]$ArgumentList,
            [Parameter(Mandatory = $true)][string]$Operation
        )
        if ($Operation -eq 'actual PostgreSQL storage identity') {
            throw 'Docker actual PostgreSQL storage identity failed with exit code 1. password=leaked-secret'
        }
        switch ($Operation) {
            'selected context lookup' { return "desktop-linux`n" }
            'selected context metadata lookup' { return '[{"Name":"desktop-linux","Endpoints":{"docker":{"Host":"npipe:////./pipe/docker_engine"}}}]' }
            'Compose container listing' { return ('a' * 64) + "`n" }
            'container inspection' { return $script:mockContainerJson }
            'project container listing' { return ('a' * 64) + "`n" }
            'read-only PostgreSQL data mountinfo inspection' { return $expectedMountInfo }
            'PID 1 command check' { return "postgres`n" }
        }
    }

    $probeOutput = [System.Collections.Generic.List[string]]::new()
    $probeThrew = $false
    try {
        & { Invoke-RuntimeVerification } | ForEach-Object { $probeOutput.Add([string]$_) }
    }
    catch {
        $probeThrew = $true
    }
    if (-not $probeThrew) {
        throw 'Expected missing SQL probe to fail closed.'
    }
    $probeText = ($probeOutput -join "`n")
    if ($probeText -notmatch [regex]::Escape('[FAIL] PostgreSQL storage identity: SQL probe failed') -or $probeText -match 'leaked-secret') {
        throw "Unexpected SQL probe failure output: $probeText"
    }
    Write-Output 'PASS: failed SQL probe fails closed with sanitized category'

    function Assert-RuntimeProbeFailure {
        param(
            [Parameter(Mandatory = $true)][string]$Name,
            [Parameter(Mandatory = $true)][string]$FailingOperation,
            [Parameter(Mandatory = $true)][string]$ExpectedPrefix,
            [AllowNull()]$ReturnOverride = $null,
            [switch]$ReturnNullInsteadOfThrow
        )

        $script:probeTargetOp = $FailingOperation
        $script:probeReturnOverride = $ReturnOverride
        $script:probeReturnNull = $ReturnNullInsteadOfThrow.IsPresent
        function Invoke-DockerReadOnly {
            param(
                [Parameter(Mandatory = $true)][string[]]$ArgumentList,
                [Parameter(Mandatory = $true)][string]$Operation
            )
            if ($Operation -ceq $script:probeTargetOp) {
                if ($script:probeReturnNull) {
                    return $script:probeReturnOverride
                }
                throw "Docker $Operation failed with exit code 1. postgresql://u:leaked-secret@127.0.0.1:5432/db password=leaked-secret"
            }
            switch ($Operation) {
                'selected context lookup' { return "desktop-linux`n" }
                'selected context metadata lookup' { return '[{"Name":"desktop-linux","Endpoints":{"docker":{"Host":"npipe:////./pipe/docker_engine"}}}]' }
                'Compose container listing' { return ('a' * 64) + "`n" }
                'container inspection' { return $script:mockContainerJson }
                'project container listing' { return ('a' * 64) + "`n" }
                'read-only PostgreSQL data mountinfo inspection' { return $expectedMountInfo }
                'PID 1 command check' { return "postgres`n" }
                'actual PostgreSQL storage identity' { return "$validSql`n" }
            }
        }

        $out = [System.Collections.Generic.List[string]]::new()
        $threw = $false
        $errMsg = ''
        try {
            & { Invoke-RuntimeVerification } | ForEach-Object { $out.Add([string]$_) }
        }
        catch {
            $threw = $true
            $errMsg = $_.Exception.Message
        }
        if (-not $threw) {
            throw "$Name succeeded when failure was expected."
        }
        $outText = ($out -join "`n")
        if ($outText -notmatch [regex]::Escape($ExpectedPrefix) -or $outText -match 'leaked-secret') {
            throw "$Name emitted unexpected output: $outText"
        }
        if ($errMsg -match 'null-valued expression') {
            throw "$Name hit null-reference error instead of fail-closed marker: $errMsg"
        }
        Write-Output "PASS: $Name"
    }

    Assert-RuntimeProbeFailure -Name 'mountinfo probe failure emits fixed fail marker' -FailingOperation 'read-only PostgreSQL data mountinfo inspection' -ExpectedPrefix '[FAIL] Actual live data mount: mountinfo probe failed'
    Assert-RuntimeProbeFailure -Name 'PID 1 command probe failure emits fixed fail marker' -FailingOperation 'PID 1 command check' -ExpectedPrefix '[FAIL] PostgreSQL process command: probe failed'
    Assert-RuntimeProbeFailure -Name 'null PID 1 command fails closed cleanly' -FailingOperation 'PID 1 command check' -ExpectedPrefix '[FAIL] PostgreSQL process command: missing' -ReturnNullInsteadOfThrow
    Assert-RuntimeProbeFailure -Name 'null SQL identity fails closed cleanly' -FailingOperation 'actual PostgreSQL storage identity' -ExpectedPrefix '[FAIL] PostgreSQL storage identity: missing SQL evidence' -ReturnNullInsteadOfThrow

    $rawDiag = "error connecting postgresql+psycopg://admin:verysecret@127.0.0.1:5432/fynd password=verysecret token: `"tok123`" DATABASE_URL=postgresql://a:b@host/db"
    $redacted = ConvertTo-SafeRuntimeDiagnostic -Text $rawDiag
    if ($redacted -match 'verysecret|tok123|a:b@host') {
        throw "Diagnostic redaction leaked secret material: $redacted"
    }
    if ($redacted -notmatch 'postgresql://<redacted>' -or $redacted -notmatch 'password=<redacted>' -or $redacted -notmatch 'DATABASE_URL=<redacted>') {
        throw "Diagnostic redaction did not apply expected placeholders: $redacted"
    }
    Write-Output 'PASS: diagnostic redaction strips URIs, passwords, tokens, and DATABASE_URL'
}
finally {
    $env:FYND_TEST_PG_HOST_PORT = $savedPort
    $env:DOCKER_HOST = $savedDockerHost
}

Write-Output 'All offline mountinfo tests passed.'
