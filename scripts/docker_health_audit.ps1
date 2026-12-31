<#
.SYNOPSIS
    Read-only Docker container, network, volume, image, and security audit for AgentForge.
.DESCRIPTION
    Inspects Docker state without restarting containers, pruning volumes, or printing secrets.
#>
[CmdletBinding()]
param([switch]$Json)

$ErrorActionPreference = "Stop"

$containersRaw = docker ps -a --format "{{.Names}}|{{.Image}}|{{.State}}|{{.Status}}|{{.Ports}}"
$containers = foreach ($line in $containersRaw) {
    if (-not $line) { continue }
    $parts = $line -split "\|", 5
    $name = $parts[0]
    $restarts = docker inspect -f "{{.RestartCount}}" $name 2>$null
    $health = docker inspect -f "{{if .State.Health}}{{.State.Health.Status}}{{else}}none{{end}}" $name 2>$null
    $portBindingsRaw = docker inspect -f "{{json .HostConfig.PortBindings}}" $name 2>$null
    $boundHostPorts = @()
    $hasWildcardHostPort = $false
    if ($portBindingsRaw -and $portBindingsRaw -ne "{}" -and $portBindingsRaw -ne "null") {
        try {
            $pbObj = $portBindingsRaw | ConvertFrom-Json
            foreach ($prop in $pbObj.PSObject.Properties) {
                foreach ($binding in @($prop.Value)) {
                    $hostIp = if ($binding.HostIp) { $binding.HostIp } else { "0.0.0.0" }
                    $boundHostPorts += "$($hostIp):$($binding.HostPort)->$($prop.Name)"
                    if ($binding.HostIp -in @("", "0.0.0.0", "::")) {
                        $hasWildcardHostPort = $true
                    }
                }
            }
        } catch {
            $boundHostPorts = @($portBindingsRaw)
        }
    }
    [pscustomobject]@{
        name = $name
        image = $parts[1]
        state = $parts[2]
        status = $parts[3]
        health = $health
        restart_count = [int]$restarts
        ports = $parts[4]
        host_port_bindings = @($boundHostPorts)
        has_wildcard_host_port = $hasWildcardHostPort
    }
}

$images = docker images --format "{{.Repository}}:{{.Tag}}|{{.ID}}|{{.Size}}" | ForEach-Object {
    $p = $_ -split "\|"
    [pscustomobject]@{ image = $p[0]; id = $p[1]; size = $p[2] }
}

$volumes = docker volume ls --format "{{.Name}}|{{.Driver}}" | ForEach-Object {
    $p = $_ -split "\|"
    [pscustomobject]@{ name = $p[0]; driver = $p[1] }
}

$internalNets = @("agentforge-internal", "broker-internal", "keycloak-internal")
$netAudit = foreach ($net in $internalNets) {
    $isInternal = docker network inspect -f "{{.Internal}}" $net 2>$null
    [pscustomobject]@{
        network = $net
        exists = ($LASTEXITCODE -eq 0)
        internal_flag = $isInternal
    }
}

# Check broker auth env presence cleanly (names only, zero secret values printed!)
$brokerEnvNames = docker inspect -f "{{range .Config.Env}}{{println .}}{{end}}" agentforge-execution-broker 2>$null |
    ForEach-Object { ($_ -split "=", 2)[0] } |
    Where-Object { $_ }
$brokerTokenConfigured = ("EXECUTION_BROKER_AUTH_TOKEN" -in $brokerEnvNames) -or ("EXECUTION_BROKER_AUTH_TOKEN_FILE" -in $brokerEnvNames)

$dfSummary = docker system df 2>$null

$audit = [pscustomobject]@{
    timestamp_utc = (Get-Date).ToUniversalTime().ToString("o")
    containers = @($containers)
    image_count = @($images).Count
    volume_count = @($volumes).Count
    network_isolation = @($netAudit)
    broker_auth_env_configured = $brokerTokenConfigured
}

if ($Json) {
    $audit | ConvertTo-Json -Depth 5
} else {
    Write-Output "=== AGENTFORGE DOCKER READ-ONLY HEALTH AUDIT ==="
    $containers | Select-Object name, state, health, restart_count, has_wildcard_host_port, host_port_bindings | Format-Table -AutoSize
    Write-Output "Network Isolation Check:"
    $netAudit | Format-Table -AutoSize
    Write-Output "Execution Broker Auth Env Configured: $brokerTokenConfigured"
    Write-Output "Docker Disk Usage (docker system df):"
    $dfSummary
}
