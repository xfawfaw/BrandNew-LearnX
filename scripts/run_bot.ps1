<#
.SYNOPSIS
    Creates/activates .venv, installs requirements, and starts BrandNew-LearningX VIP copier in foreground.
#>
$ErrorActionPreference = "Stop"

$ProjectRoot = Split-Path -Parent $PSScriptRoot
Set-Location $ProjectRoot

if (-not (Test-Path ".env")) {
    Copy-Item ".env.example" ".env"
    Write-Host "Created .env from .env.example. Fill in TELEGRAM_API_ID, TELEGRAM_API_HASH, VIP_G*_CHAT_ID, TELEGRAM_BOT_TOKEN, and TELEGRAM_ALLOWED_USER_IDS first." -ForegroundColor Yellow
    exit 1
}

$VenvPython = Join-Path $ProjectRoot ".venv\Scripts\python.exe"
if (-not (Test-Path $VenvPython)) {
    Write-Host "Creating Python 3.14 virtual environment (.venv)..."
    py -3.14 -m venv .venv
    & $VenvPython -m pip install --upgrade pip
    & $VenvPython -m pip install -r requirements.txt
}

$StopScript = Join-Path $PSScriptRoot "stop_bot.ps1"
if (Test-Path $StopScript) {
    & $StopScript
}

Write-Host "Starting BrandNew-LearningX VIP Copier..." -ForegroundColor Green
& $VenvPython -m src.brandnew_vip.main
