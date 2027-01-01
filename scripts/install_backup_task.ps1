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
    [string]$PythonExe = "",
    [switch]$SkipWellKnownPythonPaths,
    [switch]$InspectOnly
)

$ErrorActionPreference = "Stop"

function Test-AgentForgePythonCandidate {
    param(
        [Parameter(Mandatory = $true)]
        [string]$CandidatePath,
        [Parameter(Mandatory = $true)]
        [string]$RepositoryRoot
    )

    $trimmed = $CandidatePath.Trim()
    if (-not $trimmed) {
        return [pscustomobject]@{
            Ok     = $false
            Path   = $CandidatePath
            Reason = "Empty executable path."
        }
    }

    $resolvedPath = $trimmed
    try {
        if (-not (Test-Path -LiteralPath $resolvedPath -PathType Leaf)) {
            if ($trimmed -notmatch "[\\/]") {
                $cmd = Get-Command -Name $trimmed -CommandType Application -ErrorAction SilentlyContinue | Select-Object -First 1
                if ($cmd -and $cmd.Source -and (Test-Path -LiteralPath $cmd.Source -PathType Leaf)) {
                    $resolvedPath = $cmd.Source
                } else {
                    return [pscustomobject]@{
                        Ok     = $false
                        Path   = $trimmed
                        Reason = "Executable not found."
                    }
                }
            } else {
                return [pscustomobject]@{
                    Ok     = $false
                    Path   = $trimmed
                    Reason = "Executable file does not exist."
                }
            }
        }
        $resolvedPath = (Resolve-Path -LiteralPath $resolvedPath -ErrorAction Stop).Path
    } catch {
        return [pscustomobject]@{
            Ok     = $false
            Path   = $trimmed
            Reason = "Path inaccessible or invalid: $($_.Exception.Message)"
        }
    }

    if ($resolvedPath -match "\\Microsoft\\WindowsApps\\python[^\\]*\.exe$") {
        return [pscustomobject]@{
            Ok     = $false
            Path   = $resolvedPath
            Reason = "Windows Store App Execution Alias is not a supported runtime."
        }
    }

    $probeScript = @"
import os, sys
os.environ['AGENTFORGE_DISABLE_DOTENV'] = '1'
repo_root = sys.argv[1]
if repo_root and repo_root not in sys.path:
    sys.path.insert(0, repo_root)
import cryptography
import pydantic
snapshot_mod = os.path.join(repo_root, 'backend', 'app', 'core', 'docker_snapshot.py')
if os.path.isfile(snapshot_mod):
    import backend.app.core.backup_automation
    import backend.app.core.docker_snapshot
"@

    $safeRepoRoot = $RepositoryRoot.TrimEnd('\', '/')
    $psi = New-Object System.Diagnostics.ProcessStartInfo
    $psi.FileName = $resolvedPath
    $psi.Arguments = "-c `"$($probeScript -replace '"', '\"')`" `"$safeRepoRoot`""
    $psi.UseShellExecute = $false
    $psi.RedirectStandardOutput = $true
    $psi.RedirectStandardError = $true
    $psi.CreateNoWindow = $true

    try {
        $proc = [System.Diagnostics.Process]::Start($psi)
        if (-not $proc.WaitForExit(15000)) {
            try { $proc.Kill() } catch { }
            return [pscustomobject]@{
                Ok     = $false
                Path   = $resolvedPath
                Reason = "Python validation timed out after 15s."
            }
        }
        if ($proc.ExitCode -ne 0) {
            $errText = $proc.StandardError.ReadToEnd().Trim()
            $detail = if ($errText -match "ModuleNotFoundError:\s*No module named\s+'([^']+)'") {
                "missing required module '$($Matches[1])'"
            } else {
                "dependency check failed (exit=$($proc.ExitCode))"
            }
            return [pscustomobject]@{
                Ok     = $false
                Path   = $resolvedPath
                Reason = $detail
            }
        }
    } catch {
        return [pscustomobject]@{
            Ok     = $false
            Path   = $resolvedPath
            Reason = "Unable to execute interpreter: $($_.Exception.Message)"
        }
    }

    return [pscustomobject]@{
        Ok     = $true
        Path   = $resolvedPath
        Reason = "Validated runtime dependencies."
    }
}

function Resolve-AgentForgePython {
    param(
        [string]$ExplicitPythonExe = "",
        [Parameter(Mandatory = $true)]
        [string]$RepositoryRoot,
        [switch]$NoWellKnownPaths
    )

    if ($ExplicitPythonExe -and $ExplicitPythonExe.Trim()) {
        $explicitCheck = Test-AgentForgePythonCandidate -CandidatePath $ExplicitPythonExe -RepositoryRoot $RepositoryRoot
        if (-not $explicitCheck.Ok) {
            throw "Supplied -PythonExe failed validation ('$($explicitCheck.Path)'): $($explicitCheck.Reason). Pass a validated interpreter (e.g. -PythonExe C:\Users\<user>\anaconda3\python.exe or repo .venv\Scripts\python.exe)."
        }
        return [pscustomobject]@{
            Path   = $explicitCheck.Path
            Source = "Explicit (-PythonExe)"
        }
    }

    $rawCandidates = New-Object System.Collections.Generic.List[string]
    $rawCandidates.Add((Join-Path $RepositoryRoot ".venv\Scripts\python.exe"))
    $rawCandidates.Add((Join-Path $RepositoryRoot "venv\Scripts\python.exe"))

    if ($env:VIRTUAL_ENV) {
        $rawCandidates.Add((Join-Path $env:VIRTUAL_ENV "Scripts\python.exe"))
    }
    if ($env:CONDA_PYTHON_EXE) {
        $rawCandidates.Add($env:CONDA_PYTHON_EXE)
    }
    if ($env:CONDA_PREFIX) {
        $rawCandidates.Add((Join-Path $env:CONDA_PREFIX "python.exe"))
    }

    if (-not $NoWellKnownPaths) {
        $wellKnownRoots = @(
            $env:USERPROFILE,
            $env:LOCALAPPDATA,
            $env:ProgramData
        ) | Where-Object { $_ }
        foreach ($root in $wellKnownRoots) {
            foreach ($dist in @("anaconda3", "miniconda3", "mambaforge")) {
                $rawCandidates.Add((Join-Path $root "$dist\python.exe"))
            }
        }
    }

    $pathCommands = Get-Command -Name "python" -All -CommandType Application -ErrorAction SilentlyContinue
    foreach ($cmd in $pathCommands) {
        if ($cmd.Source) {
            $rawCandidates.Add($cmd.Source)
        }
    }

    $seen = New-Object 'System.Collections.Generic.HashSet[string]' ([System.StringComparer]::OrdinalIgnoreCase)
    $rejected = New-Object System.Collections.Generic.List[string]
    foreach ($candidate in $rawCandidates) {
        if (-not $candidate -or -not $candidate.Trim()) {
            continue
        }
        $normalized = $candidate.Trim()
        if (-not $seen.Add($normalized)) {
            continue
        }
        $check = Test-AgentForgePythonCandidate -CandidatePath $normalized -RepositoryRoot $RepositoryRoot
        if ($check.Ok) {
            return [pscustomobject]@{
                Path   = $check.Path
                Source = "Auto-validated"
            }
        }
        $rejected.Add("$($check.Path) ($($check.Reason))")
    }

    $checkedSummary = if ($rejected.Count -gt 0) {
        $rejected -join "; "
    } else {
        "none discovered"
    }
    throw "No validated Python executable with required AgentForge backup dependencies (cryptography, pydantic) was found. Checked: $checkedSummary. Supply a valid interpreter explicitly with -PythonExe."
}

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

$resolvedPython = Resolve-AgentForgePython `
    -ExplicitPythonExe $PythonExe `
    -RepositoryRoot $RepoRoot `
    -NoWellKnownPaths:$SkipWellKnownPythonPaths
$resolvedPythonExe = $resolvedPython.Path
$resolvedPythonSource = $resolvedPython.Source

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
Write-Output "Execute           : $resolvedPythonExe"
Write-Output "PythonResolution  : $resolvedPythonSource"
Write-Output "Arguments         : $taskArgs"
Write-Output "WorkingDirectory  : $RepoRoot"
Write-Output "PowerPolicyImpact : None (does not wake system; skips if on battery)"
Write-Output "RetentionBehavior : Additive only (zero existing backup deletions)"

if ($InspectOnly -or $WhatIfPreference) {
    Write-Output "`nInspectOnly / WhatIf active: no Windows scheduled task registered."
    exit 0
}

$action = New-ScheduledTaskAction -Execute $resolvedPythonExe -Argument $taskArgs -WorkingDirectory $RepoRoot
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
