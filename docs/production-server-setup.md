# AgentForge — Production Hosting Architecture & Server Hardening Guide

**Status Legend:** Architecture Design & Compose Limits = **Configured / Rehearsed Locally** | Production VPS/Server Provisioning = **Pending Operator Action**

---

## 1. Provider-Neutral Single-Instance Hosting Architecture

Because AgentForge currently uses single-host **SQLite WAL** persistence (`STORAGE_BACKEND=sqlite`), **horizontal multi-replica scaling of `agentforge-app` is NOT supported**. The initial production topology is a single hardened Linux host (with external or co-located isolated HTTPS Keycloak):

- **Public Ingress (Port 443 [+ optional 80 for ACME]):** `agentforge-tls-proxy` (`nginx:1.27-alpine`, `read_only`, `UID 101`, `0.50 CPU / 256 MB`)
- **Internal SPA / Reverse Proxy:** `agentforge-frontend` (`agentforge-frontend:0.11.0`, `read_only`, `UID 101`, `0.50 CPU / 256 MB`)
- **Application Runtime:** `agentforge-app` (`agentforge:0.11.0` `app-runtime`, no Docker CLI, `read_only`, `UID 10001`, `2.00 CPU / 1 GB`)
- **Execution Broker & Docker Proxy:** `agentforge-execution-broker` (`agentforge-broker:0.11.0`, `read_only`, `UID 10001`, `1.00 CPU / 512 MB`) + `agentforge-docker-proxy` (`0.50 CPU / 128 MB`)
- **Ephemeral Sandbox Containers:** `agentforge-sandbox:latest` (`--network none`, `--read-only`, `512 MB` max / `<=2.0 CPU` per container execution)
- **External Identity Plane:** Keycloak 26.x + PostgreSQL 16+ (recommended on a separate managed/isolated node or dedicated Compose stack allocating `1.5–2 GB RAM` for JVM + `512 MB` for Postgres).

### Resource Sizing Tiers (Complete Co-Located Stack vs. Split Keycloak)
| Component | Minimum Viable (Single-Host Split/Light) | Comfortable Recommended (Full Co-Located Stack) | Notes |
|---|---|---|---|
| **AgentForge API (`agentforge`)** | 2 vCPU / 1 GB limit | 2–4 vCPU / 1–2 GB | Handles FastAPI, BFF sessions, SQLite WAL, Gemini/GitHub TLS |
| **Execution Broker + Docker Proxy + Sandbox** | 1.5 vCPU / 1.2 GB peak | 2 vCPU / 1.5–2 GB headroom | Broker 512M + Proxy 128M + 1–2 concurrent 512M sandboxes |
| **Frontend + TLS Proxy** | 1 vCPU / 512 MB | 1 vCPU / 512 MB | Nginx static assets + TLS termination |
| **Keycloak 26.x + Postgres 16.8** | 2 GB RAM (JVM) + 512 MB | 2–4 GB RAM + 1 GB | Keycloak JVM defaults benefit from `>=2 GB` free RAM |
| **Host OS + Docker Overhead + Disk** | **4 vCPU / 8 GB RAM / 80 GB NVMe** | **4–8 vCPU / 16 GB RAM / 120+ GB NVMe** | Leave >=30 GB free for Docker images, WAL DBs, build cache, logs |

*Do NOT deploy production on free tiers (insufficient RAM for Keycloak + sandbox spikes, Ephemeral/sleeping disks break SQLite WAL & ACME). Multi-replica `agentforge-app` requires completing the documented PostgreSQL migration sprint first.*

---

## 2. Cloud / VPS Hosting Provider Comparison

*(Provider capabilities listed at general architecture level; confirm exact regional pricing & SLA on provider site before purchasing. No cloud account or server has been created.)*

| Provider | Indicative Sizing & Tier | Indicative Cost Band | Storage / IOPS | Firewall & Snapshots | Fit for AgentForge Docker Compose |
|---|---|---|---|---|---|
| **Hetzner Cloud** (EU / US) | `CPX31`/`CX32` (4 vCPU, 8 GB, 80–160 GB NVMe) or `CPX41` (8 vCPU, 16 GB) | ~$10–$30/mo | Fast local NVMe + attached Volumes + 20 TB traffic | Cloud Firewall + automated snapshots (~20%) | Strongest cost-to-RAM/NVMe ratio for single-host Compose + full Keycloak |
| **DigitalOcean** | Regular/Premium AMD Droplet (4 vCPU, 8 GB, 160 GB NVMe) + Managed Postgres optional | ~$48–$96/mo | NVMe SSD + Block Storage + Droplet Backups (20%) | Cloud Firewalls + automated backups | Simple UI/DNS/Block Storage; optional Managed Postgres for Keycloak |
| **AWS EC2** (`t3.large` / `t3a.xlarge`) | 2–4 vCPU, 8–16 GB EBS gp3 + RDS Postgres / ALB optional | ~$60–$140+/mo (plus egress) | Configurable EBS gp3 + AWS Backup | Security Groups + EBS Snapshots + KMS/Secrets Mgr | Best if integrating existing enterprise IAM/KMS/VPC; higher bandwidth cost |
| **GCP Compute Engine / Azure VM** | `e2-standard-4` / `Standard_D4as_v5` (4 vCPU, 16 GB) | ~$95–$140+/mo | Persistent SSD + GCS/Azure Blob off-host backup | VPC Firewall + Disk Snapshots | Best for native GCP/Gemini enterprise networking & Secret Manager |

---

## 3. Linux Server Hardening Checklist (`Pending Operator Execution`)

Execute on a supported LTS Linux distribution (**Ubuntu 24.04 LTS** or **Debian 12 Bookworm**) cleanly provisioned for AgentForge:

1. **OS, Non-Root Admin & Time Sync:**
   - Create dedicated sudo operator user (`adduser opsadmin && usermod -aG sudo opsadmin`), provision Ed25519 SSH key, and test login **before** locking SSH.
   - Configure `sshd_config`: `PermitRootLogin no`, `PasswordAuthentication no`, `PubkeyAuthentication yes`, `MaxAuthTries 3`, restart `sshd`.
   - Enable NTP sync (`timedatectl set-ntp true`) — accurate clock is mandatory for OIDC JWT `exp`/`nbf`/`iat` validation (`OIDC_CLOCK_SKEW_SECONDS=30`) and ACME challenges.
2. **Automatic Security Updates & Log Rotation:**
   - Enable `unattended-upgrades` (`dpkg-reconfigure -plow unattended-upgrades`) and kernel livepatch/reboot alerting.
   - Configure Docker daemon `/etc/docker/daemon.json` log limits (`"log-driver": "json-file"`, `"max-size": "20m"`, `"max-file": "5"`) so logs never fill `/var/lib/docker`.
3. **Firewall (`ufw` / Cloud Security Group — Deny All Inbound Default):**
   ```bash
   sudo ufw default deny incoming
   sudo ufw default allow outgoing
   sudo ufw allow from <ADMIN_TRUSTED_CIDR> to any port 22 proto tcp
   sudo ufw allow 443/tcp
   # Open 80/tcp ONLY if ACME HTTP-01 requires it (prefer DNS-01 and keep 80 closed or HTTPS-redirected)
   # sudo ufw allow 80/tcp
   sudo ufw enable
   sudo ufw status verbose
   ```
   **NEVER expose ports `8000` (backend), `8001` (broker), `2375` (Docker proxy), `5432` (PostgreSQL), or `9000` (Keycloak management) on public interfaces or Cloud Security Groups.**
4. **Official Docker Installation:** Install `docker-ce`, `docker-ce-cli`, `containerd.io`, and `docker-compose-plugin` strictly from Docker's official `apt` repository (GPG-signed) — verify `docker info` & `docker compose version` cleanly.
5. **Storage, Monitoring & Out-of-Band Recovery:**
   - Place persistent Docker volumes (`/var/lib/docker/volumes`) on dedicated durable NVMe/attached disk; alert when disk usage exceeds `75%` and critically at `85%`.
   - Store encrypted backups **off-server** (S3/R2/B2/object storage with separate credentials; never only on the same VM disk).
   - Confirm cloud provider out-of-band serial/web console recovery access works in case SSH/firewall changes lock access.
