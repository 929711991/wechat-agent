# 从任意工作目录启动微信助手。
[CmdletBinding()]
param(
    [switch]$SkipOllamaStart,
    [switch]$Interactive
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
$PythonExe = Join-Path $ProjectDir ".venv\Scripts\python.exe"
$MainPy = Join-Path $ProjectDir "main.py"
$LockFile = Join-Path $ProjectDir "data\instance.lock"
$LogFile = Join-Path $ProjectDir "logs\app.log"
$OllamaUrl = "http://127.0.0.1:11434/api/tags"

Set-Location $ProjectDir

if (-not (Test-Path -LiteralPath $PythonExe)) {
    Write-Host "启动失败：没有找到 Python 虚拟环境。" -ForegroundColor Red
    Write-Host "请先在项目目录创建 .venv 并安装 requirements.txt 中的依赖。"
    Wait-ForUser
    exit 1
}

if (-not (Test-Path -LiteralPath $MainPy)) {
    Write-Host "启动失败：没有找到项目入口文件 main.py。" -ForegroundColor Red
    Write-Host "查找位置：$MainPy"
    Wait-ForUser
    exit 1
}

# 已经运行时不再重复启动。
if (Test-Path -LiteralPath $LockFile) {
    $lockPidText = Get-Content -LiteralPath $LockFile -ErrorAction SilentlyContinue |
        Select-Object -First 1
    if ($lockPidText -match "^\d+$") {
        $runningProcess = Get-Process -Id ([int]$lockPidText) -ErrorAction SilentlyContinue
        if ($null -ne $runningProcess) {
            Write-Host "微信助手已经在后台运行，不需要重复启动。" -ForegroundColor Green
            Write-Host "进程编号：$lockPidText"
            Write-Host "运行日志：$LogFile"
            Wait-ForUser
            exit 0
        }
    }
}

function Test-OllamaService {
    try {
        Invoke-RestMethod -Uri $OllamaUrl -Method Get -TimeoutSec 2 | Out-Null
        return $true
    }
    catch {
        return $false
    }
}

if (-not (Test-OllamaService)) {
    if (-not $SkipOllamaStart) {
        $ollamaCommand = Get-Command "ollama.exe" -ErrorAction SilentlyContinue
        $ollamaCandidates = @()
        if ($null -ne $ollamaCommand) {
            $ollamaCandidates += $ollamaCommand.Source
        }
        if ($env:LOCALAPPDATA) {
            $ollamaCandidates += Join-Path $env:LOCALAPPDATA "Programs\Ollama\ollama.exe"
        }
        $ollamaCandidates += "D:\soft\Ollama\ollama.exe"

        $OllamaExe = $ollamaCandidates |
            Where-Object { $_ -and (Test-Path -LiteralPath $_) } |
            Select-Object -First 1

        if ($OllamaExe) {
            Write-Host "正在启动本地模型服务 Ollama..." -ForegroundColor Yellow
            Start-Process -FilePath $OllamaExe -ArgumentList "serve" -WindowStyle Hidden
            $deadline = [DateTime]::UtcNow.AddSeconds(15)
            while (
                -not (Test-OllamaService) -and
                [DateTime]::UtcNow -lt $deadline
            ) {
                Start-Sleep -Milliseconds 500
            }
        }
    }

    if (-not (Test-OllamaService)) {
        Write-Host "提醒：Ollama 没有启动，暂时无法生成自动回复。" -ForegroundColor Yellow
        Write-Host "请启动 Ollama，并确认已经安装 qwen3.5:4b 模型。"
    }
}

$wechatProcess = Get-Process -Name "Weixin", "WeChat" -ErrorAction SilentlyContinue |
    Select-Object -First 1
if ($null -eq $wechatProcess) {
    Write-Host "提醒：没有检测到微信客户端。" -ForegroundColor Yellow
    Write-Host "请先打开并登录微信，否则助手将无法启动。"
}

Write-Host "========================================" -ForegroundColor Cyan
Write-Host "正在启动微信自动回复助手" -ForegroundColor Cyan
Write-Host "项目目录：$ProjectDir"
Write-Host "运行日志：$LogFile"
Write-Host "停止助手：关闭此窗口或按 Ctrl+C"
Write-Host "========================================" -ForegroundColor Cyan

$env:PYTHONUTF8 = "1"
& $PythonExe -u $MainPy
$exitCode = $LASTEXITCODE

if ($exitCode -ne 0) {
    Write-Host "微信助手启动失败或异常退出，错误码：$exitCode" -ForegroundColor Red
    Write-Host "请查看运行日志：$LogFile"
    Wait-ForUser
    exit $exitCode
}

Write-Host "微信助手已经停止。" -ForegroundColor Cyan
Wait-ForUser
