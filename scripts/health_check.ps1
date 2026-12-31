<#
.SYNOPSIS
    Read-only local operational, host, backup, and security health check for AgentForge.
.DESCRIPTION
    Performs zero mutations and never restarts containers. Redacts sensitive values.
    Suitable for local HP EliteBook $0 monitoring and verification.
#>
[CmdletBinding()]
param(
    [string]$TlsProxyUrl = "https://127.0.0.1:3443",
    [string]$FrontendUrl = "http://127.0.0.1:3000",
    [string]$KeycloakUrl = "https://127.0.0.1:18445",
    [string]$BackupDir = "F:\AgentForgeBackups",
    [switch]$Json
)

$ErrorActionPreference = "Continue"

function Invoke-LocalTlsProbe {
    param([string]$Url)
    # Local rehearsal/dev deployments on 127.0.0.1 use a local self-signed cert.
    # Keep certificate validation bypass scoped strictly to loopback probes via curl.exe -k.
    $code = & curl.exe -sS -k -o NUL -w "%{http_code}" --max-time 5 "$Url" 2>$null
    if ($LASTEXITCODE -ne 0 -or -not $code) {
        return [pscustomobject]@{ url = $Url; reachable = $false; status_code = 0 }
    }
    return [pscustomobject]@{ url = $Url; reachable = $true; status_code = [int]$code }
}

$tlsHealth = Invoke-LocalTlsProbe "$TlsProxyUrl/healthz"
$feHealth = Invoke-LocalTlsProbe "$FrontendUrl/healthz"
$apiHealth = Invoke-LocalTlsProbe "$TlsProxyUrl/api/v1/health"
$apiReady = Invoke-LocalTlsProbe "$TlsProxyUrl/api/v1/ready"
$kcOidc = Invoke-LocalTlsProbe "$KeycloakUrl/realms/agentforge/.well-known/openid-configuration"
$metricsProbe = Invoke-LocalTlsProbe "$TlsProxyUrl/api/v1/metrics/prometheus"

# Host CPU / RAM / Disk telemetry
$cpuLoad = [math]::Round((Get-CimInstance Win32_Processor | Measure-Object -Property LoadPercentage -Average).Average, 1)
$osMem = Get-CimInstance Win32_OperatingSystem
$totalMemGB = [math]::Round($osMem.TotalVisibleMemorySize / 1MB, 2)
$freeMemGB = [math]::Round($osMem.FreePhysicalMemory / 1MB, 2)
$usedMemPct = [math]::Round((($osMem.TotalVisibleMemorySize - $osMem.FreePhysicalMemory) / $osMem.TotalVisibleMemorySize) * 100, 1)

$drives = [System.IO.DriveInfo]::GetDrives() | Where-Object {
    $_.IsReady -and $_.Name -in @("C:\", "D:\", "F:\")
} | ForEach-Object {
    $freePct = [math]::Round(($_.AvailableFreeSpace / $_.TotalSize) * 100, 1)
    [pscustomobject]@{
        drive = $_.Name
        total_gb = [math]::Round($_.TotalSize / 1GB, 2)
        free_gb = [math]::Round($_.AvailableFreeSpace / 1GB, 2)
        free_pct = $freePct
        pressure_warning = ($_.Name -eq "C:\" -and $_.AvailableFreeSpace -lt 15GB) -or ($freePct -lt 15.0)
    }
}

# Read-only backup check (no mutation or pruning)
$backupExists = Test-Path $BackupDir
$latestBackup = $null
$latestMetaOk = $false
if ($backupExists) {
    $latestFile = Get-ChildItem $BackupDir -Filter "*.afbak" -File -ErrorAction SilentlyContinue |
        Sort-Object LastWriteTimeUtc -Descending |
        Select-Object -First 1
    if ($latestFile) {
        $metaFile = "$($latestFile.FullName).meta.json"
        if (Test-Path $metaFile) {
            try {
                $metaObj = Get-Content $metaFile -Raw | ConvertFrom-Json
                $latestMetaOk = [bool]($metaObj.bundle_sha256 -and $metaObj.encryption -eq "AES-256-GCM+PBKDF2-SHA256")
            } catch {
                $latestMetaOk = $false
            }
        }
        $latestBackup = [pscustomobject]@{
            name = $latestFile.Name
            size_bytes = $latestFile.Length
            age_hours = [math]::Round(((Get-Date).ToUniversalTime() - $latestFile.LastWriteTimeUtc).TotalHours, 2)
            meta_verified = $latestMetaOk
        }
    }
}

# Security: verify sensitive internal ports are NOT listening on wildcard 0.0.0.0/::
$sensitivePorts = @(8001, 2375, 5432, 9000)
$wildcardSensitive = Get-NetTCPConnection -State Listen -ErrorAction SilentlyContinue | Where-Object {
    $_.LocalPort -in $sensitivePorts -and $_.LocalAddress -in @("0.0.0.0", "::")
} | Select-Object LocalAddress, LocalPort, OwningProcess

$appBackendWildcard = Get-NetTCPConnection -State Listen -ErrorAction SilentlyContinue | Where-Object {
    $_.LocalPort -eq 8000 -and $_.LocalAddress -in @("0.0.0.0", "::")
} | Select-Object LocalAddress, LocalPort

$report = [pscustomobject]@{
    timestamp_utc = (Get-Date).ToUniversalTime().ToString("o")
    application = [pscustomobject]@{
        tls_proxy_healthz = $tlsHealth
        frontend_healthz = $feHealth
        api_health = $apiHealth
        api_ready = $apiReady
        keycloak_discovery = $kcOidc
        prometheus_metrics_probe = $metricsProbe
    }
    host = [pscustomobject]@{
        cpu_load_pct = $cpuLoad
        memory_total_gb = $totalMemGB
        memory_free_gb = $freeMemGB
        memory_used_pct = $usedMemPct
        drives = @($drives)
    }
    backups = [pscustomobject]@{
        backup_dir = $BackupDir
        directory_exists = $backupExists
        latest_backup = $latestBackup
    }
    security = [pscustomobject]@{
        sensitive_internal_ports_exposed = (@($wildcardSensitive).Count -gt 0)
        dev_backend_port_8000_wildcard_bound = (@($appBackendWildcard).Count -gt 0)
        note = "If port 8000 is wildcard-bound (dev base Compose), do NOT attach public Quick Tunnels; use docker-compose.prod.yml."
    }
}

if ($Json) {
    $report | ConvertTo-Json -Depth 6
} else {
    Write-Output "=== AGENTFORGE LOCAL ZERO-COST HEALTH CHECK ==="
    Write-Output ("TLS Proxy (/healthz)      : reachable={0} status={1}" -f $tlsHealth.reachable, $tlsHealth.status_code)
    Write-Output ("Frontend (/healthz)       : reachable={0} status={1}" -f $feHealth.reachable, $feHealth.status_code)
    Write-Output ("Backend (/api/v1/health)  : reachable={0} status={1}" -f $apiHealth.reachable, $apiHealth.status_code)
    Write-Output ("Readiness (/api/v1/ready) : reachable={0} status={1}" -f $apiReady.reachable, $apiReady.status_code)
    Write-Output ("Keycloak OIDC Discovery   : reachable={0} status={1}" -f $kcOidc.reachable, $kcOidc.status_code)
    Write-Output ("Prometheus Metrics Probe  : reachable={0} status={1}" -f $metricsProbe.reachable, $metricsProbe.status_code)
    Write-Output ("CPU Load                  : {0}% | RAM: {1}/{2} GB free ({3}% used)" -f $cpuLoad, $freeMemGB, $totalMemGB, $usedMemPct)
    $drives | Format-Table -AutoSize
    Write-Output ("Backup Dir Present        : {0} ({1})" -f $backupExists, $BackupDir)
    Write-Output ("Internal Sensitive Ports  : exposed={0} | Dev 8000 wildcard={1}" -f $report.security.sensitive_internal_ports_exposed, $report.security.dev_backend_port_8000_wildcard_bound)
}
