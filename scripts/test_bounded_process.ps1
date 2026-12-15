param(
    [switch]$TestDescendantTimeout,
    [switch]$TestDescendantOutlivesRoot,
    [switch]$Worker,
    [switch]$Descendant,
    [switch]$RootExitWorker,
    [string]$PidFile
)

Set-StrictMode -Version Latest
. (Join-Path $PSScriptRoot 'bounded-process.ps1')

function ConvertTo-TestNativeArgument {
    param([Parameter(Mandatory = $true)][string]$Value)
    '"' + $Value.Replace('"', '\"') + '"'
}

if ($Descendant) {
    [System.IO.File]::WriteAllText($PidFile, [string]$PID)
    Start-Sleep -Seconds 60
    exit 0
}

if ($Worker) {
    $info = [System.Diagnostics.ProcessStartInfo]::new()
    $info.FileName = Join-Path $PSHOME 'powershell.exe'
    $childArguments = @('-NoProfile', '-NonInteractive', '-File', $PSCommandPath, '-Descendant', '-PidFile', $PidFile)
    $info.Arguments = (($childArguments | ForEach-Object { ConvertTo-TestNativeArgument $_ }) -join ' ')
    $info.UseShellExecute = $false
    $info.CreateNoWindow = $true
    $child = [System.Diagnostics.Process]::Start($info)
    Start-Sleep -Seconds 60
    exit 0
}

if ($RootExitWorker) {
    $info = [System.Diagnostics.ProcessStartInfo]::new()
    $info.FileName = Join-Path $PSHOME 'powershell.exe'
    $childArguments = @('-NoProfile', '-NonInteractive', '-File', $PSCommandPath, '-Descendant', '-PidFile', $PidFile)
    $info.Arguments = (($childArguments | ForEach-Object { ConvertTo-TestNativeArgument $_ }) -join ' ')
    $info.UseShellExecute = $false
    $info.CreateNoWindow = $true
    $null = [System.Diagnostics.Process]::Start($info)
    $deadline = [DateTime]::UtcNow.AddSeconds(5)
    while (-not (Test-Path -LiteralPath $PidFile) -and [DateTime]::UtcNow -lt $deadline) {
        Start-Sleep -Milliseconds 25
    }
    if (-not (Test-Path -LiteralPath $PidFile)) { exit 2 }
    exit 0
}

if ($TestDescendantOutlivesRoot) {
    $directory = Join-Path ([System.IO.Path]::GetTempPath()) ('fynd-bounded-root-exit-' + [guid]::NewGuid().ToString('N'))
    $null = New-Item -ItemType Directory -Path $directory
    $pidFilePath = Join-Path $directory 'descendant.pid'
    $root = $null
    $descendantId = $null
    try {
        $info = [System.Diagnostics.ProcessStartInfo]::new()
        $info.FileName = Join-Path $PSHOME 'powershell.exe'
        $childArguments = @('-NoProfile', '-NonInteractive', '-File', $PSCommandPath, '-RootExitWorker', '-PidFile', $pidFilePath)
        $info.Arguments = (($childArguments | ForEach-Object { ConvertTo-TestNativeArgument $_ }) -join ' ')
        $info.UseShellExecute = $false
        $info.CreateNoWindow = $true
        $info.RedirectStandardOutput = $true
        $info.RedirectStandardError = $true
        $root = [System.Diagnostics.Process]::Start($info)
        $stdout = $root.StandardOutput.ReadToEndAsync()
        $stderr = $root.StandardError.ReadToEndAsync()
        $waitError = $null
        try {
            Wait-FyndChildProcess -Process $root -StdoutTask $stdout -StderrTask $stderr -TimeoutSeconds 10
        }
        catch {
            $waitError = $_.Exception.Message
        }
        if (-not $root.HasExited) {
            throw 'Launcher completion was not established.'
        }
        if (-not $waitError -or $waitError -notlike '*unverified*') {
            throw "Helper failed without an unverified-descendant diagnostic: $waitError"
        }
        if (-not (Test-Path -LiteralPath $pidFilePath)) { throw 'Descendant did not start.' }
        $descendantId = [int][System.IO.File]::ReadAllText($pidFilePath)
        if (-not (Get-Process -Id $descendantId -ErrorAction SilentlyContinue)) {
            throw 'Test descendant exited before the unverified state was observed.'
        }
        Write-Output 'PASS: helper fails closed while a descendant keeps output handles open.'
    }
    finally {
        if ($descendantId -and (Get-Process -Id $descendantId -ErrorAction SilentlyContinue)) {
            $null = & (Join-Path $env:SystemRoot 'System32\taskkill.exe') /PID $descendantId /T /F
            $deadline = [DateTime]::UtcNow.AddSeconds(5)
            while ([DateTime]::UtcNow -lt $deadline -and (Get-Process -Id $descendantId -ErrorAction SilentlyContinue)) {
                Start-Sleep -Milliseconds 50
            }
            if (Get-Process -Id $descendantId -ErrorAction SilentlyContinue) {
                Stop-Process -Id $descendantId -Force -ErrorAction SilentlyContinue
                Start-Sleep -Milliseconds 100
            }
            if (Get-Process -Id $descendantId -ErrorAction SilentlyContinue) {
                throw 'Test cleanup could not verify the descendant exited.'
            }
        }
        if ($root) { $root.Dispose() }
        if (Test-Path -LiteralPath $directory) { Remove-Item -LiteralPath $directory -Recurse -Force }
    }
}

if ($TestDescendantTimeout) {
    $directory = Join-Path ([System.IO.Path]::GetTempPath()) ('fynd-bounded-' + [guid]::NewGuid().ToString('N'))
    $null = New-Item -ItemType Directory -Path $directory
    $pidFilePath = Join-Path $directory 'descendant.pid'
    $parent = $null
    $descendantId = $null
    try {
        $info = [System.Diagnostics.ProcessStartInfo]::new()
        $info.FileName = Join-Path $PSHOME 'powershell.exe'
        $childArguments = @('-NoProfile', '-NonInteractive', '-File', $PSCommandPath, '-Worker', '-PidFile', $pidFilePath)
        $info.Arguments = (($childArguments | ForEach-Object { ConvertTo-TestNativeArgument $_ }) -join ' ')
        $info.UseShellExecute = $false
        $info.CreateNoWindow = $true
        $info.RedirectStandardOutput = $true
        $info.RedirectStandardError = $true
        $parent = [System.Diagnostics.Process]::Start($info)
        $stdout = $parent.StandardOutput.ReadToEndAsync()
        $stderr = $parent.StandardError.ReadToEndAsync()
        try {
            Wait-FyndChildProcess -Process $parent -StdoutTask $stdout -StderrTask $stderr -TimeoutSeconds 1
            throw 'Expected the bounded process helper to time out.'
        }
        catch {
            if ($_.Exception.Message -notlike '*termination was requested but descendant exit is unverified*') { throw }
        }
        if (-not $parent.HasExited) {
            throw 'Timed-out parent process was not reaped.'
        }
        if (-not (Test-Path -LiteralPath $pidFilePath)) {
            throw 'Descendant did not start before timeout.'
        }
        $descendantId = [int][System.IO.File]::ReadAllText($pidFilePath)
        $deadline = [DateTime]::UtcNow.AddSeconds(5)
        while ([DateTime]::UtcNow -lt $deadline -and (Get-Process -Id $descendantId -ErrorAction SilentlyContinue)) {
            Start-Sleep -Milliseconds 50
        }
        if (Get-Process -Id $descendantId -ErrorAction SilentlyContinue) {
            throw 'Timed-out descendant process remained alive.'
        }
        Write-Output 'Bounded process timeout and descendant termination passed.'
    }
    finally {
        if ($parent -and -not $parent.HasExited) {
            try { Stop-FyndChildProcess -Process $parent } catch { }
        }
        if ($descendantId -and (Get-Process -Id $descendantId -ErrorAction SilentlyContinue)) {
            $null = & (Join-Path $env:SystemRoot 'System32\taskkill.exe') /PID $descendantId /T /F
        }
        if (Test-Path -LiteralPath $directory) {
            Remove-Item -LiteralPath $directory -Recurse -Force
        }
        if ($parent) { $parent.Dispose() }
    }
}
