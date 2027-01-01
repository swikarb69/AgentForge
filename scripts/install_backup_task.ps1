<#
.SYNOPSIS
    Idempotent installer for the AgentForge daily encrypted backup scheduled task.
.DESCRIPTION
    Targets the live production-mode Docker stack (agentforge-app SQLite DB+WAL,
    artifacts, workspaces, and Keycloak PostgreSQL) via scripts\live_docker_backup.py
    by default. Displays exact Windows Task Scheduler settings and requires explicit
    interactive confirmation before registering any task. Never stores encryption
    passphrases in task arguments and never wakes the laptop from sleep or alters
    power policies.
#>
[CmdletBinding(SupportsShouldProcess = $true)]
param(
    [string]$TaskName = "AgentForge-Daily-Encrypted-Backup",
    [string]$ScheduleTime = "02:30",
    [ValidateSet("LiveDocker", "HostDb")]
    [string]$TargetMode = "LiveDocker",
    [string]$AppContainer = "agentforge-app",
    [string]$PostgresContainer = "agentforge-kc-postgres-iso",
    [string]$RepoRoot = "D:\00. GITHUB\AgentForge",
    [string]$BackupDir = "F:\AgentForgeBackups",
    [string]$SourceDb = "D:\00. GITHUB\AgentForge\agentforge.db",
    [string]$KeyFile = "$env:USERPROFILE\.agentforge\backup.key",
    [string]$PythonExe = (Get-Command python -ErrorAction Stop).Source,
    [switch]$InspectOnly
)

$ErrorActionPreference = "Stop"

# 1. Check for existing conflicting tasks
$existing = Get-ScheduledTask -ErrorAction SilentlyContinue | Where-Object {
    $_.TaskName -eq $TaskName -or $_.TaskName -match "AgentForge.*Backup"
}
if ($existing) {
    Write-Output "Existing AgentForge backup task(s) detected:"
    $existing | Select-Object TaskName, TaskPath, State | Format-Table -AutoSize
}

if (-not (Test-Path $RepoRoot)) {
    throw "Repository root not found: $RepoRoot"
}

$backupRoot = Split-Path -Qualifier $BackupDir
if ($backupRoot -and -not (Test-Path "$backupRoot\")) {
    throw "Backup destination drive/root is unavailable: $BackupDir"
}

if ($TargetMode -eq "LiveDocker") {
    $scriptPath = Join-Path $RepoRoot "scripts\live_docker_backup.py"
    if (-not (Test-Path $scriptPath)) {
        throw "Live Docker backup script not found: $scriptPath"
    }
    if (-not ($AppContainer -match "^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$")) {
        throw "Invalid AppContainer name: $AppContainer"
    }
    if ($PostgresContainer -and -not ($PostgresContainer -match "^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$")) {
        throw "Invalid PostgresContainer name: $PostgresContainer"
    }
    # Build safe arguments targeting live Docker volumes + PostgreSQL (key file path only; NEVER pass secret values)
    $taskArgs = "`"$scriptPath`" --backup-dir `"$BackupDir`" --app-container `"$AppContainer`" --postgres-container `"$PostgresContainer`" --key-file `"$KeyFile`""
    $targetSummary = "LiveDocker ($AppContainer SQLite+WAL/artifacts/workspaces + $PostgresContainer PostgreSQL)"
} else {
    if (-not (Test-Path $SourceDb)) {
        throw "Source SQLite DB not found: $SourceDb"
    }
    $scriptPath = Join-Path $RepoRoot "scripts\backup_automation.py"
    if (-not (Test-Path $scriptPath)) {
        throw "Backup automation script not found: $scriptPath"
    }
    $taskArgs = "`"$scriptPath`" --source-db `"$SourceDb`" --backup-dir `"$BackupDir`" --key-file `"$KeyFile`""
    $targetSummary = "HostDb ($SourceDb)"
}

$action = $null
$trigger = $null
$settings = $null
$principal = $null

Write-Output "=== PROPOSED WINDOWS SCHEDULED TASK DEFINITION ==="
Write-Output "TaskName          : $TaskName"
Write-Output "TargetMode        : $TargetMode ($targetSummary)"
Write-Output "RunAs             : $env:USERNAME (Interactive, Limited / non-elevated)"
Write-Output "Schedule          : Daily at $ScheduleTime (WakeToRun=False, StartWhenAvailable=False)"
Write-Output "OverlapPolicy     : IgnoreNew (prevents overlapping backup runs)"
Write-Output "Execute           : $PythonExe"
Write-Output "Arguments         : $taskArgs"
Write-Output "WorkingDirectory  : $RepoRoot"
Write-Output "PowerPolicyImpact : None (does not wake system; skips if on battery)"
Write-Output "RetentionBehavior : Additive only (zero existing backup deletions)"

if ($InspectOnly -or $WhatIfPreference) {
    Write-Output "`nInspectOnly / WhatIf active: no Windows scheduled task registered."
    exit 0
}

$action = New-ScheduledTaskAction -Execute $PythonExe -Argument $taskArgs -WorkingDirectory $RepoRoot
$trigger = New-ScheduledTaskTrigger -Daily -At $ScheduleTime
$settings = New-ScheduledTaskSettingsSet `
    -MultipleInstances IgnoreNew `
    -AllowStartIfOnBatteries:$false `
    -DontStopIfGoingOnBatteries:$false `
    -ExecutionTimeLimit (New-TimeSpan -Hours 1) `
    -StartWhenAvailable:$false
$principal = New-ScheduledTaskPrincipal -UserId $env:USERNAME -LogonType Interactive -RunLevel Limited

if ($existing | Where-Object { $_.TaskName -eq $TaskName }) {
    Write-Output "Task '$TaskName' already exists. Uninstall first or inspect cleanly before replacing."
    exit 2
}

if (-not (Test-Path $KeyFile)) {
    throw "Required key file missing: $KeyFile. Create it (>=16 chars, owner-only ACL) before registering."
}

$confirm = Read-Host "Type YES to register scheduled task '$TaskName'"
if ($confirm -ne "YES") {
    Write-Output "Aborted by operator. No scheduled task registered."
    exit 1
}

Register-ScheduledTask `
    -TaskName $TaskName `
    -Action $action `
    -Trigger $trigger `
    -Settings $settings `
    -Principal $principal `
    -Description "AgentForge additive daily AES-256-GCM encrypted backup ($0 local operations)" | Out-Null

Write-Output "Registered scheduled task '$TaskName' cleanly."
