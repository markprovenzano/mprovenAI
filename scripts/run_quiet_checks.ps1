<#
.SYNOPSIS
Windows PowerShell wrapper for scripts/quiet_checks.py.
Runs deterministic gates, unittest -q with coverage, and linters with compact pass/fail tails.
Pass -Fast for quick local iteration, -Serial for single-process tests, -Workers N, or -ShardTimeout S.
#>
param(
    [switch]$Fast,
    [switch]$Serial,
    [int]$Workers = 0,
    [int]$ShardTimeout = 0,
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
if ($Serial) {
    $PyArgs += "--serial"
}
if ($Workers -gt 0) {
    $PyArgs += @("--workers", "$Workers")
}
if ($ShardTimeout -gt 0) {
    $PyArgs += @("--shard-timeout", "$ShardTimeout")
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
