Set-StrictMode -Version Latest

# This helper bounds launcher termination and output draining only. taskkill's
# exit code is a termination attempt, not proof that descendants have exited.
# Callers that will clean up shared resources must run inside an outer Windows
# Job Object and verify that Job Object's active-process count reaches zero.
# Process.Start and native OS termination APIs themselves cannot be interrupted.
$script:FyndTerminationWaitMilliseconds = 5000

function Stop-FyndChildProcess {
    param([Parameter(Mandatory = $true)][System.Diagnostics.Process]$Process)
    # Windows PowerShell 5 has no Kill(entireProcessTree) overload. taskkill is
    # restricted to this child PID and descendants, never an image name. Its
    # exit code only confirms the request; the outer Job Object must verify exit.
    $info = [System.Diagnostics.ProcessStartInfo]::new()
    $info.FileName = Join-Path $env:SystemRoot 'System32\taskkill.exe'
    $info.Arguments = "/PID $($Process.Id) /T /F"
    $info.UseShellExecute = $false
    $info.CreateNoWindow = $true
    $info.RedirectStandardOutput = $true
    $info.RedirectStandardError = $true
    $killer = [System.Diagnostics.Process]::Start($info)
    try {
        $null = $killer.StandardOutput.ReadToEndAsync()
        $null = $killer.StandardError.ReadToEndAsync()
        if (-not $killer.WaitForExit($script:FyndTerminationWaitMilliseconds)) {
            $killer.Kill()
            throw 'Child termination command timed out; cleanup is unverified.'
        }
        if ($killer.ExitCode -ne 0) {
            throw 'Child termination request failed; descendant status is unverified.'
        }
        if (-not $Process.WaitForExit($script:FyndTerminationWaitMilliseconds)) {
            throw 'Child process did not exit after termination; cleanup is unverified.'
        }
    }
    finally { $killer.Dispose() }
}

function Wait-FyndChildProcess {
    # This function waits only for the launcher and its redirected output. It
    # never returns evidence that descendants exited; the caller's outer Job
    # Object is responsible for that independent check before resource cleanup.
    param(
        [Parameter(Mandatory = $true)][System.Diagnostics.Process]$Process,
        [Parameter(Mandatory = $true)]$StdoutTask,
        [Parameter(Mandatory = $true)]$StderrTask,
        [ValidateRange(1, 600)][int]$TimeoutSeconds = 30
    )
    if (-not $Process.WaitForExit($TimeoutSeconds * 1000)) {
        Stop-FyndChildProcess -Process $Process
        if (-not [System.Threading.Tasks.Task]::WaitAll(
            [System.Threading.Tasks.Task[]]@($StdoutTask, $StderrTask),
            $script:FyndTerminationWaitMilliseconds)) {
            throw 'Child output did not close after termination; cleanup is unverified.'
        }
        throw 'Child process exceeded its execution deadline; termination was requested but descendant exit is unverified.'
    }
    if (-not [System.Threading.Tasks.Task]::WaitAll(
        [System.Threading.Tasks.Task[]]@($StdoutTask, $StderrTask),
        $script:FyndTerminationWaitMilliseconds)) {
        try {
            Stop-FyndChildProcess -Process $Process
        }
        catch {
            throw 'Child output remained open and descendant termination was unverified.'
        }
        throw 'Child output remained open; descendant exit is unverified.'
    }
}
