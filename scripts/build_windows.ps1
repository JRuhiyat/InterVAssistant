<#
.SYNOPSIS
    Build a native Windows executable for copilot-lite using PyInstaller.

.DESCRIPTION
    Run from native Windows PowerShell in the project root.
    Defaults to --onedir (faster startup, fewer AV false positives).
    Set $env:ONEFILE = "1" before running for a single-file executable.
#>

$ErrorActionPreference = "Stop"
$RepoRoot = Split-Path -Parent $PSScriptRoot
Set-Location -Path $RepoRoot

$VenvActivate = Join-Path $RepoRoot ".venv\Scripts\Activate.ps1"
if (Test-Path $VenvActivate) {
    Write-Host "[build] Activating .venv..." -ForegroundColor Cyan
    . $VenvActivate
}

$Python = if (Test-Path (Join-Path $RepoRoot ".venv\Scripts\python.exe")) {
    Join-Path $RepoRoot ".venv\Scripts\python.exe"
} else {
    "python"
}

Write-Host "[build] Installing runtime and build dependencies..." -ForegroundColor Cyan
& $Python -m pip install --disable-pip-version-check -r (Join-Path $RepoRoot "requirements.txt")
& $Python -m pip install --disable-pip-version-check -r (Join-Path $RepoRoot "requirements-dev.txt")

Write-Host "[build] Running PyInstaller..." -ForegroundColor Cyan
& $Python -m PyInstaller --noconfirm --clean (Join-Path $RepoRoot "copilot-lite.spec")

if ($env:ONEFILE -eq "1") {
    $OutPath = Join-Path $RepoRoot "dist\copilot-lite.exe"
} else {
    $OutPath = Join-Path $RepoRoot "dist\copilot-lite\copilot-lite.exe"
}
Write-Host "[build] Done! Output: $OutPath" -ForegroundColor Green
