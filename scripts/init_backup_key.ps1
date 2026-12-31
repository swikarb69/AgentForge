<#
.SYNOPSIS
    Interactive masked initializer and ACL verifier for AgentForge DR backup key.
.DESCRIPTION
    Safely prompts interactively (Read-Host -AsSecureString) for a backup
    passphrase (>= 16 characters), confirms it twice without echoing, writes it
    to ~/.agentforge/backup.key with strict current-user-only NTFS permissions,
    and refuses to overwrite an existing key file. Zero secret material is
    accepted on CLI parameters, logged, or returned.
#>
[CmdletBinding()]
param(
    [string]$KeyFile = "$env:USERPROFILE\.agentforge\backup.key",
    [switch]$VerifyOnly
)

$ErrorActionPreference = "Stop"

function Test-BackupKeyPermissions {
    param([string]$Path)
    $acl = Get-Acl -Path $Path
    $currentUser = [System.Security.Principal.WindowsIdentity]::GetCurrent().Name
    $nonOwnerRules = @($acl.Access | Where-Object {
        $_.IdentityReference.Value -ne $currentUser -and
        $_.IdentityReference.Value -notin @("NT AUTHORITY\SYSTEM")
    })
    return [pscustomobject]@{
        owner = $acl.Owner
        current_user = $currentUser
        inheritance_disabled = $acl.AreAccessRulesProtected
        unexpected_principals = @($nonOwnerRules | ForEach-Object { $_.IdentityReference.Value })
        strict_owner_only = ($acl.AreAccessRulesProtected -and $nonOwnerRules.Count -eq 0)
    }
}

if (Test-Path $KeyFile) {
    $item = Get-Item -Path $KeyFile -Force
    if ($item.Attributes -band [System.IO.FileAttributes]::ReparsePoint) {
        throw "Refusing symlink/reparse point key file: $KeyFile"
    }
    $rawLen = (Get-Content -Path $KeyFile -Raw -Encoding UTF8).Trim().Length
    if ($rawLen -lt 16) {
        throw "Existing key file is shorter than 16 characters: $KeyFile"
    }
    $perm = Test-BackupKeyPermissions -Path $KeyFile
    Write-Output "Key status       : ALREADY INITIALIZED (not overwritten)"
    Write-Output "Key path         : $KeyFile"
    Write-Output "Length valid     : $($rawLen -ge 16)"
    Write-Output "ACL owner-only   : $($perm.strict_owner_only) (inheritance_disabled=$($perm.inheritance_disabled))"
    if (-not $perm.strict_owner_only) {
        Write-Warning "Key ACL includes extra principals: $($perm.unexpected_principals -join ', ')"
    }
    exit 0
}

if ($VerifyOnly) {
    Write-Output "Key status       : MISSING ($KeyFile)"
    exit 2
}

$keyDir = Split-Path -Parent $KeyFile
if (-not (Test-Path $keyDir)) {
    New-Item -ItemType Directory -Path $keyDir -Force | Out-Null
}

$secure1 = Read-Host "Enter AgentForge backup passphrase (min 16 chars, masked)" -AsSecureString
$secure2 = Read-Host "Confirm AgentForge backup passphrase (masked)" -AsSecureString

$ptr1 = [IntPtr]::Zero
$ptr2 = [IntPtr]::Zero
try {
    $ptr1 = [System.Runtime.InteropServices.Marshal]::SecureStringToGlobalAllocUnicode($secure1)
    $ptr2 = [System.Runtime.InteropServices.Marshal]::SecureStringToGlobalAllocUnicode($secure2)
    $plain1 = [System.Runtime.InteropServices.Marshal]::PtrToStringUni($ptr1)
    $plain2 = [System.Runtime.InteropServices.Marshal]::PtrToStringUni($ptr2)

    if ($plain1 -ne $plain2) {
        throw "Passphrases did not match. No key file written."
    }
    $trimmed = $plain1.Trim()
    if ($trimmed.Length -lt 16) {
        throw "Passphrase must be at least 16 non-whitespace characters."
    }

    [System.IO.File]::WriteAllText($KeyFile, $trimmed, (New-Object System.Text.UTF8Encoding($false)))
} finally {
    $plain1 = $null
    $plain2 = $null
    $trimmed = $null
    if ($ptr1 -ne [IntPtr]::Zero) {
        [System.Runtime.InteropServices.Marshal]::ZeroFreeGlobalAllocUnicode($ptr1)
    }
    if ($ptr2 -ne [IntPtr]::Zero) {
        [System.Runtime.InteropServices.Marshal]::ZeroFreeGlobalAllocUnicode($ptr2)
    }
    $secure1.Dispose()
    $secure2.Dispose()
}

# Restrict NTFS permissions strictly to current Windows user + SYSTEM (no inheritance)
$currentUser = [System.Security.Principal.WindowsIdentity]::GetCurrent().Name
& icacls.exe $keyDir /inheritance:r /grant:r "${currentUser}:(OI)(CI)F" "SYSTEM:(OI)(CI)F" | Out-Null
if ($LASTEXITCODE -ne 0) {
    throw "Failed to restrict ACL on $keyDir"
}
& icacls.exe $KeyFile /inheritance:r /grant:r "${currentUser}:F" "SYSTEM:F" | Out-Null
if ($LASTEXITCODE -ne 0) {
    throw "Failed to restrict ACL on $KeyFile"
}

$permCheck = Test-BackupKeyPermissions -Path $KeyFile
Write-Output "Key status       : INITIALIZED"
Write-Output "Key path         : $KeyFile"
Write-Output "ACL owner-only   : $($permCheck.strict_owner_only) (inheritance_disabled=$($permCheck.inheritance_disabled))"
