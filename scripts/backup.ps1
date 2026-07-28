# backup.ps1 — Backup wechat-agent data
param(
    [switch]$DryRun = $false
)

$ErrorActionPreference = "Stop"

$ProjectDir = "D:\workspace_agent\wechat-agent"
$BackupsDir = Join-Path $ProjectDir "backups"
$Timestamp = Get-Date -Format "yyyyMMdd_HHmmss"
$BackupName = "wechat-agent-backup-$Timestamp"

New-Item -ItemType Directory -Path $BackupsDir -Force | Out-Null

$BackupPath = Join-Path $BackupsDir $BackupName
New-Item -ItemType Directory -Path $BackupPath -Force | Out-Null

Write-Host "=== wechat-agent Backup ===" -ForegroundColor Cyan
Write-Host "Backup destination: $BackupPath"

if ($DryRun) {
    Write-Host "[DRY RUN] Would backup:" -ForegroundColor Yellow
    Write-Host "  - $ProjectDir\data\wechat_agent.db"
    Write-Host "  - $ProjectDir\config.yaml"
    Write-Host "  - $ProjectDir\contacts.yaml"
    Write-Host "  - $ProjectDir\prompts\"
    Write-Host "  - $ProjectDir\knowledge\"
    exit 0
}

# Call Python backup logic
$PythonExe = Join-Path $ProjectDir ".venv\Scripts\python.exe"
if (Test-Path $PythonExe) {
    & $PythonExe -c @"
import sys
sys.path.insert(0, r'$ProjectDir')
from agent.database import backup_database
from agent.config import get_config, resolve_data_dir
import shutil
from pathlib import Path

config = get_config()
data_dir = resolve_data_dir(config)

# Backup SQLite DB
db_path = Path(config.storage.db_path)
if db_path.exists():
    backup_path = Path(r'$BackupPath') / 'wechat_agent.db'
    backup_database(db_path, backup_path)
    print(f'Backed up database: {backup_path}')
else:
    print(f'Database not found: {db_path}')

# Backup config files
for fname in ['config.yaml', 'contacts.yaml']:
    src = Path(r'$ProjectDir') / fname
    if src.exists():
        dst = Path(r'$BackupPath') / fname
        shutil.copy2(src, dst)
        print(f'Backed up: {fname}')

# Backup prompts and knowledge
for dname in ['prompts', 'knowledge']:
    src = Path(r'$ProjectDir') / dname
    if src.exists():
        dst = Path(r'$BackupPath') / dname
        if dst.exists():
            shutil.rmtree(dst)
        shutil.copytree(src, dst)
        print(f'Backed up: {dname}/')

print('Backup complete.')
"@
} else {
    # Fallback: manual file copy
    $dbPath = Join-Path $ProjectDir "data\wechat_agent.db"
    if (Test-Path $dbPath) {
        Copy-Item $dbPath (Join-Path $BackupPath "wechat_agent.db")
        Write-Host "Backed up: wechat_agent.db"
    }

    foreach ($f in @("config.yaml", "contacts.yaml")) {
        $src = Join-Path $ProjectDir $f
        if (Test-Path $src) {
            Copy-Item $src (Join-Path $BackupPath $f)
            Write-Host "Backed up: $f"
        }
    }
}

# Keep only last 7 backups
$backups = Get-ChildItem $BackupsDir -Directory | Where-Object { $_.Name -like "wechat-agent-backup-*" } | Sort-Object Name
if ($backups.Count -gt 7) {
    $toRemove = $backups | Select-Object -First ($backups.Count - 7)
    foreach ($old in $toRemove) {
        Remove-Item $old.FullName -Recurse -Force
        Write-Host "Removed old backup: $($old.Name)" -ForegroundColor DarkGray
    }
}

Write-Host ""
Write-Host "Backup complete: $BackupPath" -ForegroundColor Green
