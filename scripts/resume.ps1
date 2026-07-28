# resume.ps1 — Resume wechat-agent from pause
param()

$ErrorActionPreference = "Stop"

$ProjectDir = "D:\workspace_agent\wechat-agent"
$PauseFlag = Join-Path $ProjectDir "data\pause.flag"

if (-not (Test-Path $PauseFlag)) {
    Write-Host "wechat-agent is not paused." -ForegroundColor Yellow
    exit 0
}

Remove-Item $PauseFlag -Force
$timestamp = Get-Date -Format "yyyy-MM-dd HH:mm:ss"

Write-Host "wechat-agent resumed at $timestamp" -ForegroundColor Green
Write-Host "Note: Messages paused for more than 10 minutes may be marked as MANUAL."
