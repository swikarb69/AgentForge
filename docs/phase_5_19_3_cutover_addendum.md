# Phase 5.19.3 — Phase 2 Cutover Plan Correction Addendum

- **Linked Baseline Audit:** [docs/phase_5_19_3_precutover_audit.md](phase_5_19_3_precutover_audit.md)
- **Repository:** `D:\00. GITHUB\AgentForge` (`main`)
- **Mode:** Pre-Cutover Engineering Addendum (zero containers modified, zero networks altered, zero DB migrations executed, zero images pruned).

---

## 1. Keycloak Suitability Audit (`agentforge-keycloak-iso`)

- **Runtime Observed:** Container `agentforge-keycloak-iso` (`quay.io/keycloak/keycloak:26.1.4`, `044a457e0498`), launched with `start-dev --import-realm --health-enabled=true --http-enabled=false --hostname=https://localhost:18445 --hostname-backchannel-dynamic=true`, bound `127.0.0.1:18445->8443/tcp` on network `kc-iso-net` (`172.24.0.0/16`), backed by persistent `agentforge-kc-postgres-iso` (`postgres:16.8-alpine`, DB `keycloak` `13,160,931` B on volume `keycloak-postgres-iso-data`).
- **OIDC & Realm Verification (`agentforge`):**
  - Realm `enabled=t`, `ssl_required=EXTERNAL`, `access_token_lifespan=300`.
  - Confidential client `agentforge-web`: `enabled=t`, `public_client=f`, `standard_flow_enabled=t`, `implicit_flow_enabled=f`, `direct_access_grants_enabled=f`, `full_scope_allowed=f`, `pkce.code.challenge.method=S256`.
  - Bearer resource server `agentforge-api`: `enabled=t`, `full_scope_allowed=f`, `public_client=f`.
  - Redirect URIs on `agentforge-web` include `https://localhost:3443/api/v1/auth/callback` (plus `http://localhost:8000/api/v1/auth/callback`, `http://localhost:3000/api/v1/auth/callback`, `http://localhost:3000/auth/callback`, `https://localhost:18450/api/v1/auth/callback`); post-logout URIs include `https://localhost:3443/` and `https://localhost:3443/login`.
  - Enabled & email-verified test users in `agentforge` realm: `iso_admin`, `iso_requester`.
  - Discovery endpoint `https://127.0.0.1:18445/realms/agentforge/.well-known/openid-configuration` returns HTTP `200` (`issuer=https://localhost:18445/realms/agentforge`).
- **TLS Certificate Observation & Expiry Warning:**
  - `scratch/kc_iso_tls/kc.crt` (`CN=localhost`, SAN `DNS:localhost, keycloak, keycloak-iso`, `IP:127.0.0.1`) is self-signed (`CA=TRUE`), valid **`2026-12-28 19:08:42 UTC` to `2027-01-04 19:13:42 UTC`** (expires in ~**4 days**).
- **Suitability Distinction:**
  - **Suitable for Local Production-Style & Private Demo ONLY:** Enforces HTTPS, confidential BFF client + PKCE S256, Postgres persistence, isolated realm roles, and loopback binding (`127.0.0.1:18445`).
  - **NOT Suitable for Public Production:** Runs Keycloak `start-dev`, uses a short-lived 7-day self-signed cert in scratch storage expiring `2027-01-04`, retains legacy dev HTTP redirect URIs (`http://localhost:8000`/`3000`), and runs a single non-HA Postgres container with test user accounts (`iso_admin`, `iso_requester`).

---

## 2. Rollback Completeness & Untagged Image Risk (`74a00dfdb54d`)

### A. Pre-Cutover Container Inventory & Image Availability

| Container | Image ID Currently Running | Image Still Available in `docker images -a`? | Feasibility Warning |
|---|---|---|---|
| `agentforge-app` (`b0b7b937cde7`) | `sha256:0b3517eea43b...` (`agentforge:0.11.0-pre54`) | **Yes** | Tagged explicitly as `:0.11.0-pre54` (preserved across `:0.11.0` rebuilds) |
| `agentforge-frontend` (`5b9a49aa9321`) | `sha256:8e13a31c4a18...` (`agentforge-frontend:0.11.0-pre54`) | **Yes** | Tagged explicitly as `:0.11.0-pre54` |
| `agentforge-tls-proxy` (`6603e9fc99bb`) | `sha256:65645c7bb6a0...` (`nginx:1.27-alpine`) | **Yes** | Pinned OCI digest |
| `agentforge-docker-proxy` (`e7f0da10f3b9`) | `sha256:be1ac64f33bd...` (`tecnativa/docker-socket-proxy:latest`) | **Yes** | Pinned OCI digest |
| **`agentforge-execution-broker` (`5500a196f39c`)** | **`sha256:74a00dfdb54d...`** | **NO (`no such object: 74a00dfdb54d`)** | **CRITICAL:** Tag was overwritten earlier; if `5500a196f39c` is removed before snapshotting via `docker commit`, `74a00dfdb54d` CANNOT be recreated! |

### B. Exact Original Container Specs (Non-Secret Configuration Captured)

1. **`agentforge-app`:** Image `agentforge:0.11.0-pre54` (`0b3517eea43b`), User `agentforge`, Cmd `["uvicorn","backend.app.main:app","--host","0.0.0.0","--port","8000"]`, WorkDir `/app`, Restart `unless-stopped`, Ports `0.0.0.0:8000->8000`, Nets `agentforge-internal`, `agentforge_default`, `kc-iso-net`, Mounts `agentforge-storage:/app/agentforge-storage`, `agentforge-artifacts:/app/agentforge-artifacts`, `agentforge-workspaces:/app/agentforge-workspaces`, `scratch/kc_iso_tls/ca_bundle.pem:/etc/ssl/certs/agentforge-kc-ca.pem:ro`, Env Names `35` keys (`.env` + `scratch/kc_iso.env` + `scratch/docker-compose.4f-cutover.yml`).
2. **`agentforge-execution-broker`:** Container `5500a196f39c` (`74a00dfdb54d` -> snapshot to `agentforge-broker:rollback-pre5193` BEFORE removal), User `agentforge`, Cmd `["uvicorn","backend.app.execution.broker:broker_app","--host","0.0.0.0","--port","8001"]`, Restart `unless-stopped`, Ports none, Nets `agentforge-internal`, `broker-internal`, Mounts none, Env Names `DOCKER_CONTAINER_GATEKEEPER_ENFORCED`, `DOCKER_HOST`, `DOCKER_NAMED_VOLUME`, `DOCKER_PER_EXECUTION_VOLUMES`, `ENVIRONMENT`, `EXECUTION_BROKER_AUTH_TOKEN`, `EXECUTION_BROKER_WORKSPACE_ROOT`, Python base vars.
3. **`agentforge-docker-proxy`:** Image `tecnativa/docker-socket-proxy:latest` (`be1ac64f33bd`), Cmd `["haproxy","-f","/tmp/haproxy.cfg"]`, Nets `broker-internal`, Restart `unless-stopped`, Mount `/var/run/docker.sock:/var/run/docker.sock:rw`, Env `CONTAINERS=1 ALLOW_START=1 ALLOW_STOP=1 IMAGES=1 INFO=1 PING=1 VERSION=1 POST=1 SYSTEM=1 VOLUMES=1 EVENTS=1` (others `0`).
4. **`agentforge-frontend`:** Image `agentforge-frontend:0.11.0-pre54` (`8e13a31c4a18`), User `101:101`, RO `true`, Ports `127.0.0.1:3000->8080`, Nets `agentforge-internal`, `agentforge_default`, Restart `unless-stopped`.
5. **`agentforge-tls-proxy`:** Image `nginx:1.27-alpine` (`65645c7bb6a0`), RO `true`, Ports `127.0.0.1:3443->443`, Nets `agentforge-internal`, `agentforge_default`, Mounts `scratch/kc_iso_tls:/etc/nginx/tls:ro` & `scratch/tls-proxy.conf:/etc/nginx/conf.d/default.conf:ro`, Restart `unless-stopped`.

*Requirement before cutover:* Save pre-cutover `docker inspect` JSON snapshot to a private local scratch backup directory (outside Git), backup `scratch/tls-proxy.conf` + `scratch/kc_iso_tls/` + `scratch/docker-compose.4f-cutover.yml`, and execute `docker commit 5500a196f39c agentforge-broker:rollback-pre5193` (and `docker commit b0b7b937cde7 agentforge:rollback-pre5193`) **before** stopping/removing any container so exact rollback requires **zero** missing images.

---

## 3. Database Migration v5 Safety Proof (`v4 -> v5`)

Verified directly in [`backend/app/approval/governance_store.py`](../backend/app/approval/governance_store.py), [`backend/app/core/service_history.py`](../backend/app/core/service_history.py), and [`tests/unit/test_phase5_15_migration_backup_hardening.py`](../tests/unit/test_phase5_15_migration_backup_hardening.py):
- **Transactionality:** `_init_schema()` holds an exclusive cross-process lease file lock (`agentforge.db.migration.lock` checked via `lock_guard.assert_ownership()`), opens `BEGIN IMMEDIATE`, runs `_ensure_v5_pre_upgrade_backup(conn)` BEFORE applying DDL, applies additive DDL (`CREATE TABLE IF NOT EXISTS` for `generation_history`, `execution_reports`, `debugging_repairs`, `debugging_repair_attempts`, `review_reports` + indexes + `INSERT OR IGNORE INTO schema_migrations (version=5, ...)`), checks lock ownership again, and executes `conn.commit()` (rolling back all DDL + version bump if any exception occurs).
- **Pre-Migration Backup Guarantee:** Before any v5 DDL runs, SQLite verifies/creates an online backup `<db>.pre-v5.<ts>_<pid>_<hex>.bak` + `.sha256.json` matching exact `source_state_digest` and `source_schema_version == 4` inside writable `/app/agentforge-storage`.
- **v4 Compatibility:** Strictly additive (`CREATE TABLE IF NOT EXISTS` + `INSERT OR IGNORE`); all existing v4 rows (`users=2`, `external_identities=2`, `user_repository_permissions=1`, `resource_ownership=9`, `identity_audit_events=33`, `bff_sessions=2`, `oidc_auth_states=13`) remain untouched.
- **Recovery:** If startup migration fails, SQLite rolls back to `v4`; verified pre-cutover `.afbak` (`F:` & `G:`) plus `.pre-v5.*.bak` permit exact `v4` restoration.

---

## 4. Network Dependency Safety Across All 13 Containers

Live `docker inspect` of all 13 containers (`7` running + `6` exited) proves:
- **`agentforge-internal`** (`172.19.0.0/16`): Connected ONLY to `agentforge-app`, `agentforge-frontend`, `agentforge-tls-proxy`, `agentforge-execution-broker`. **Zero** Keycloak, Postgres, or exited containers use it.
- **`broker-internal`** (`172.20.0.0/16`): Connected ONLY to `agentforge-execution-broker`, `agentforge-docker-proxy`. **Zero** Keycloak, Postgres, or exited containers use it.
- **`agentforge-keycloak-iso` & `agentforge-kc-postgres-iso`:** Attached exclusively to **`kc-iso-net`** (`172.24.0.0/16`); exited dev/tls/retest Keycloak stacks use `agentforge-kc-tls_kc-tls-net`, `agentforge-kc-retest_kc-retest-net`, and `keycloak-internal`/`agentforge_default`.
- **Conclusion:** Removing `agentforge-internal` and `broker-internal` after stopping the 5 app-stack containers cannot disrupt `agentforge-keycloak-iso`, `agentforge-kc-postgres-iso`, or any preserved container/volume.

---

## 5. Docker Socket Proxy API & Socket-Permission Audit

Inspecting `/tmp/haproxy.cfg` and live env flags inside `agentforge-docker-proxy` establishes:
- **Socket Bind Limitation:** A `:ro` Unix socket bind (`/var/run/docker.sock:/var/run/docker.sock:ro` in `docker-compose.prod.yml`) blocks only filesystem rename/unlink on the socket path, **not** `connect()` + HTTP `POST`/`DELETE` Docker API requests. Security depends on HAProxy L7 allowlists PLUS `execution-broker` enforcement.
- **Actual HAProxy Method & Endpoint Allowlist (`agentforge-docker-proxy`):**
  - Permitted when flags `=1`: `GET`/`POST` to `/_ping`, `/version`, `/info`, `/system/*`, `/images/*`, `/volumes/*`, `/containers/*` (`/create`, `/json`, `/start`, `/stop`, `/wait`, `/logs`, `DELETE`), `/events` *(note live `agentforge-docker-proxy` has `EVENTS=1` while `docker-compose.prod.yml` tightens **`EVENTS=0`**)*.
  - Explicitly **DENIED** (`http-request deny`): `/exec`, `/build`, `/commit`, `/configs`, `/networks`, `/nodes`, `/plugins`, `/secrets`, `/services`, `/session`, `/swarm`, `/tasks`, `/auth`, `/distribution`, `/containers/*/restart`, `/kill`, `/pause`, `/unpause`.
  - Mitigated by network (`broker-internal` `internal: true`, inaccessible from `agentforge` or `frontend`), mandatory broker auth (`EXECUTION_BROKER_AUTH_TOKEN`), and broker-side [`BrokerServerSecurityPolicy`](../backend/app/execution/broker.py) + [`gatekeeper.py`](../backend/app/execution/gatekeeper.py).

---

## 6. Docker Disk Capacity & Build Delta Estimate

- **Docker Data Root:** `C:\Users\swika\AppData\Local\Docker\wsl\disk\docker_data.vhdx` (`18.51 GB`) + `ext4.vhdx` (`0.09 GB`) on `C:\` (`46.66 GB` free / `355.80 GB`, `13.1%` free).
- **`docker system df`:** Images `6.135 GB` (`17`), Containers `605.3 MB` (`13`), Volumes `475 MB` (`11`), Build Cache `9.869 GB` (`4.38 GB` reclaimable).
- **Estimated Phase 2 Delta:** Rebuilding `agentforge:0.11.0`, `agentforge-broker:0.11.0`, and `agentforge-frontend:0.11.0` reuses cached `python:3.13-slim`, `node:24-alpine`, and `nginxinc/nginx-unprivileged` base layers cleanly (`~0.8–1.5 GB` additional storage + `~242 KB` `.pre-v5.*.bak`), leaving **`>44 GB` free on `C:\`** without pruning existing images or caches.

---

## 7. Exact Numbered Phase 2 Cutover & Rollback Sequence

**Pre-Cutover Preparation (Reversible, Zero Service Impact):**
1. **Verify Both Encrypted Backups & Digest:**
   ```powershell
   C:\Users\swika\anaconda3\python.exe scripts/dr_restore.py --bundle F:\AgentForgeBackups\agentforge-live-docker-20261231T101036Z-d80dd2.afbak --key-file $env:USERPROFILE\.agentforge\backup.key --verify-only
   (Get-FileHash F:\AgentForgeBackups\agentforge-live-docker-20261231T101036Z-d80dd2.afbak -Algorithm SHA256).Hash
   ```
   Confirm live `/app/agentforge-storage/agentforge.db` state digest still equals `9ef3539b1612e069f65526da298548d96f6633628d78cdf474ebd5a193382171` (if altered, STOP and take fresh backup first).
2. **Preserve Exact Rollback Snapshots (`74a00dfdb54d` + Compose/Inspect Metadata) Before Any Removal:**
   ```powershell
   docker commit 5500a196f39c agentforge-broker:rollback-pre5193
   docker commit b0b7b937cde7 agentforge:rollback-pre5193
   docker inspect agentforge-app agentforge-frontend agentforge-tls-proxy agentforge-execution-broker agentforge-docker-proxy > <SCRATCH>\pre5193_inspect.json
   ```
3. **Stage External Secret Files (`scratch/` Only, Never Git) & Additive Local Prod Overlay (`scratch/docker-compose.prod.local.yml`):**
   Extract existing live credentials from running `agentforge-app` environment directly into scratch secret files (`gemini_api_key`, `broker_auth_token`, `oidc_web_secret`) without printing them to terminal/logs, prepare `scratch/docker-compose.prod.local.yml` (attaching external `kc-iso-net`, mounting `ca_bundle.pem` -> `SSL_CERT_FILE`, mapping `TLS_CERT_PATH`/`TLS_KEY_PATH` to `kc.crt`/`kc.key`, OIDC settings for `https://localhost:18445` & `https://keycloak-iso:8443`), and validate config:
   ```powershell
   docker compose -f docker-compose.prod.yml -f <SCRATCH>\docker-compose.prod.local.yml config -q
   ```
4. **Build Fresh Pinned Production Images From `HEAD`:**
   ```powershell
   docker compose -f docker-compose.prod.yml build execution-broker agentforge frontend
   ```
   Verify `BrokerDockerClient` is present inside newly built `agentforge:0.11.0`.

**Controlled Runtime Replacement (Downtime Window Begins: ~60–180s):**
5. **Stop & Remove Legacy 5 App Containers Only (NO `-v`! Zero Volume Touch):**
   ```powershell
   docker stop agentforge-tls-proxy agentforge-frontend agentforge-app agentforge-execution-broker agentforge-docker-proxy
   docker rm agentforge-tls-proxy agentforge-frontend agentforge-app agentforge-execution-broker agentforge-docker-proxy
   ```
6. **Recreate `agentforge-internal` (`172.30.10.0/24`) & `broker-internal`:**
   ```powershell
   docker network rm agentforge-internal broker-internal
   docker volume ls
   ```
   Verify `agentforge-storage`, `agentforge-artifacts`, `agentforge-workspaces`, `keycloak-postgres-iso-data` all remain intact.
7. **Start Hardened Production Stack (`v4 -> v5` Migration Executes Automatically on `agentforge` Startup):**
   **Point of No Return (Live State Mutation):** First write/migration on `agentforge-storage` when `agentforge` container starts and executes Migration v5 (guarded by automatic `.pre-v5.*.bak` + verified `F:`/`G:` `.afbak`).
   ```powershell
   docker compose -f docker-compose.prod.yml -f <SCRATCH>\docker-compose.prod.local.yml up -d
   ```
8. **Verify Post-Cutover Health & Security Checks:**
   Run `scripts/health_check.ps1 -Json` and `scripts/docker_health_audit.ps1 -Json`, verifying:
   - `GET https://127.0.0.1:3443/api/v1/ready` = **`200`** (`ready: true`, `docker_sandbox.status: "ok"`, `mode: "broker"`, `oidc.status: "ok"`).
   - `GET https://127.0.0.1:3443/api/v1/metrics` = **`401`**, `/api/v1/metrics/prometheus` = **`401`**.
   - `has_wildcard_host_port: false` on ALL containers, `dev_backend_port_8000_wildcard_bound: false`, only `127.0.0.1:3443->8443/tcp` exposed.
   - `agentforge-storage` `schema_migrations = 5`, `PRAGMA integrity_check = ok`, `.pre-v5.*.bak` present, existing rows preserved.

**Exact Rollback Sequence (At Any Failure Step 5–8):**
- Capture secret-redacted container logs.
- Stop new stack **without `-v`**: `docker compose -f docker-compose.prod.yml -f <SCRATCH>\docker-compose.prod.local.yml stop && docker compose -f docker-compose.prod.yml -f <SCRATCH>\docker-compose.prod.local.yml rm -f`
- Remove `172.30.10.0/24` `agentforge-internal` & `broker-internal`.
- If step 7 (`Migration v5`) partially failed or DB needs `v4` state: restore verified `F:\AgentForgeBackups\agentforge-live-docker-20261231T101036Z-d80dd2.afbak` DB to isolated temp file (`scripts/dr_restore.py --target-db ...`), verify `ok`, and replace `agentforge-storage/agentforge.db`.
- Recreate original `agentforge-internal` (`172.19.0.0/16`) & `broker-internal`, and recreate all 5 containers using preserved `:0.11.0-pre54` (`0b3517eea43b`, `8e13a31c4a18`), `agentforge-broker:rollback-pre5193` (`74a00dfdb54d`), `nginx:1.27-alpine` (`65645c7bb6a0`), `tecnativa/docker-socket-proxy:latest` (`be1ac64f33bd`) + saved `scratch/` configs.

---

## 8. Remaining Pre-Cutover Risks & Blockers (Honestly Reported)

1. **Keycloak TLS Cert Expiry (`4 Days` Remaining):** `scratch/kc_iso_tls/kc.crt` expires **`2027-01-04T19:13:42Z`**; acceptable for Phase 2–7 local rehearsal today, must be renewed/replaced prior to multi-day continued local use or any public deployment.
2. **Local Non-Public IdP Mode:** `agentforge-keycloak-iso` runs `start-dev` on `127.0.0.1:18445` and is suitable for **local production-style / private demo**, not public SaaS production.
3. **Monitoring Gaps:** Only Prometheus scrape/alert templates exist (`deploy/monitoring/`); Alertmanager and Grafana are not currently deployed in Compose or running containers.
4. **Pending User Approval (`Authorization Gate A`):** Zero mutations executed awaiting explicit approval of the corrected sequence above.
