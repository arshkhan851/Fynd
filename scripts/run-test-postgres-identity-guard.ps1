Set-StrictMode -Version Latest
. (Join-Path $PSScriptRoot 'bounded-process.ps1')

function Get-IdentityGuardSensitiveValues {
    $values = @()
    foreach ($entry in Get-ChildItem Env:) {
        if ($entry.Name -match '(?i)(DATABASE_URL|PASSWORD|PASSWD|TOKEN|SECRET|CREDENTIAL|API_KEY|CONNECTION_STRING)') {
            if (-not [string]::IsNullOrEmpty($entry.Value)) {
                $values += $entry.Value
                if ($entry.Name -match '(?i)(PASSWORD|PASSWD)' -and $entry.Value.Length -gt 0) {
                    $values += [Uri]::EscapeDataString($entry.Value)
                }
            }
        }
    }
    return @($values | Sort-Object Length -Descending -Unique)
}

function ConvertTo-SafeIdentityGuardDiagnostic {
    param([AllowNull()][string]$Text)

    if ($null -eq $Text) { return '' }
    $safe = $Text
    foreach ($value in Get-IdentityGuardSensitiveValues) {
        if (-not [string]::IsNullOrEmpty($value)) {
            $safe = $safe.Replace($value, '<redacted>')
        }
    }
    $safe = $safe -replace '(?i)postgres(?:ql)?(?:\+[^:/\s]+)?://[^\s"'']+', 'postgresql://<redacted>'
    $safe = $safe -replace '(?i)\b(password|passwd|pwd|token|secret|api[_-]?key|credential)\b\s*[:=]\s*(?:"[^"]*"|''[^'']*''|\S+)', '$1=<redacted>'
    $safe = $safe -replace '(?i)DATABASE_URL\s*[:=]\s*\S+', 'DATABASE_URL=<redacted>'
    if ($safe.Length -gt 1600) { $safe = $safe.Substring(0, 1600) + '…' }
    return $safe.Trim()
}

function Format-IdentityGuardResult {
    param([Parameter(Mandatory = $true)]$Result)

    if ($Result.ExitCode -eq 0 -and "$($Result.Stdout)`n$($Result.Stderr)" -match '(?m)^FYND_GUARD:PASS\s*$') {
        return [pscustomobject]@{ ExitCode = 0; Report = 'Centralized read-only PostgreSQL identity guard: PASS (diagnostic output suppressed).' }
    }

    $combined = "$($Result.Stdout)`n$($Result.Stderr)"
    $category = 'Unexpected Python exception or unclassified guard failure'
    if ($combined -match '(?m)^FYND_GUARD:INVOCATION_FAILURE:(.*)$') {
        $category = 'Python/module invocation failure'
    }
    elseif ($combined -match '(?m)^FYND_GUARD:GUARD_FAILURE:(.*)$') {
        $exceptionInfo = $Matches[1]
        if ($exceptionInfo -match 'Integration tests cannot verify isolated PostgreSQL identity') {
            $category = 'Live identity verification failed; the guard masks the underlying connection/check exception'
        }
        elseif ($exceptionInfo -match '(?i)RuntimeError|database target|FYND_TEST_PG_HOST_PORT|DATABASE_URL|server address') {
            $category = 'Database target/configuration validation failed'
        }
        else {
            $category = 'Unexpected Python exception during guard execution'
        }
    }
    elseif ($combined -match '(?i)ModuleNotFoundError|ImportError|SyntaxError|python(?:\.exe)?:.*not found') {
        $category = 'Python/module invocation failure'
    }

    $diagnostic = ConvertTo-SafeIdentityGuardDiagnostic $combined
    if ([string]::IsNullOrWhiteSpace($diagnostic)) { $diagnostic = 'No stdout or stderr was produced.' }
    return [pscustomobject]@{
        ExitCode = if ($Result.ExitCode -ne 0) { $Result.ExitCode } else { 1 }
        Report = "Identity guard failed (exit $($Result.ExitCode)): $category`n$diagnostic"
    }
}

function Invoke-IdentityGuardProcess {
    $repoRoot = Split-Path -Parent $PSScriptRoot
    $apiRoot = Join-Path $repoRoot 'apps\api'
    $testsRoot = Join-Path $apiRoot 'tests'
    $python = Join-Path $apiRoot '.venv\Scripts\python.exe'
    if (-not (Test-Path -LiteralPath $python -PathType Leaf)) {
        return [pscustomobject]@{ ExitCode = 127; Stdout = ''; Stderr = "FYND_GUARD:INVOCATION_FAILURE:project virtual-environment interpreter not found ($python)" }
    }

    $pythonCode = @'
import sys
from pathlib import Path
# The process runs in apps/api/tests so the guard is importable; the guard
# also imports app.database from the API root.
sys.path.insert(0, str(Path.cwd().parent))
try:
    from integration_database_guard import guard_isolated_postgres_integration_tests
except BaseException as exc:
    print('FYND_GUARD:INVOCATION_FAILURE:' + type(exc).__name__ + ': ' + str(exc), file=sys.stderr)
    sys.exit(70)
try:
    guard_isolated_postgres_integration_tests()
except BaseException as exc:
    print('FYND_GUARD:GUARD_FAILURE:' + type(exc).__name__ + ': ' + str(exc), file=sys.stderr)
    sys.exit(1)
print('FYND_GUARD:PASS')
'@

    $startInfo = [System.Diagnostics.ProcessStartInfo]::new()
    $startInfo.FileName = $python
    $startInfo.Arguments = '-'
    $startInfo.WorkingDirectory = $testsRoot
    $startInfo.UseShellExecute = $false
    $startInfo.CreateNoWindow = $true
    $startInfo.RedirectStandardInput = $true
    $startInfo.RedirectStandardOutput = $true
    $startInfo.RedirectStandardError = $true
    $process = [System.Diagnostics.Process]::new()
    $process.StartInfo = $startInfo
    try {
        try {
            if (-not $process.Start()) { throw 'Process.Start returned false.' }
        }
        catch {
            return [pscustomobject]@{ ExitCode = 127; Stdout = ''; Stderr = "FYND_GUARD:INVOCATION_FAILURE:$($_.Exception.Message)" }
        }
        $stdoutTask = $process.StandardOutput.ReadToEndAsync()
        $stderrTask = $process.StandardError.ReadToEndAsync()
        $process.StandardInput.Write($pythonCode)
        $process.StandardInput.Close()
        Wait-FyndChildProcess -Process $process -StdoutTask $stdoutTask -StderrTask $stderrTask -TimeoutSeconds 30
        return [pscustomobject]@{
            ExitCode = $process.ExitCode
            Stdout = $stdoutTask.GetAwaiter().GetResult()
            Stderr = $stderrTask.GetAwaiter().GetResult()
        }
    }
    finally {
        $process.Dispose()
    }
}

if ($MyInvocation.InvocationName -ne '.') {
    $result = Format-IdentityGuardResult (Invoke-IdentityGuardProcess)
    if ($result.ExitCode -eq 0) { Write-Output $result.Report }
    else { [Console]::Error.WriteLine($result.Report) }
    exit $result.ExitCode
}
