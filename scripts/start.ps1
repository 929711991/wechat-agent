# start.ps1 — Start wechat-agent
param()

$ErrorActionPreference = "Stop"

$ProjectDir = "D:\workspace_agent\wechat-agent"
Set-Location $ProjectDir

$PythonExe = Join-Path $ProjectDir ".venv\Scripts\python.exe"

if (-not (Test-Path $PythonExe)) {
    Write-Host "ERROR: Virtual environment not found. Run .\scripts\install.ps1 first." -ForegroundColor Red
    exit 1
}

$MainPy = Join-Path $ProjectDir "main.py"
if (-not (Test-Path $MainPy)) {
    Write-Host "ERROR: main.py not found at $MainPy" -ForegroundColor Red
    exit 1
}

Write-Host "=== Starting wechat-agent ===" -ForegroundColor Cyan
Write-Host "Working directory: $ProjectDir"

# Run main.py
& $PythonExe $MainPy
$exitCode = $LASTEXITCODE

if ($exitCode -ne 0) {
    Write-Host "wechat-agent exited with code $exitCode" -ForegroundColor Red
    exit $exitCode
}

Write-Host "wechat-agent stopped." -ForegroundColor Cyan
