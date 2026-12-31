<#
.SYNOPSIS
    Safe removal script for the AgentForge daily encrypted backup scheduled task.
.DESCRIPTION
    Displays task details and requires interactive YES confirmation (or -Force)
    before unregistering the task. Does NOT delete any backup files or databases.
#>
[CmdletBinding(SupportsShouldProcess = $true)]
param(
    [string]$TaskName = "AgentForge-Daily-Encrypted-Backup",
    [switch]$Force
)

$ErrorActionPreference = "Stop"

$existing = Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue
if (-not $existing) {
    Write-Output "Scheduled task '$TaskName' is not currently registered."
    exit 0
}

Write-Output "Found scheduled task '$TaskName' (State: $($existing.State))."
Write-Output "Note: Unregistering this task does NOT touch any backup files in F:\AgentForgeBackups."

if ($WhatIfPreference) {
    Write-Output "WhatIf active: no task unregistered."
    exit 0
}

if (-not $Force) {
    $confirm = Read-Host "Type YES to unregister scheduled task '$TaskName'"
    if ($confirm -ne "YES") {
        Write-Output "Aborted by operator. Scheduled task retained."
        exit 1
    }
}

Unregister-ScheduledTask -TaskName $TaskName -Confirm:$false
Write-Output "Unregistered scheduled task '$TaskName' safely."
