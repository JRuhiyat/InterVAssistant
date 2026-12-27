<#
.SYNOPSIS
    Sets up a Windows virtual environment, installs dependencies, and launches copilot-lite.

.DESCRIPTION
    README - Running copilot-lite from Windows PowerShell (Windows 11 host):
    1. Open Windows PowerShell in this project folder, e.g.:
           cd "D:\_Projects\Vibe Code AI\AgenticInterview"
       (Or if stored inside WSL: cd "\\wsl.localhost\<DistroName>\path\to\copilot-lite")
    2. If PowerShell blocks script execution, allow it for the current session:
           Set-ExecutionPolicy -Scope Process -ExecutionPolicy Bypass
    3. Run this helper script:
           .\run_windows.ps1
    4. Providers (configure in config.json):
       - ollama : Start Ollama locally and pull qwen2.5-coder:7b
                  (ollama pull qwen2.5-coder:7b)
       - gemini : Replace YOUR_GEMINI_API_KEY in config.json with your API key
       - custom : Point "url" to any OpenAI-compatible streaming endpoint
    5. Speech-to-Text (Phase 2):
       - Replace YOUR_DEEPGRAM_API_KEY in config.json under stt.deepgram.api_key.
       - Click "Listen" in the header bar to capture default Windows WASAPI loopback audio.
       - Click "Answer Last" to send the rolling transcript buffer to the active LLM.
    6. Tips:
       - Edit profiles\backend.md at any time; changes hot-reload on the next request.
       - Set "stealth_mode": true in config.json to exclude the overlay from screen
         capture via Win32 SetWindowDisplayAffinity (WDA_EXCLUDEFROMCAPTURE).
#>

$ErrorActionPreference = "Stop"
Set-Location -Path $PSScriptRoot

function Get-SystemPython {
    if (Get-Command py -ErrorAction SilentlyContinue) {
        return @("py", "-3")
    }
    if (Get-Command python -ErrorAction SilentlyContinue) {
        return @("python")
    }
    throw "Python 3 was not found on PATH. Install Python 3.10+ for Windows and try again."
}

$venvDir = Join-Path $PSScriptRoot ".venv"
$activateScript = Join-Path $venvDir "Scripts\Activate.ps1"
$venvPython = Join-Path $venvDir "Scripts\python.exe"

if (-not (Test-Path $venvPython)) {
    Write-Host "[copilot-lite] Creating Windows virtual environment in .venv..." -ForegroundColor Cyan
    $pyCmd = Get-SystemPython
    $exe = $pyCmd[0]
    $pyArgs = @()
    if ($pyCmd.Length -gt 1) {
        $pyArgs = $pyCmd[1..($pyCmd.Length - 1)]
    }
    & $exe @pyArgs -m venv $venvDir
}

if (Test-Path $activateScript) {
    . $activateScript
} else {
    throw "Virtual environment activation script not found at $activateScript"
}

Write-Host "[copilot-lite] Installing requirements..." -ForegroundColor Cyan
& $venvPython -m pip install --disable-pip-version-check --quiet -r (Join-Path $PSScriptRoot "requirements.txt")

Write-Host "[copilot-lite] Launching overlay..." -ForegroundColor Green
& $venvPython (Join-Path $PSScriptRoot "main.py")
