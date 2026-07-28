# pause.ps1 — Pause wechat-agent analysis and sending
param()

$ErrorActionPreference = "Stop"

$ProjectDir = "D:\workspace_agent\wechat-agent"
$PauseFlag = Join-Path $ProjectDir "data\pause.flag"

if (Test-Path $PauseFlag) {
    Write-Host "wechat-agent is already paused." -ForegroundColor Yellow
    exit 0
}

New-Item -ItemType File -Path $PauseFlag -Force | Out-Null
$timestamp = Get-Date -Format "yyyy-MM-dd HH:mm:ss"
Set-Content -Path $PauseFlag -Value "Paused at: $timestamp" -Encoding UTF8

Write-Host "wechat-agent paused at $timestamp" -ForegroundColor Yellow
Write-Host "The agent will continue listening but stop analyzing and sending."
Write-Host "Run .\scripts\resume.ps1 to resume."
