# install.ps1 — Set up the wechat-agent environment
param()

$ErrorActionPreference = "Stop"

$ProjectDir = "D:\wechat-agent"
$VenvDir    = Join-Path $ProjectDir ".venv"
$PythonExe  = Join-Path $VenvDir "Scripts\python.exe"

Write-Host "=== wechat-agent Installer ===" -ForegroundColor Cyan
Write-Host "Project directory: $ProjectDir"

# Check Python 3.11+
$pyVersion = python --version 2>&1
if ($LASTEXITCODE -ne 0) {
    Write-Host "ERROR: Python not found in PATH. Install Python 3.11+ from python.org." -ForegroundColor Red
    exit 1
}
Write-Host "Python version: $pyVersion"

# Create virtual environment
if (-not (Test-Path $VenvDir)) {
    Write-Host "Creating virtual environment..."
    python -m venv $VenvDir
    Write-Host "Virtual environment created."
} else {
    Write-Host "Virtual environment already exists."
}

# Upgrade pip
Write-Host "Upgrading pip..."
& $PythonExe -m pip install --upgrade pip -q

# Install requirements
Write-Host "Installing dependencies..."
$reqFile = Join-Path $ProjectDir "requirements.txt"
if (-not (Test-Path $reqFile)) {
    Write-Host "ERROR: requirements.txt not found at $reqFile" -ForegroundColor Red
    exit 1
}
& $PythonExe -m pip install -r $reqFile -q
Write-Host "Dependencies installed."

# Check Ollama
Write-Host ""
Write-Host "Checking Ollama..." -ForegroundColor Yellow
try {
    $ollamaCheck = Invoke-RestMethod -Uri "http://127.0.0.1:11434/api/tags" -Method Get -TimeoutSec 5 -ErrorAction Stop
    $models = $ollamaCheck.models | ForEach-Object { $_.name }
    Write-Host "Ollama is running. Available models: $($models -join ', ')"
    if ($models -notcontains "qwen3.5:4b") {
        Write-Host "WARNING: Model 'qwen3.5:4b' not found. Run: ollama pull qwen3.5:4b" -ForegroundColor Yellow
    } else {
        Write-Host "Model qwen3.5:4b is available." -ForegroundColor Green
    }
} catch {
    Write-Host "WARNING: Ollama is not running or not accessible at http://127.0.0.1:11434" -ForegroundColor Yellow
    Write-Host "  Start Ollama and run: ollama pull qwen3.5:4b" -ForegroundColor Yellow
}

Write-Host ""
Write-Host "=== Installation complete ===" -ForegroundColor Cyan
Write-Host "Next steps:"
Write-Host "  1. Make sure WeChat desktop is installed and logged in"
Write-Host "  2. Configure contacts in contacts.yaml"
Write-Host "  3. Run: .\scripts\start.ps1"
