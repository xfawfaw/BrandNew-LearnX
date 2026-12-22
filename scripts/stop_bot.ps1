<#
.SYNOPSIS
    Stops any running BrandNew-LearningX VIP Copier process on this Windows PC.
    Strictly matches brandnew_vip.main so EA-LearningX (python.src.main) is NEVER touched.
#>
$ErrorActionPreference = "SilentlyContinue"

$procs = Get-CimInstance Win32_Process | Where-Object {
    $_.Name -match "python" -and $_.CommandLine -match "brandnew_vip\.main"
}

if (-not $procs) {
    Write-Host "No running BrandNew-LearningX process found." -ForegroundColor Yellow
    exit 0
}

foreach ($p in $procs) {
    Stop-Process -Id $p.ProcessId -Force
    Write-Host "Stopped BrandNew-LearningX (PID $($p.ProcessId))." -ForegroundColor Green
}
