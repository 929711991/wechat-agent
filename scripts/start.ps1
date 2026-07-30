# Start wechat-agent from any working directory.
[CmdletBinding()]
param(
    [switch]$SkipOllamaStart
)

$ErrorActionPreference = "Stop"
[Console]::OutputEncoding = [System.Text.UTF8Encoding]::new($false)

$ProjectDir = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path
$PythonExe = Join-Path $ProjectDir ".venv\Scripts\python.exe"
$MainPy = Join-Path $ProjectDir "main.py"
$LockFile = Join-Path $ProjectDir "data\instance.lock"
$LogFile = Join-Path $ProjectDir "logs\app.log"
$OllamaUrl = "http://127.0.0.1:11434/api/tags"

Set-Location $ProjectDir

if (-not (Test-Path -LiteralPath $PythonExe)) {
    Write-Host "ERROR: Python virtual environment was not found." -ForegroundColor Red
    Write-Host "Run: powershell -ExecutionPolicy Bypass -File .\scripts\install.ps1"
    exit 1
}

if (-not (Test-Path -LiteralPath $MainPy)) {
    Write-Host "ERROR: main.py was not found: $MainPy" -ForegroundColor Red
    exit 1
}

# Exit successfully when the agent is already running.
if (Test-Path -LiteralPath $LockFile) {
    $lockPidText = Get-Content -LiteralPath $LockFile -ErrorAction SilentlyContinue |
        Select-Object -First 1
    if ($lockPidText -match "^\d+$") {
        $runningProcess = Get-Process -Id ([int]$lockPidText) -ErrorAction SilentlyContinue
        if ($null -ne $runningProcess) {
            Write-Host "wechat-agent is already running (PID $lockPidText)." -ForegroundColor Green
            Write-Host "Log: $LogFile"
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
            Write-Host "Starting Ollama..." -ForegroundColor Yellow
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
        Write-Host "WARNING: Ollama is unavailable; automatic replies cannot be generated." -ForegroundColor Yellow
        Write-Host "Start Ollama and make sure model qwen3.5:4b is installed."
    }
}

$wechatProcess = Get-Process -Name "Weixin", "WeChat" -ErrorAction SilentlyContinue |
    Select-Object -First 1
if ($null -eq $wechatProcess) {
    Write-Host "WARNING: WeChat is not running." -ForegroundColor Yellow
    Write-Host "Open and sign in to WeChat before starting the agent."
}

Write-Host "========================================" -ForegroundColor Cyan
Write-Host "Starting wechat-agent" -ForegroundColor Cyan
Write-Host "Project: $ProjectDir"
Write-Host "Log: $LogFile"
Write-Host "Stop: close this window or press Ctrl+C"
Write-Host "========================================" -ForegroundColor Cyan

$env:PYTHONUTF8 = "1"
& $PythonExe -u $MainPy
$exitCode = $LASTEXITCODE

if ($exitCode -ne 0) {
    Write-Host "wechat-agent exited with code $exitCode." -ForegroundColor Red
    Write-Host "Check the log: $LogFile"
    exit $exitCode
}

Write-Host "wechat-agent stopped." -ForegroundColor Cyan
