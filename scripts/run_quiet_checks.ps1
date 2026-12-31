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

function Resolve-VenvPython {
    param([string]$Root)
    $localVenv = Join-Path $Root ".venv\Scripts\python.exe"
    if (Test-Path $localVenv -PathType Leaf) {
        return $localVenv
    }
    $gitMarker = Join-Path $Root ".git"
    if (Test-Path $gitMarker -PathType Leaf) {
        $raw = (Get-Content -Path $gitMarker -Raw).Trim()
        if ($raw -match '^gitdir:\s*(.+)$') {
            $gitDir = $Matches[1].Trim()
            if (-not [System.IO.Path]::IsPathRooted($gitDir)) {
                $gitDir = [System.IO.Path]::GetFullPath((Join-Path $Root $gitDir))
            }
            $commonFile = Join-Path $gitDir "commondir"
            $commonGit = $null
            if (Test-Path $commonFile -PathType Leaf) {
                $relCommon = (Get-Content -Path $commonFile -Raw).Trim()
                if ($relCommon) {
                    $commonGit = [System.IO.Path]::GetFullPath((Join-Path $gitDir $relCommon))
                }
            }
            elseif ((Split-Path -Leaf (Split-Path -Parent $gitDir)) -eq "worktrees") {
                $commonGit = Split-Path -Parent (Split-Path -Parent $gitDir)
            }
            if ($commonGit) {
                $commonRoot = Split-Path -Parent $commonGit
                $commonVenv = Join-Path $commonRoot ".venv\Scripts\python.exe"
                if (Test-Path $commonVenv -PathType Leaf) {
                    return $commonVenv
                }
            }
        }
    }
    return "python"
}

$PythonExe = Resolve-VenvPython -Root $RepoRoot
if (Test-Path $PythonExe -PathType Leaf) {
    $VenvScripts = Split-Path -Parent $PythonExe
    if (-not $env:PATH) {
        $env:PATH = $VenvScripts
    }
    elseif (-not ($env:PATH.Split(';') | Select-Object -First 1).TrimEnd('\').Equals($VenvScripts.TrimEnd('\'), [System.StringComparison]::OrdinalIgnoreCase)) {
        $env:PATH = "$VenvScripts;$env:PATH"
    }
}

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
