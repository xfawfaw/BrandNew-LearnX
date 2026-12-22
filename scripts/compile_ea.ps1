<#
.SYNOPSIS
    Deploys JsonLite.mqh and EA_BrandNew_VIP.mq5 into your second MT5 terminal
    (defaults to "C:\Program Files\MetaTrader 5", isolated from Exness EA-LearningX)
    and compiles EA_BrandNew_VIP.ex5 using MetaEditor64.exe.
.PARAMETER TerminalHint
    Substring matching origin.txt of the target MT5 terminal. Default: "MetaTrader 5" (excluding EXNESS).
#>
param(
    [string]$TerminalHint = ""
)

$ErrorActionPreference = "Stop"

$ProjectRoot = Split-Path -Parent $PSScriptRoot
$TerminalRoot = Join-Path $env:APPDATA "MetaQuotes\Terminal"
$TargetDataDir = $null
$TargetInstall = $null

Get-ChildItem $TerminalRoot -Directory | ForEach-Object {
    $OriginFile = Join-Path $_.FullName "origin.txt"
    if (Test-Path $OriginFile) {
        $Origin = (Get-Content $OriginFile -Raw).Trim()
        if ($TerminalHint) {
            if ($Origin -like "*$TerminalHint*") {
                $TargetDataDir = $_.FullName
                $TargetInstall = $Origin
            }
        }
        else {
            # Default to non-EXNESS standalone MetaTrader 5 terminal to isolate from EA-LearningX
            if (($Origin -like "*MetaTrader 5") -and ($Origin -notlike "*EXNESS*")) {
                $TargetDataDir = $_.FullName
                $TargetInstall = $Origin
            }
        }
    }
}

if (-not $TargetDataDir) {
    throw "Could not find matching MT5 data folder under $TerminalRoot (hint='$TerminalHint')."
}

$MetaEditor = Join-Path $TargetInstall "MetaEditor64.exe"
if (-not (Test-Path $MetaEditor)) {
    throw "MetaEditor64.exe not found at: $MetaEditor"
}

$TargetIncludeDir = Join-Path $TargetDataDir "MQL5\Include"
$TargetExpertsDir = Join-Path $TargetDataDir "MQL5\Experts"
New-Item -ItemType Directory -Force -Path $TargetIncludeDir | Out-Null
New-Item -ItemType Directory -Force -Path $TargetExpertsDir | Out-Null

$SrcInclude = Join-Path $ProjectRoot "mql5\Include\JsonLite.mqh"
$SrcExpert  = Join-Path $ProjectRoot "mql5\Experts\EA_BrandNew_VIP.mq5"
$DstInclude = Join-Path $TargetIncludeDir "JsonLite.mqh"
$DstExpert  = Join-Path $TargetExpertsDir "EA_BrandNew_VIP.mq5"

Copy-Item $SrcInclude $DstInclude -Force
Copy-Item $SrcExpert  $DstExpert  -Force

$LogFile = Join-Path $ProjectRoot "mql5\compile.log"
if (Test-Path $LogFile) { Remove-Item $LogFile -Force }

Write-Host "Compiling with $MetaEditor -> $DstExpert" -ForegroundColor Cyan
& $MetaEditor "/compile:$DstExpert" "/log:$LogFile" | Out-Null
Start-Sleep -Seconds 2

$LogText = ""
if (Test-Path $LogFile) {
    $LogText = Get-Content $LogFile -Raw
    Write-Host $LogText
}

$Ex5Path = Join-Path $TargetExpertsDir "EA_BrandNew_VIP.ex5"
if (-not (Test-Path $Ex5Path)) {
    throw "Compilation failed: $Ex5Path was not generated."
}
if ($LogText -notmatch "Result:\s*0 errors") {
    throw "Compilation reported errors. Check $LogFile"
}

Write-Host "`nSUCCESS: Compiled EA ready at $Ex5Path" -ForegroundColor Green
