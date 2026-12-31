# Phase 5.19.1 — Controlled Production Cutover & Verification Plan

- **Repository:** `D:\00. GITHUB\AgentForge` (`main`)
- **Purpose:** Safe, operator-authorized transition from the stale Phase 4F dev/cutover stack (`agentforge-app` `0b3517eea43b`, `agentforge-frontend` `8e13a31c4a18`, `agentforge-execution-broker` `74a00dfdb54d`, `agentforge-internal` `172.19.0.0/16`) to the hardened [`docker-compose.prod.yml`](../docker-compose.prod.yml) runtime built from current `HEAD`.
- **CRITICAL PRESERVATION RULE:** Never run `docker compose down -v`, never prune volumes, and never overwrite `agentforge-storage`, `agentforge-artifacts`, `agentforge-workspaces`, or `keycloak-postgres-iso-data`.

---

## 1. Why Cutover Cannot Be a Blind `up -d`

1. **Stale Container Code:** Running `agentforge-app` (`0b3517eea43b`) and local image `agentforge:0.11.0` (`5d4c8f187747`) both predate commit `18be292` (broker readiness check + production metrics auth guard) and `23eae4b` (hardened Compose port bindings). Images **must** be rebuilt from current `HEAD`.
2. **Legacy `agentforge-internal` Subnet Collision:** Live `agentforge-internal` currently has IPAM subnet `172.19.0.0/16`, whereas `docker-compose.prod.yml` requires `172.30.10.0/24` with static proxy IP `172.30.10.250` matching `RATE_LIMIT_TRUSTED_PROXIES=["172.30.10.250/32"]`.
3. **OIDC / Secret Inputs Required:** `docker-compose.prod.yml` requires `OIDC_ISSUER_URL` (`https://...`), `APP_PUBLIC_BASE_URL` (`https://...`), `CORS_ORIGINS`, `TLS_CERT_PATH`, `TLS_KEY_PATH`, `EXECUTION_BROKER_AUTH_TOKEN` (or `_FILE`), and `OIDC_WEB_CLIENT_SECRET` (or `_FILE`).

---

## 2. Pre-Cutover Checklist (Must Pass Before Stopping Containers)

1. Confirm workspace git status and clean disk space (`C:\` has `>=15%` free or clear unused Docker build cache only — **never** volumes).
2. Create an encrypted/verified snapshot of existing live data **before** touching containers:
   - Export `/app/agentforge-storage/agentforge.db` and `/app/agentforge-artifacts` from running `agentforge-app` / volume using online SQLite backup (`sqlite3 ... ".backup ..."`), OR wait for user-authorized [`scripts/backup_automation.py`](../scripts/backup_automation.py) initialization.
3. Verify external/local HTTPS Keycloak IdP reachability from `agentforge-egress` (or explicit external `kc-iso-net` overlay if using local `agentforge-keycloak-iso` over TLS with mounted CA bundle `SSL_CERT_FILE`).

---

## 3. Exact Cutover Sequence (Execute Only Upon Explicit Authorization)

### Step A — Build Fresh Hardened Images From `HEAD`

```powershell
docker compose -f docker-compose.prod.yml build --no-cache execution-broker agentforge frontend
```

Confirm fresh image digests replace `0b3517eea43b` / `8e13a31c4a18` / `74a00dfdb54d` and confirm `BrokerDockerClient` is present inside the new `agentforge:0.11.0` image.

### Step B — Stop Legacy Application Stack Without Removing Persistent Volumes

Stop only the legacy AgentForge application containers cleanly so persistent volumes remain intact, while leaving `keycloak-iso` / `kc-postgres-iso` undisturbed if reused over an external overlay:

```powershell
# Stop & remove legacy app-stack containers ONLY (NO -v flag!)
docker stop agentforge-tls-proxy agentforge-frontend agentforge-app agentforge-execution-broker agentforge-docker-proxy
docker rm agentforge-tls-proxy agentforge-frontend agentforge-app agentforge-execution-broker agentforge-docker-proxy

# Remove the old 172.19.0.0/16 internal network so docker-compose.prod.yml creates 172.30.10.0/24 cleanly
docker network rm agentforge-internal
docker network rm broker-internal
```

*(Verify `docker volume ls` still lists `agentforge-storage`, `agentforge-artifacts`, `agentforge-workspaces`, `keycloak-postgres-iso-data` before proceeding.)*

### Step C — Validate & Start Hardened `docker-compose.prod.yml`

Populate production env / secret files (never commit to Git), run `config -q`, and launch:

```powershell
# Validate effective Compose configuration cleanly before starting
docker compose -f docker-compose.prod.yml -f deploy/secrets/docker-compose.secrets.example.yml config -q

# Start production stack
docker compose -f docker-compose.prod.yml -f deploy/secrets/docker-compose.secrets.example.yml up -d
```

*(Note: For local TLS loopback testing against `agentforge-keycloak-iso`, use a documented additive Compose overlay joining `kc-iso-net`, setting `OIDC_ISSUER_URL=https://localhost:18445/realms/agentforge`, `OIDC_DISCOVERY_URL=https://keycloak-iso:8443/realms/agentforge/.well-known/openid-configuration`, `APP_PUBLIC_BASE_URL=https://localhost:3443`, `CORS_ORIGINS=["https://localhost:3443"]`, and mounting the Keycloak CA bundle read-only via `SSL_CERT_FILE` — never modify `docker-compose.prod.yml` core defaults or add port `8000` bindings.)*

---

## 4. Mandatory Post-Cutover Acceptance Checks

Run read-only verification immediately after startup:

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File scripts/health_check.ps1 -Json
powershell -NoProfile -ExecutionPolicy Bypass -File scripts/docker_health_audit.ps1 -Json
```

Verify ALL pass conditions:
1. `GET https://127.0.0.1:3443/api/v1/ready` returns HTTP **`200`** with `ready: true`, `docker_sandbox.status: "ok"`, `docker_sandbox.details.mode: "broker"`, `oidc.status: "ok"`.
2. `GET https://127.0.0.1:3443/api/v1/metrics` and `/api/v1/metrics/prometheus` BOTH return HTTP **`401`** unauthenticated.
3. `dev_backend_port_8000_wildcard_bound: false`, `sensitive_internal_ports_exposed: false`, and `has_wildcard_host_port: false` on ALL containers (`tls-proxy` binds `127.0.0.1:3443->8443/tcp` only; `agentforge`, `frontend`, `execution-broker`, `docker-proxy` have empty `host_port_bindings`).
4. `agentforge-internal` is `Internal=true` (`172.30.10.0/24`) and `broker-internal` is `Internal=true`.
5. `RestartCount == 0` across all containers.

---

## 5. Rollback Procedure

If post-cutover verification fails:
1. Inspect container logs (`docker logs agentforge-app`, `docker logs agentforge-execution-broker`, `docker logs agentforge-tls-proxy`) without leaking secrets.
2. Stop the new `docker-compose.prod.yml` stack **without `-v`**:
   ```powershell
   docker compose -f docker-compose.prod.yml stop
   ```
3. Restore pre-cutover SQLite snapshot (`backend/app/core/db_maintenance.py` / `scripts/dr_restore.py`) ONLY if schema/data changed.
4. Reattach the previously captured baseline image IDs (`agentforge:0.11.0-pre54` / `8e13a31c4a18`) or re-run the hardened `docker-compose.yml` (`127.0.0.1:8000:8000` loopback dev) cleanly without removing volumes.
