param()

Set-StrictMode -Version Latest
. (Join-Path $PSScriptRoot 'bounded-process.ps1')

$repoRoot = Split-Path -Parent $PSScriptRoot
$apiRoot = Join-Path $repoRoot 'apps\api'
$testsRoot = Join-Path $apiRoot 'tests'
$python = Join-Path $apiRoot '.venv\Scripts\python.exe'

function ConvertTo-SafeDiagnostic {
    param([AllowNull()][string]$Text)

    if ($null -eq $Text) {
        return ''
    }
    $safe = $Text
    foreach ($value in @($env:DATABASE_URL, $env:FYND_TEST_PG_PASSWORD)) {
        if (-not [string]::IsNullOrEmpty($value)) {
            $safe = $safe.Replace($value, '<redacted>')
        }
    }
    if (-not [string]::IsNullOrEmpty($env:FYND_TEST_PG_PASSWORD)) {
        $encodedPassword = [Uri]::EscapeDataString($env:FYND_TEST_PG_PASSWORD)
        if ($encodedPassword) {
            $safe = $safe.Replace($encodedPassword, '<redacted>')
        }
    }
    $safe = $safe -replace '(?i)postgres(?:ql)?(?:\+[^:/\s]+)?://[^\s"'']+', 'postgresql://<redacted>'
    $safe = $safe -replace '(?i)(password|passwd|pwd|token|secret)\s*[:=]\s*\S+', '$1=<redacted>'
    $safe = $safe -replace '(?i)DATABASE_URL\s*[:=]\s*\S+', 'DATABASE_URL=<redacted>'
    if ($safe.Length -gt 1200) {
        $safe = $safe.Substring(0, 1200) + '…'
    }
    return $safe.Trim()
}

if (-not (Test-Path -LiteralPath $python -PathType Leaf)) {
    throw "Python interpreter/module invocation failure: project virtual-environment interpreter not found at $python"
}

$pythonCode = @'
import os, sys
from pathlib import Path
sys.path.insert(0, str(Path.cwd().parent))
try:
    from integration_database_guard import validate_database_target
except BaseException as exc:
    print('FYND_TARGET_CHECK:IMPORT_FAILURE:' + type(exc).__name__ + ': ' + str(exc), file=sys.stderr)
    sys.exit(70)
try:
    validate_database_target(os.environ.get('DATABASE_URL'), None, os.environ.get('FYND_TEST_PG_SERVER_ADDR'), os.environ.get('FYND_TEST_PG_HOST_PORT'))
except RuntimeError as exc:
    print('FYND_TARGET_CHECK:VALIDATION_REJECTED:' + str(exc), file=sys.stderr)
    sys.exit(71)
except BaseException as exc:
    print('FYND_TARGET_CHECK:UNEXPECTED_EXCEPTION:' + type(exc).__name__ + ': ' + str(exc), file=sys.stderr)
    sys.exit(72)
print('FYND_TARGET_CHECK:PASS')
'@

$startInfo = [System.Diagnostics.ProcessStartInfo]::new()
$startInfo.FileName = $python
# The embedded code intentionally contains no double quotes, so this quoting is
# compatible with Windows PowerShell's native process argument parsing.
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
        if (-not $process.Start()) {
            throw 'Python process did not start.'
        }
    }
    catch {
        throw ("Python interpreter invocation failure: " + (ConvertTo-SafeDiagnostic $_.Exception.Message))
    }

    $stdoutTask = $process.StandardOutput.ReadToEndAsync()
    $stderrTask = $process.StandardError.ReadToEndAsync()
    $process.StandardInput.Write($pythonCode)
    $process.StandardInput.Close()
    Wait-FyndChildProcess -Process $process -StdoutTask $stdoutTask -StderrTask $stderrTask -TimeoutSeconds 30
    $stdout = $stdoutTask.GetAwaiter().GetResult()
    $stderr = $stderrTask.GetAwaiter().GetResult()
    $combined = "$stdout`n$stderr"
    $safeDiagnostic = ConvertTo-SafeDiagnostic $combined

    if ($process.ExitCode -eq 0 -and $combined -match '(?m)^FYND_TARGET_CHECK:PASS\s*$') {
        Write-Output 'Pure isolated database target validation: PASS (credentials suppressed).'
        return
    }
    if ($combined -match '(?m)^FYND_TARGET_CHECK:IMPORT_FAILURE:(.*)$') {
        throw ("Python module invocation failure: " + (ConvertTo-SafeDiagnostic $Matches[1]))
    }
    if ($combined -match '(?m)^FYND_TARGET_CHECK:VALIDATION_REJECTED:(.*)$') {
        throw ("Database target validation rejected the configuration: " + (ConvertTo-SafeDiagnostic $Matches[1]))
    }
    if ($combined -match '(?m)^FYND_TARGET_CHECK:UNEXPECTED_EXCEPTION:(.*)$') {
        throw ("Unexpected Python exception: " + (ConvertTo-SafeDiagnostic $Matches[1]))
    }

    if ($combined -match '(?i)SyntaxError|Traceback') {
        throw "Unexpected Python exception (exit $($process.ExitCode)): $safeDiagnostic"
    }
    if ($process.ExitCode -ne 0) {
        throw "Python interpreter/module invocation failure (exit $($process.ExitCode)): $safeDiagnostic"
    }
    throw "Python wrapper returned without a recognized result marker: $safeDiagnostic"
}
finally {
    $process.Dispose()
}
