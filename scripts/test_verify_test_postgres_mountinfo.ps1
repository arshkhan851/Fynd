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

Write-Output 'All offline mountinfo tests passed.'
