# AgentForge — Production Infrastructure Blueprint

**Target Version:** `v0.11.0`  
**Audited Commit:** `3ab9fafbf6f6cbe6561ce6a9751c62e953afb80d` (`main`)  
**Scope Status:** Architecture Blueprint & Design Baseline (`CONDITIONAL` — External host, DNS, public CA TLS, external Keycloak 26.x + Postgres, off-host backups, and monitoring remain unprovisioned).  
**Companion Operational Runbook:** [production_deployment_runbook.md](production_deployment_runbook.md) *(see runbook for step-by-step operator commands; not duplicated verbatim here).*

---

## 1. Existing Implementation vs. External Target Topology

AgentForge ships a hardened single-host production Compose stack ([`docker-compose.prod.yml`](../docker-compose.prod.yml)), two application Dockerfiles ([`Dockerfile`](../Dockerfile), [`frontend/Dockerfile`](../frontend/Dockerfile)), a sandbox image ([`sandbox/Dockerfile`](../sandbox/Dockerfile)), Nginx TLS edge templates ([`deploy/nginx/`](../deploy/nginx/agentforge-tls.conf.template)), a secret-mount overlay ([`deploy/secrets/docker-compose.secrets.example.yml`](../deploy/secrets/docker-compose.secrets.example.yml)), and a Keycloak realm renderer ([`scripts/render_keycloak_realm.py`](../scripts/render_keycloak_realm.py)).

```mermaid
flowchart LR
    Internet["Public Clients & Browsers (HTTPS 443)"]
    EdgeDNS["Public DNS (A/AAAA/CAA)"]
    CA["Public ACME / Trusted CA"]
    Proxy["tls-proxy (nginx:1.27-alpine, UID 101, 172.30.10.250/32)"]
    SPA["frontend (nginx-unprivileged:1.27-alpine, UID 101)"]
    API["agentforge (app-runtime, UID 10001, No Docker CLI)"]
    Broker["execution-broker (broker-runtime, UID 10001)"]
    SockProxy["docker-proxy (socket-proxy, socket :ro)"]
    Sandbox["agentforge-sandbox (sandboxuser, --network none)"]
    SQLite["SQLite WAL + Artifact Disk Volumes (agentforge-storage, agentforge-artifacts)"]
    ExtKC["External Keycloak 26.x (HTTPS 443)"]
    KCPG["External Keycloak PostgreSQL 16.8+ (Private Net 5432)"]
    ExtAPI["External HTTPS APIs (Gemini, GitHub REST)"]

    EdgeDNS -.-> Proxy
    CA -.-> Proxy
    Internet -->|"TLS 1.2/1.3 + HSTS"| Proxy
    Proxy -->|"/api/* (X-Forwarded-For=$remote_addr)"| API
    Proxy -->|"/ (Static SPA)"| SPA
    API --> SQLite
    API -->|"Bearer + agentforge-internal"| Broker
    Broker -->|"broker-internal"| SockProxy
    SockProxy -.-> Sandbox
    API -->|"agentforge-egress (OIDC/JWKS)"| ExtKC
    ExtKC --> KCPG
    API -->|"agentforge-egress (TLS)"| ExtAPI
```

---

## 2. Production Host Specification & Sizing

### 1. Operating System, Kernel & Container Engine
- **Host OS Policy:** Dedicated LTS Linux host (**Ubuntu 24.04 LTS** or **Debian 12 Bookworm**). Do not host production on Windows Docker Desktop or developer laptops.
- **Container Engine:** Official Docker CE `24.0+` (`docker-ce`, `docker-ce-cli`, `containerd.io`, `docker-compose-plugin` via signed APT repository).
- **Host Persistence Constraint (`STORAGE_BACKEND=sqlite`):** Current production storage requires a **single-instance host** (`replicas=1`, single `uvicorn` worker). Multi-replica horizontal scaling requires completing the PostgreSQL storage migration first ([external_identity_and_database_architecture.md](external_identity_and_database_architecture.md)).

### 2. Compute & Storage Estimates
*Resource sizing below reflects architectural estimates built atop the Compose container limits in `docker-compose.prod.yml` and sandbox ceilings in `backend/app/execution/broker.py`; load benchmarking on live hardware has not yet been performed.*

| Workload Layer | Enforced Code / Compose Limits | Estimated Minimum | Estimated Recommended |
|---|---|---|---|
| **AgentForge API (`agentforge`)** | `2.00 CPU` / `1G` RAM (`docker-compose.prod.yml`) | 2 vCPU / 1 GB | 2–4 vCPU / 2 GB |
| **Execution Broker + Docker Proxy** | Broker `1.00 CPU` / `512M`; Proxy `0.50 CPU` / `128M` | 1.5 vCPU / 640 MB | 2 vCPU / 1 GB |
| **Ephemeral Sandbox Bursts** | Server ceiling `2.0 CPU` / `512m` / `64 PIDs` (`broker.py`) | 1 GB headroom | 2 GB headroom |
| **Frontend + TLS Proxy** | `0.50 CPU` / `256M` RAM each | 1 vCPU / 512 MB | 1 vCPU / 512 MB |
| **Total App Node Estimate** | — | **4 vCPU / 8 GB RAM / 80 GB NVMe** | **4–8 vCPU / 16 GB RAM / 120+ GB NVMe** |
| **External Keycloak 26.x + Postgres** | Managed / separate host recommended | 2 vCPU / 2.5 GB RAM / 40 GB SSD | 2–4 vCPU / 4 GB RAM / 80 GB NVMe |

### 3. Disk Capacity, Growth & Filesystem Controls
- **Growth Drivers:** Container images (`~2.2 GB` across `agentforge:0.11.0` `442 MB`, `agentforge-broker:0.11.0` `801 MB`, `agentforge-frontend:0.11.0` `74.5 MB`, `agentforge-sandbox:latest` `679 MB`, plus third-party pinned images), `agentforge-storage` SQLite WAL + `.pre-v5.*.bak` / `.pre-restore.*.bak` snapshots, `agentforge-artifacts` plaintext patches, `agentforge-workspaces`, and Docker daemon container JSON logs.
- **Filesystem Requirements:** Local POSIX NVMe/SSD volume supporting POSIX file locking, `chmod 0600`/`0640`/`0440`, atomic `os.replace`, and `fsync`. Avoid network filesystems (NFS/SMB) for SQLite WAL volumes (`agentforge-storage`).
- **Ownership Matrix:**
  - `/etc/agentforge/secrets/`: dir `0750 root:10001`, files `0440 root:10001` (matches app/broker UID `10001`).
  - `/etc/agentforge/tls/`: dir `0750 root:root`, `tls.crt` `0644 root:101`, `tls.key` `0640 root:101` (matches `tls-proxy` UID `101`).
  - `agentforge.db` and `.bak` files: `0600` (`_restrict_file_permissions` in `db_maintenance.py`).

---

## 3. Host Security, OS Maintenance & Daemon Controls

| Control Area | Production Blueprint Requirement | Status |
|---|---|---|
| **Host Firewall (`ufw` / Cloud SG)** | Default deny incoming; allow `443/tcp` globally, optional temporary `80/tcp` if ACME HTTP-01 used, `22/tcp` restricted strictly to `<ADMIN_TRUSTED_CIDR>`. Block `8000`, `8001`, `2375`, `5432`, `9000`. | **External Dependency** |
| **SSH & Administrative Access** | Dedicated `opsadmin` sudo user, Ed25519 keys only, `PermitRootLogin no`, `PasswordAuthentication no`, `MaxAuthTries 3`, MFA/bastion preferred, out-of-band cloud serial/console recovery verified. | **External Dependency** |
| **Time Synchronization** | `systemd-timesyncd` / `chrony` NTP enabled continuously (mandatory for OIDC `exp`/`nbf`/`iat` validation under `OIDC_CLOCK_SKEW_SECONDS=30`, rate-limit windows, and TLS cert validity). | **External Dependency** |
| **OS Security Updates** | `unattended-upgrades` enabled for security patches with reboot-required alerting. | **External Dependency** |
| **Docker Daemon Config (`/etc/docker/daemon.json`)** | Configure `"log-driver": "json-file"`, `"log-opts": {"max-size": "20m", "max-file": "5"}`, `"live-restore": true` (avoids killing running containers during minor daemon reloads), `"no-new-privileges": true`, userns/cgroup v2 enabled. | **External Dependency** |
| **Container Restart & Resource Policies** | `restart: unless-stopped`, explicit CPU/memory limits, `read_only: true`, `cap_drop: [ALL]`, `no-new-privileges:true`, pinned upstream digests already declared in `docker-compose.prod.yml`. Internal built images (`agentforge*`) require private-registry digest pinning if distributed remotely. | **Implemented (Compose) / External Registry** |

---

## 4. DNS, TLS Certificates & Lifecycle Requirements

- **Required DNS Records:**
  - `<AGENTFORGE_DOMAIN>` `A` (and optional `AAAA`) -> Public IP of `tls-proxy` host/LB (`TTL 300` during cutover, `3600` steady state). Single origin for both `/` SPA and `/api/*`.
  - `<KEYCLOAK_DOMAIN>` `A` / `CNAME` -> Public IP/LB of External Keycloak `26.x`.
  - `CAA` record permitting only the approved CA (e.g., `0 issue "letsencrypt.org"`).
- **Issuance & Renewal:** Issue via ACME (`certbot`, preferring `DNS-01` to avoid exposing `80/tcp`, or enterprise PKI / Cloud ACM LB). Because `docker-compose.prod.yml` mounts `tls.crt` and `tls.key` as single files, renewal hooks **must** recreate `tls-proxy` (`up -d --force-recreate --no-deps tls-proxy`) rather than `nginx -s reload`.
- **Certificate Monitoring:** Alert daily on `<14 days` remaining (`openssl x509 -checkend 1209600`) and critical at `<7 days` (`<604800`). See [production_observability_and_incident_response.md](production_observability_and_incident_response.md).
