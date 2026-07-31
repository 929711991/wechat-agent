# 安全停止微信助手。
[CmdletBinding()]
param(
    [switch]$Interactive,
    [ValidateRange(3, 60)]
    [int]$TimeoutSeconds = 20
)

$ErrorActionPreference = "Stop"
[Console]::OutputEncoding = [System.Text.UTF8Encoding]::new($false)

function Wait-ForUser {
    if ($Interactive) {
        Write-Host ""
        Read-Host "按回车键关闭此窗口" | Out-Null
    }
}

$ProjectDir = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path
$LockFile = Join-Path $ProjectDir "data\instance.lock"
$StopFlag = Join-Path $ProjectDir "data\stop.flag"
$LogFile = Join-Path $ProjectDir "logs\app.log"
$OllamaPidFile = Join-Path $ProjectDir "data\ollama-owned.json"

Set-Location $ProjectDir

function Stop-OwnedOllama {
    if (-not (Test-Path -LiteralPath $OllamaPidFile)) {
        return $false
    }

    try {
        $ownership = Get-Content -LiteralPath $OllamaPidFile -Raw |
            ConvertFrom-Json -ErrorAction Stop
        $managedOllamaPid = [int]$ownership.pid
        $managedStartTime = [string]$ownership.start_time_utc
        $ollamaProcess = Get-Process -Id $managedOllamaPid -ErrorAction SilentlyContinue

        if (
            $null -eq $ollamaProcess -or
            $ollamaProcess.ProcessName -ne "ollama" -or
            $ollamaProcess.StartTime.ToUniversalTime().ToString("o") -ne $managedStartTime
        ) {
            Remove-Item -LiteralPath $OllamaPidFile -Force -ErrorAction SilentlyContinue
            return $false
        }

        Write-Host "正在关闭由微信助手启动的 Ollama..." -ForegroundColor Yellow
        Stop-Process -Id $managedOllamaPid -ErrorAction SilentlyContinue
        $ollamaProcess.WaitForExit(5000) | Out-Null
        if ($ollamaProcess.HasExited) {
            Write-Host "Ollama 已关闭。" -ForegroundColor Green
            return $true
        }

        Write-Host "提醒：Ollama 未能在 5 秒内关闭。" -ForegroundColor Yellow
        return $false
    }
    catch {
        Write-Host "提醒：无法确认或关闭由微信助手启动的 Ollama。" -ForegroundColor Yellow
        return $false
    }
    finally {
        Remove-Item -LiteralPath $OllamaPidFile -Force -ErrorAction SilentlyContinue
    }
}

if (-not (Test-Path -LiteralPath $LockFile)) {
    Write-Host "微信助手当前没有运行。" -ForegroundColor Yellow
    Stop-OwnedOllama | Out-Null
    Wait-ForUser
    exit 0
}

$lockPidText = Get-Content -LiteralPath $LockFile -ErrorAction SilentlyContinue |
    Select-Object -First 1
if ($lockPidText -notmatch "^\d+$") {
    Write-Host "停止失败：进程锁文件内容无效。" -ForegroundColor Red
    Write-Host "请查看：$LockFile"
    Wait-ForUser
    exit 1
}

$agentPid = [int]$lockPidText
$agentProcess = Get-Process -Id $agentPid -ErrorAction SilentlyContinue
if ($null -eq $agentProcess) {
    Remove-Item -LiteralPath $LockFile -Force -ErrorAction SilentlyContinue
    Write-Host "微信助手已经停止，残留的进程锁已清理。" -ForegroundColor Green
    Stop-OwnedOllama | Out-Null
    Wait-ForUser
    exit 0
}

Write-Host "正在安全停止微信助手，请稍候..." -ForegroundColor Yellow
Write-Host "进程编号：$agentPid"
Set-Content -LiteralPath $StopFlag -Value (Get-Date -Format "yyyy-MM-dd HH:mm:ss") -Encoding utf8

$deadline = [DateTime]::UtcNow.AddSeconds($TimeoutSeconds)
do {
    Start-Sleep -Milliseconds 250
    $agentProcess = Get-Process -Id $agentPid -ErrorAction SilentlyContinue
} while ($null -ne $agentProcess -and [DateTime]::UtcNow -lt $deadline)

if ($null -eq $agentProcess) {
    Remove-Item -LiteralPath $StopFlag -Force -ErrorAction SilentlyContinue
    Write-Host "微信助手已安全停止。" -ForegroundColor Green
    Write-Host "微信客户端仍然保持运行，不会被关闭。"
    Stop-OwnedOllama | Out-Null
    Wait-ForUser
    exit 0
}

Remove-Item -LiteralPath $StopFlag -Force -ErrorAction SilentlyContinue
Write-Host "停止超时：助手进程仍在运行，没有执行强制结束。" -ForegroundColor Red
Write-Host "请查看运行日志：$LogFile"
Wait-ForUser
exit 1
