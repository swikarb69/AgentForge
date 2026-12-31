# Phase 5.18 — Production Network, Server, Secrets, Keycloak, DR & Monitoring Design

- **Repository:** `D:\00. GITHUB\AgentForge` (`main` at `9af94ea2b80752bd554eb8e95976314d628318b4`)

---

## 1. Server OS, Hardening & Firewall Design

### 1.1 Host Baseline
- **OS:** Ubuntu 24.04 LTS (minimal server image, CIS Level 1 aligned), automatic security patching via `unattended-upgrades`, synchronized clock via `systemd-timesyncd` / `chrony` (critical for JWT `exp`/`nbf`/`iat` and OIDC `OIDC_CLOCK_SKEW_SECONDS=30`).
- **Sizing:** Minimum `4 vCPU / 8 GB RAM / 80–160 GB NVMe SSD` (Recommended Production); Higher-Resilience `8 vCPU / 16 GB RAM / 200+ GB NVMe SSD` + off-host DR storage.
- **Disk Encryption:** Enable provider encrypted block storage / LUKS at-rest volume encryption so powered-off disks, host snapshots, and swapped blocks protect SQLite WAL files and `.patch` artifacts. Restrict `/etc/agentforge/secrets/` (`0750 root:10001`), `/etc/agentforge/tls/` (`0750 root:101`), and data directories cleanly.
- **SSH Hardening (`/etc/ssh/sshd_config.d/99-agentforge-hardening.conf`):**
  - `PermitRootLogin no`
  - `PasswordAuthentication no`
  - `KbdInteractiveAuthentication no`
  - `PubkeyAuthentication yes` (Ed25519 keys ONLY via dedicated non-root sudo admin user; preferred access gated via operator IP CIDR allowlist or WireGuard/Tailscale SSH).
- **Docker Daemon Hardening (`/etc/docker/daemon.json`):**
  - `"live-restore": true`, `"log-driver": "json-file"`, `"log-opts": {"max-size": "20m", "max-file": "5"}`, `"no-new-privileges": true`. Zero TCP Docker socket listeners (`2375`/`2376`) on host interfaces.

### 1.2 Explicit Network Boundaries & Firewall Rules

| Interface / Service | Bound Host / Container Address | Publicly Exposed? | Cloud Firewall / UFW Policy | Source Trust Control |
|---|---|---|---|---|
| **Public Ingress (`tls-proxy`)** | `0.0.0.0:443 -> 8443/tcp` | **YES (Sole public app port)** | Allow `443/tcp` from `0.0.0.0/0` (`80/tcp` closed if ACME uses DNS-01, else temporary redirect only) | TLS 1.2/1.3, Nginx `limit_req_zone` (`30r/m` auth, `180r/m` API), strips spoofed forwarding headers |
| **SSH Admin** | Host `22/tcp` (or VPN interface) | **Restricted Admin Only** | Allow `22/tcp` ONLY from explicit operator IP/VPN CIDR | Ed25519 key + non-root sudo user |
| **Frontend (`agentforge-frontend`)** | `agentforge-internal:8080` | **NO** | Zero `ports:` published on host | Internal Docker `agentforge-internal` only (`tls-proxy` upstream) |
| **Backend (`agentforge-app`)** | `agentforge-internal:8000` | **NO** | Zero `ports:` published on host | Trusts ONLY `RATE_LIMIT_TRUSTED_PROXIES=["172.30.10.250/32"]`; `/api/v1/metrics*` requires API key in prod |
| **Execution Broker & Socket Proxy** | `8001` (`agentforge-internal`), `2375` (`broker-internal`) | **NO** | Zero `ports:` published on host | Bearer `EXECUTION_BROKER_AUTH_TOKEN` (`constant-time`); sandbox runs `--network none` |
| **External Keycloak `26.x`** | `https://sso.<domain>:443` | **HTTPS OIDC Endpoint Only** | Allow `443/tcp` public HTTPS; block admin/mgmt port **`9000`** from internet | Realm `agentforge` `sslRequired="all"`, `fullScopeAllowed=false`, PKCE S256 mandatory; admin UI restricted by VPN/IP if separated |
| **Keycloak PostgreSQL `16.8+`** | Private VPC `5432/tcp` | **NO** | Allow `5432/tcp` ONLY from Keycloak host/subnet private IP | `sslmode=verify-full` + dedicated least-privilege DB role |
| **Prometheus / Alertmanager** | Internal VPC / `127.0.0.1` | **NO** | Zero public ports; authenticated scrape with bearer/API key | `deploy/monitoring/prometheus.yml` (`credentials_file`), external HTTPS blackbox probe only |

---

## 2. Production Secrets Architecture

- **Injection Mechanism:** Every secret loads from host files (`*_FILE` overlay in `deploy/secrets/docker-compose.secrets.example.yml` -> `/run/secrets/*` mounted read-only into containers, handled by `Settings._load_secret_files()` in `backend/app/core/config.py`).
- **Host Ownership & Modes:** Host `/etc/agentforge/secrets/*` owned by `root:10001` mode **`0440`** (never committed `.env`, never `0644`/`0777`).
- **Required Production Secret Set:**
  - `EXECUTION_BROKER_AUTH_TOKEN_FILE` (`>=32` random bytes shared between `agentforge` and `execution-broker` only)
  - `OIDC_WEB_CLIENT_SECRET_FILE` (Keycloak confidential client secret for `agentforge-web` BFF exchange)
  - `GEMINI_API_KEY_FILE` (mounted **ONLY** into `agentforge-app`; never passed to `frontend`, browser bundles/cookies/localStorage, `execution-broker`, `sandbox`, prompts, structured logs, or Git)
  - Optional `GITHUB_TOKEN_FILE` (least-privilege fine-grained PAT) & `API_KEY_FILE` (for `/api/v1/metrics/prometheus` scrape auth if enabled separately from OIDC)
  - External Keycloak DB password (`KC_DB_PASSWORD`), Keycloak bootstrap admin credential (rotated/disabled after MFA admin setup), SMTP relay API/SMTP key, Backblaze B2 restricted write-only application key, and offline **DR backup key file (`backup.key`, `>=32` chars)** stored strictly in operator password manager / offline vault (NEVER uploaded inside `.afbak` bundles!).
- **Rotation & Exclusion:** Rotate `EXECUTION_BROKER_AUTH_TOKEN`, `OIDC_WEB_CLIENT_SECRET`, DB/SMTP/API keys quarterly and on suspected exposure; `_is_forbidden_config_path()` in `backend/app/core/dr_backup.py` fails closed if `.env`, `*.key`, `*.pem`, or secret files are ever passed to DR backup config inputs.

---

## 3. External Keycloak `26.x` & PostgreSQL `16.8+` Design

- **Keycloak Deployment (`start` production mode, NEVER `start-dev`):**
  - Pinned image/release `quay.io/keycloak/keycloak:26.1.4+` behind HTTPS (`KC_HOSTNAME=https://sso.<domain>`, `KC_PROXY_HEADERS=xforwarded`, `KC_HEALTH_ENABLED=true`, `KC_METRICS_ENABLED=true` on internal-only interface `9000`).
  - Render production realm using `python scripts/render_keycloak_realm.py --public-base-url https://app.<domain> --ssl-required all --output ...`.
  - Preserves: `pkce.code.challenge.method=S256`, `standardFlowEnabled=true`, `implicitFlowEnabled=false`, `directAccessGrantsEnabled=false`, `fullScopeAllowed=false`, exact redirect URI `https://app.<domain>/api/v1/auth/callback`, post-logout redirect, `email_verified` enforcement (`OIDC_REQUIRE_EMAIL_VERIFIED=true`), and non-merging `(issuer, subject)` AgentForge binding.
  - Configure Keycloak SMTP settings using authenticated Postmark / SES credentials and test verification delivery before inviting users.
- **PostgreSQL `16.8+` Design:**
  - Private VPC endpoint with TLS enforced (`KC_DB=postgres`, `KC_DB_URL=jdbc:postgresql://<PRIVATE_PG_HOST>:5432/keycloak?sslmode=verify-full&sslrootcert=/etc/keycloak/certs/pg-ca.crt`).
  - Dedicated non-superuser `keycloak_app` role (least privilege on `keycloak` schema only).
  - Automated daily backups + WAL Point-In-Time Recovery (`>=7–30` days PITR retention).

---

## 4. Coordinated Backup & Disaster Recovery Operations

- **Bundling & Encryption:** Run `scripts/dr_backup.py` every **6 hours** via systemd timer (`agentforge-dr-backup.timer`) targeting temporary host staging, then upload `.afbak` + `.meta.json` via least-privilege write-only credentials (`B2_APPLICATION_KEY` with Object Lock **Governance/Compliance retention `>=30 days`**) to Backblaze B2 (`--lifecycle` expiry e.g. 30d daily / 90d weekly).
- **What `.afbak` Protects:**
  1. `agentforge.db` (online SQLite `.backup()` snapshot + `.sha256.json`)
  2. `agentforge-artifacts` (`.patch` and evidence files + per-file SHA-256)
  3. Optional active workspaces & sanitized non-secret configs (`.env`/keys/secrets blocked)
  4. Coordinated Keycloak PostgreSQL `pg_dump -Fc` snapshot (captured in same window)
- **Targets & Honest Scope Boundaries:**
  - **Proposed Target RPO:** `<= 6h` (DB+artifacts) / `<= 5–15m` for Keycloak PG with managed PITR (`0` schema upgrade loss via `.pre-v5` snapshot).
  - **Proposed Target RTO:** `<= 30m` single-host rollback/restore; `<= 2h` full cold VM + PG + Object-Lock DR rebuild.
  - **Tested vs. External:** Local `test_dr_backup_recovery.py` proves AES-256-GCM DR round-trip, tamper/wrong-key/tar-slip rejection, `.patch` SHA consistency, ACLs, and audit chain integrity locally; **timed live recovery from off-site Backblaze B2 + live Managed PG PITR can ONLY pass after Stage 1–4 infrastructure provisioning.**

---

## 5. Monitoring, Observability & Alert Routing

- **Application Endpoints Already Implemented & Audited:**
  - Public liveness/readiness: `GET /healthz` (Nginx `200`), `GET /api/v1/health`, `GET /api/v1/ready` (`503` on SQLite, broker, config, or OIDC outage).
  - Authenticated metrics (default **`401` fail-closed in production** without valid `X-API-Key`/principal): JSON `GET /api/v1/metrics` and Prometheus `GET /api/v1/metrics/prometheus` (`backend/app/core/telemetry.py`).
- **Host / External Prometheus & Alertmanager Stack (`deploy/monitoring/`):**
  - Reviewed existing `deploy/monitoring/prometheus.yml` and `deploy/monitoring/prometheus-alerts.yml` (`11` alert rules covering availability down, blackbox HTTPS probe failure, TLS cert `<14d`/`<7d`, `broker_failures > 0`, `auth_failures` spike, `authz_denials` spike, `rate_limit_rejections` spike, workflow failure rate `>25%`, disk `>=75%`/`>=85%`).
  - Add backup freshness textfile exporter / dead-man-switch alert (`backup_age > 8h`) & external Keycloak/PG health probes + Vector/Fluent Bit structured JSON log shipper (`LOG_FORMAT=json` preserves `RedactingLogFilter`) feeding external Alertmanager -> PagerDuty/Opsgenie/on-call email.
  - **Never expose Prometheus `:9090`, Alertmanager `:9093`, Node Exporter `:9100`, or `/api/v1/metrics*` on public interfaces.**
