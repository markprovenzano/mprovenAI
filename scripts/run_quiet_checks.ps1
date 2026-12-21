<#
.SYNOPSIS
Windows PowerShell wrapper for scripts/quiet_checks.py.
Runs deterministic gates, unittest -q with coverage, and linters with compact pass/fail tails.
#>
$ErrorActionPreference = "Stop"
$RepoRoot = Split-Path -Parent $PSScriptRoot
$VenvPython = Join-Path $RepoRoot ".venv\Scripts\python.exe"
$PythonExe = if (Test-Path $VenvPython) { $VenvPython } else { "python" }

$env:PYTHONPATH = Join-Path $RepoRoot "src"
$env:PYTHONUTF8 = "1"

Push-Location $RepoRoot
try {
    & $PythonExe (Join-Path $RepoRoot "scripts\quiet_checks.py") @args
    exit $LASTEXITCODE
}
finally {
    Pop-Location
}
