<#
.SYNOPSIS
Windows PowerShell wrapper for scripts/quiet_checks.py.
Runs deterministic gates, unittest -q with coverage, and linters with compact pass/fail tails.
Pass -Fast for quick local iteration (gates, linters, and no-coverage targeted unittest).
#>
param(
    [switch]$Fast,
    [Parameter(ValueFromRemainingArguments = $true)]
    [string[]]$ForwardArgs
)
$ErrorActionPreference = "Stop"
$RepoRoot = Split-Path -Parent $PSScriptRoot
$VenvPython = Join-Path $RepoRoot ".venv\Scripts\python.exe"
$PythonExe = if (Test-Path $VenvPython) { $VenvPython } else { "python" }

$env:PYTHONPATH = Join-Path $RepoRoot "src"
$env:PYTHONUTF8 = "1"

$PyArgs = @()
if ($Fast) {
    $PyArgs += "--fast"
}
if ($ForwardArgs) {
    $PyArgs += $ForwardArgs
}

Push-Location $RepoRoot
try {
    & $PythonExe (Join-Path $RepoRoot "scripts\quiet_checks.py") @PyArgs
    exit $LASTEXITCODE
}
finally {
    Pop-Location
}
