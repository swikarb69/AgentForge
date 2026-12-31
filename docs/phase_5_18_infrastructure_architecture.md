# Phase 5.18 — Production Infrastructure Architecture & Region Design

- **Repository:** `D:\00. GITHUB\AgentForge` (`main` at `9af94ea2b80752bd554eb8e95976314d628318b4`)
- **Authoritative Baseline Docs Preserved:** [production_infrastructure_blueprint.md](production_infrastructure_blueprint.md), [external_identity_and_database_architecture.md](external_identity_and_database_architecture.md), [production_backup_and_disaster_recovery.md](production_backup_and_disaster_recovery.md)

---

## 1. Region Selection & Geographic Separation

| Region Criterion | US-Primary Option (`NYC3`/`NYC1` DO or `ash` Hetzner + US-East B2/EU-B2) | EU-Primary Option (`FRA1` DO or `fsn1`/`hel1` Hetzner + EU-Central B2) |
|---|---|---|
| **Target User Residency** | North America / low-latency US East (`~15–45ms` RTT) | EU / GDPR strict residency (`~10–35ms` EU RTT) |
| **Provider Service Availability** | Full Droplet + Managed PostgreSQL + VPC + Cloud Firewall | Full Droplet + Managed PostgreSQL (`FRA1`) / Hetzner `fsn1` full lineup |
| **External Keycloak & PG Co-Location** | Managed PG & Keycloak hosted in **same metro VPC** (`<2ms` PG RTT; zero cross-region DB latency) | Same metro VPC (`FRA1` / `fsn1`) |
| **Off-Site Backup Geographic Separation** | **Backblaze B2** bucket in distinct region (`us-west-004` vs compute `NYC3`, or `eu-central-003`) | **Backblaze B2** in `eu-central-003` (if strict GDPR) or separate EU availability zone/region |
| **Latency to GitHub & Gemini APIs** | Optimal US East routing (`api.github.com`, `generativelanguage.googleapis.com`) | Low EU routing with predictable TLS RTT |

**Default Region Recommendation (pending user residency preference):** **DigitalOcean `NYC3`** (or **`FRA1`** for EU GDPR residency) for application VPS + Private VPC Managed PostgreSQL, paired with cross-region **Backblaze B2 (`us-west` or `eu-central`)** for off-site Object-Lock `.afbak` DR bundles.

---

## 2. Logical & Physical Production Topology

```mermaid
flowchart TB
    Internet["Internet Users & Webhook/API Callers"]
    CF["Authoritative DNS + CAA (Cloudflare, DNS-only A/AAAA to Edge)"]
    ACME["Trusted Public CA (Let's Encrypt / ACME)"]

    subgraph Edge["Public Host Ingress (UFW: ONLY 443/tcp Public)"]
        TLS["agentforge-tls-proxy (nginx:1.27-alpine, UID 101, 172.30.10.250/32)"]
    end

    subgraph InternalNet["Docker Internal Network: agentforge-internal (172.30.10.0/24, internal: true)"]
        FE["agentforge-frontend (nginx-unprivileged UID 101, strict script-src 'self', port 8080)"]
        BE["agentforge-app (FastAPI app-runtime UID 10001, replicas=1, port 8000)"]
        BR["execution-broker (broker-runtime UID 10001, port 8001)"]
    end

    subgraph BrokerNet["Docker Internal Network: broker-internal (internal: true)"]
        DP["docker-proxy (socket :ro, UID restricted, port 2375)"]
        SBX["agentforge-sandbox (--network none, sandboxuser, cgroup capped)"]
    end

    subgraph StorageHost["Host Encrypted Storage (NVMe Volume, 0600/0700)"]
        SQLite["agentforge.db (WAL SQLite: governance, vault, identity, ACLs, sessions, rate limits)"]
        Arts["agentforge-artifacts (.patch & evidence bundles)"]
    end

    subgraph ExternalIDP["External Identity & DB Tier (Private VPC / Outbound TLS 1.3)"]
        KC["External Keycloak 26.x (`start` prod mode, HTTPS 443, mgmt 9000 internal-only)"]
        KCPG["Managed PostgreSQL 16.8+ (`sslmode=verify-full`, automated PITR, Keycloak ONLY)"]
        SMTP["Authenticated SMTP Relay (Keycloak verification/reset)"]
    end

    subgraph OpsDR["Operations & Off-Site Disaster Recovery"]
        DR["scripts/dr_backup.py (AES-256-GCM .afbak) -> Backblaze B2 Object Lock"]
        MON["Internal Prometheus + Alertmanager (`X-API-Key` scrape /api/v1/metrics/prometheus) + Central Logs"]
    end

    Internet -->|"HTTPS 443 TLS 1.2/1.3"| TLS
    CF -.-> TLS
    ACME -.-> TLS
    TLS -->|"/ (Static SPA)"| FE
    TLS -->|"/api/* (Direct API + X-Forwarded-For=$remote_addr)"| BE
    BE --> SQLite
    BE --> Arts
    BE -->|"Bearer + HTTP"| BR
    BR -->|"TCP 2375"| DP
    DP -.-> SBX
    BE -->|"agentforge-egress HTTPS (OIDC/PKCE S256)"| KC
    KC -->|"TLS verify-full 5432"| KCPG
    KC -->|"STARTTLS/465"| SMTP
    SQLite --> DR
    Arts --> DR
    KCPG -.->|"pg_dump -Fc"| DR
    MON -->|"Private Scrape (No Public Exposure)"| BE
```

---

## 3. CRITICAL PERSISTENCE REALITY — Single-Host SQLite vs. Keycloak PostgreSQL

> [!IMPORTANT]
> **Architectural Honesty Constraint:** AgentForge's application state (`SqliteGovernanceStore`, `SqliteArtifactVault`, `SqliteIdentityStore`, `SqliteWorkflowStore`, `SqliteRateLimitStore`) **is currently implemented on local WAL-mode SQLite (`STORAGE_BACKEND=sqlite`)**, NOT PostgreSQL. **PostgreSQL `16.8+` in Phase 5.18 hosts Keycloak's identity database ONLY.**

### Consequences for Scaling, Availability & Disaster Recovery
1. **Single-Replica Enforcement (`replicas=1`):** Concurrent multi-host writers cannot safely share a network filesystem (NFS/EFS breaks SQLite POSIX `fcntl` advisory locks and WAL shared memory). AgentForge **MUST** run `1` API container pinned to local host NVMe storage (`agentforge-storage`) with single `uvicorn` worker semantics as designed.
2. **High Availability Boundary:** Zero-downtime active-active horizontal scaling of `agentforge-app` is **not supported** until a future dedicated PostgreSQL + S3-backed vault persistence refactor (`G-DB-03`) is engineered and tested. Availability rests on **active host health monitoring + automated host restart + tested `<30m` / `<2h` DR restore**.
3. **Coordinated Point-in-Time DR:** Because `agentforge.db` references external `.patch` files under `ARTIFACT_DIR`, and `bff_sessions` / `external_identities` reference Keycloak `(issuer, subject)`, backups must coordinate **SQLite + `ARTIFACT_DIR` + Keycloak `pg_dump`** (`scripts/dr_backup.py`) and restore Keycloak PG before `agentforge-app` serves live logins.

---

## 4. Domain, DNS & TLS Lifecycle Policy

- **DNS Records (Cloudflare DNS-only `"Grey Cloud"` initially so TLS terminates directly at `tls-proxy` and `X-Forwarded-For=$remote_addr` remains accurate; see `BLK-HIGH-05`):**
  - `A`: `app.<domain>` -> Production VPS IPv4
  - `AAAA`: `app.<domain>` -> Production VPS IPv6 (if enabled)
  - `A` / `AAAA`: `sso.<domain>` -> External Keycloak HTTPS endpoint IP (separate origin/subdomain!)
  - `CAA`: `0 issue "letsencrypt.org"` (plus `0 iodef "mailto:security@<domain>"`)
  - **TTL Strategy:** `60s` during pre-cutover & cutover window -> raise to `300s`–`3600s` post-stabilization.
- **ACME Issuance & UID `101` Safe Renewal:**
  - Host `certbot` (DNS-01 via scoped Cloudflare API token so port `80` never needs public ingress, OR HTTP-01 during issuance) copies/symlinks dereferenced regular cert/key files into `/etc/agentforge/tls/` with `tls.crt` `0644 root:101` and `tls.key` `0640 root:101` (readable by non-root `nginx` UID `101`, never world-readable).
  - Deploy hook runs `docker exec agentforge-tls-proxy nginx -t` (or reload/recreate `tls-proxy`), preserves strict `script-src 'self'` CSP in `agentforge-tls.conf.template` and `security-headers-tls.conf` (HSTS 1 year + `DENY` + `nosniff`), and triggers expiry alerts `<14d` / `<7d`.
