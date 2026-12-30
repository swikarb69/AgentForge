# AgentForge — Production Cutover Runbook & Release Acceptance Criteria

**Target Version:** `0.11.0`
**Baseline Commit:** `186f07cbc6b84b5e3bab5550e17d1923b9a8405f` (`main`)
**Compose Stack:** [`docker-compose.prod.yml`](../docker-compose.prod.yml)
**Pre-Cutover Audit Status:** Phase 5.4 / 5.4.1 **CONDITIONAL PASS** *(local isolated staging verified; external production infrastructure prerequisites below must be satisfied before cutover)*

---

> [!IMPORTANT]
> Local isolated staging verification does **not** constitute public production readiness. Complete every external prerequisite in Sections A–E and every gate in Section H before directing production traffic to AgentForge. Never use `docker compose down -v` against live volumes, never enable `AUTO_MERGE_ALLOWED` or `HOST_EXECUTION_FALLBACK_ALLOWED`, and never embed secrets in images or Git.

---

## A. Infrastructure Prerequisites

1. **Public DNS:**
   - Provision canonical HTTPS DNS record (e.g., `agentforge.example.com`) resolving to the production TLS edge host/load balancer (`agentforge-tls-proxy`).
   - Provision distinct HTTPS DNS record for Keycloak (e.g., `sso.example.com`) reachable both by user browsers and internally/over TLS by `agentforge-app`.
2. **Trusted TLS Certificates:**
   - Provision CA-signed or ACME leaf certificate (`tls.crt` containing full certificate chain, mode `0644`, owner `root:101`) and private key (`tls.key`, mode `0640`, owner `root:101`) stored outside the Git repository so non-root UID `101` in `agentforge-tls-proxy` can read `:ro` mounts cleanly.
   - If the external Keycloak IdP uses a private/enterprise CA, prepare a combined PEM CA bundle and set `SSL_CERT_FILE` mounted `:ro` inside `agentforge`.
3. **External / Managed Keycloak 26.x:**
   - Deploy or allocate a hardened PostgreSQL-backed Keycloak `26.1.4+` cluster over HTTPS (`sslRequired="all"`). Do **not** run `start-dev` or plain HTTP issuers in production.
4. **Database Architecture Scope (Single-Instance SQLite vs. Future PostgreSQL):**
   - **Current Supported Production Architecture:** Single-instance `STORAGE_BACKEND=sqlite` (`sqlite:////app/agentforge-storage/agentforge.db`) with `PRAGMA journal_mode=WAL`, `PRAGMA busy_timeout=30000`, `PRAGMA foreign_keys=ON`, `0600` file permissions, and immutable audit triggers.
   - **Multi-Replica Constraint:** Multi-replica horizontal scaling of `agentforge-app` is **not supported** until SQLite stores (`workflow`, `governance`, `artifact_vault`, `identity`) are migrated to PostgreSQL 16+ (see Section E).
5. **Docker Host Requirements:**
   - Linux host (recommended) or Docker Engine `24+` with Docker Compose v2.
   - Dedicated non-root runtime UIDs (`10001` for `agentforge`/`execution-broker`/`sandbox`, `101:101` for `frontend`/`tls-proxy`).
   - Sufficient disk space for container images (`~2.2 GB` across `app`, `broker`, `frontend`, `sandbox`, `nginx`, `docker-proxy`), persistent volumes, and verified offline backups.
6. **Persistent Storage Volumes:**
   - External/named volumes: `agentforge-storage`, `agentforge-artifacts`, `agentforge-workspaces`, `agentforge-broker-workspaces` (plus managed external Postgres storage for Keycloak).
7. **Network Architecture:**
   - `edge-public` (`agentforge-edge-public`): exposes `tls-proxy` port `8443` (bound behind host firewall / LB `443`).
   - `agentforge-internal` (`internal: true`): `tls-proxy`, `frontend`, `agentforge`, `execution-broker`.
   - `broker-internal` (`internal: true`): `execution-broker`, `docker-proxy` only (`agentforge` and `frontend` must **never** join `broker-internal`).
   - `agentforge-egress`: `agentforge` outbound HTTPS only (Keycloak token/JWKS, Gemini API, GitHub API).
   - Sandbox execution containers spawn with `--network none`.

---

## B. Secret Provisioning (`*_FILE` Pattern)

Never place real secret values in Git, `.env.example`, Docker build args, or documentation. Inject secrets at runtime using read-only container mounts (e.g., an additive non-committed `docker-compose.secrets.yml` override mounting `/etc/agentforge/secrets/<name>:/run/secrets/<name>:ro` with `0400`/`0440` host permissions) paired with `*_FILE` environment variables:

| Secret | Supported Variable(s) | Target Container(s) | Notes |
|---|---|---|---|
| **Gemini API Key** | `GEMINI_API_KEY_FILE` (or `GEMINI_API_KEY`) | `agentforge` ONLY | Never pass to `frontend`, `tls-proxy`, `execution-broker`, `docker-proxy`, or sandbox. Required when `AI_PROVIDER=gemini` or `GENERATION_PROVIDER=gemini`. |
| **OIDC Web Client Secret** | `OIDC_WEB_CLIENT_SECRET_FILE` (or `OIDC_WEB_CLIENT_SECRET`) | `agentforge` ONLY | Confidential `agentforge-web` client secret from Keycloak. Mandatory at startup when `ENVIRONMENT=production`, `OIDC_ENABLED=true`, `BFF_SESSION_ENABLED=true`. |
| **Broker Auth Token** | `EXECUTION_BROKER_AUTH_TOKEN_FILE` (or `EXECUTION_BROKER_AUTH_TOKEN`) | `agentforge` & `execution-broker` | High-entropy random shared token (`>=32` bytes). Startup fails closed if missing/empty in production. |
| **GitHub Integration Token** | `GITHUB_TOKEN_FILE` (or `GITHUB_TOKEN`) | `agentforge` ONLY | Fine-grained PAT scoped solely to target repository (`Contents: R/W`, `Pull requests: R/W`, `Metadata: Read-only`). Omit only for dry-run/mock release mode. |
| **Application Secret Key** | `SECRET_KEY_FILE` (or `SECRET_KEY`) | `agentforge` (if configured) | Optional/general app secret loaded via `*_FILE`. |
| **Static API Key (Disabled by Default)** | `API_KEY_FILE` / `API_KEY` | `agentforge` (only if `API_KEY_AUTH_ENABLED=true`) | Keep `API_KEY_AUTH_ENABLED=false` when OIDC SSO is active. |
| **Keycloak DB Credentials** | `KC_DB_USER`, `KC_DB_PASSWORD` | External Keycloak & Postgres | Provisioned inside external/managed Keycloak infrastructure; AgentForge does **not** hold Keycloak DB credentials. |
| **SMTP Credentials** | *Not Applicable* | *None* | AgentForge currently contains no built-in SMTP client or `SMTP_*` configuration; keep omitted unless implemented in a future release. |

Verify `*_FILE` paths exist, are regular files (never directories), and are non-empty before startup; `Settings._load_secret_files()` fails closed otherwise.

---

## C. Keycloak 26.x Production Configuration

1. Render a production realm file without embedded client secrets or wildcards using [`scripts/render_keycloak_realm.py`](../scripts/render_keycloak_realm.py):
   ```bash
   python scripts/render_keycloak_realm.py \
     --public-base-url https://agentforge.example.com \
     --ssl-required all \
     --output /secure/path/agentforge-realm.prod.json
   ```
2. Verify the rendered realm enforces:
   - `sslRequired = "all"`
   - `registrationAllowed = false`, `bruteForceProtected = true`, `revokeRefreshToken = true`, `refreshTokenMaxReuse = 0`
   - `agentforge-web`: `publicClient = false`, `standardFlowEnabled = true`, `implicitFlowEnabled = false`, `directAccessGrantsEnabled = false`, `serviceAccountsEnabled = false`, `fullScopeAllowed = false`
   - `pkce.code.challenge.method = "S256"`
   - Exact `redirectUris = ["https://agentforge.example.com/api/v1/auth/callback"]`
   - Exact `webOrigins = ["https://agentforge.example.com"]` (zero `*` wildcards)
   - Keycloak 26 `##`-delimited `post.logout.redirect.uris = "https://agentforge.example.com/##https://agentforge.example.com/login"`
   - `defaultRoles = ["user"]` and explicit `agentforge-api` audience mapper
3. Import the realm into your external HTTPS Keycloak cluster, configure `agentforge-web` client authentication (`ClientId & Secret`), place the secret into `OIDC_WEB_CLIENT_SECRET_FILE`, and ensure users' emails are verified (`emailVerified=true`).
4. Provision AgentForge roles (`administrator`, `approver`, `reviewer`, `requester`, `release_operator`, `user`) intentionally. Remember: Keycloak roles **never** grant repository ACLs; explicit repository grants (`READ`/`WRITE`/`APPROVE`/`RELEASE`/`ADMIN`) must still be assigned in `user_repository_permissions`.

---

## D. TLS & Nginx Reverse Proxy

1. Mount verified `tls.crt` (`/etc/nginx/tls/tls.crt:ro`) and `tls.key` (`/etc/nginx/tls/tls.key:ro`) on `tls-proxy` using [`deploy/nginx/agentforge-tls.conf.template`](../deploy/nginx/agentforge-tls.conf.template) and [`deploy/nginx/security-headers-tls.conf`](../deploy/nginx/security-headers-tls.conf).
2. Set `NGINX_SERVER_NAME=agentforge.example.com`, `APP_PUBLIC_BASE_URL=https://agentforge.example.com`, `OIDC_ISSUER_URL=https://sso.example.com/realms/agentforge`, `CORS_ORIGINS=["https://agentforge.example.com"]`, `RATE_LIMIT_ENABLED=true`, `RATE_LIMIT_FAIL_CLOSED=true`, and `RATE_LIMIT_TRUSTED_PROXIES=["172.30.10.250/32"]` (matching `TLS_PROXY_INTERNAL_IP`).
3. Confirm Nginx enforces:
   - `TLSv1.2` + `TLSv1.3` only, strong AEAD ciphers, `ssl_session_tickets off`, `server_tokens off`
   - `client_max_body_size 2m` matching backend `MAX_REQUEST_BODY_BYTES=2097152`
   - Edge `limit_req_zone` zones (`agentforge_auth_edge` `30r/m`, `agentforge_api_edge` `180r/m`) and `X-Forwarded-For $remote_addr` anti-spoofing headers
   - `X-Forwarded-Proto https` injected toward `agentforge:8000` (`/api/*`) and `frontend:8080` (`/`)
   - Canonical security headers + `Strict-Transport-Security: max-age=31536000; includeSubDomains` emitted once per response via `proxy_hide_header`
4. Validate rendered template syntax pre-cutover using the pinned Nginx image (non-root UID `101` requires writable `/run` and `/var/cache/nginx` tmpfs mounts):
   ```bash
   docker run --rm --user 101:101 \
     --tmpfs /run:uid=101,gid=101 \
     --tmpfs /var/cache/nginx:uid=101,gid=101 \
     -v /secure/path/default.conf:/etc/nginx/conf.d/default.conf:ro \
     -v "$(pwd)/deploy/nginx/security-headers-tls.conf:/etc/nginx/snippets/security-headers-tls.conf:ro" \
     -v /secure/path/tls.crt:/etc/nginx/tls/tls.crt:ro \
     -v /secure/path/tls.key:/etc/nginx/tls/tls.key:ro \
     nginx:1.27-alpine@sha256:65645c7bb6a0661892a8b03b89d0743208a18dd2f3f17a54ef4b76fb8e2f2a10 \
     nginx -t
   ```
5. Automate certificate renewal hooks to swap files atomically and recreate `tls-proxy` so single-file bind mounts pick up the updated host inode cleanly (`docker compose -f docker-compose.prod.yml -f /etc/agentforge/docker-compose.secrets.yml up -d --force-recreate --no-deps tls-proxy`, followed by `docker exec agentforge-tls-proxy nginx -t`). Do **not** rely on `nginx -s reload` across replaced single-file bind mounts.

---

## E. Database Operations & Scaling Boundary

1. **Pre-Cutover Online Backup & Integrity Verification:**
   ```bash
   python scripts/db_backup.py \
     --source /path/to/agentforge.db \
     --output /secure/backups/agentforge-pre-cutover.db
   ```
   Confirm output reports `"integrity_check": "ok"`, generates `<backup>.sha256.json`, and sets restrictive `0600` permissions on POSIX. Store backups encrypted at rest.
2. **Restore & Verification (`--allow-unverified-legacy` Prohibited by Default):**
   Stop write traffic (`agentforge`) before restoring:
   ```bash
   python scripts/db_restore.py \
     --backup /secure/backups/agentforge-pre-cutover.db \
     --target /path/to/agentforge.db
   ```
   `restore_sqlite_database()` verifies manifest schema, size, `integrity_check == "ok"`, constant-time SHA-256 match, creates a pre-restore safety snapshot, and atomically replaces the target database.
3. **Retention & Migrations:**
   - Schema migrations run idempotently on store initialization (`schema_migrations` v1–v5 including durable service histories, and `identity_schema_migrations` v1–v2). Upgrading an existing pre-v5 disk DB creates an automatic verified `.pre-v5.<ts>.bak` snapshot and executes v5 DDL inside `BEGIN IMMEDIATE`; see [database_operations_runbook.md](database_operations_runbook.md) and [artifact_workspace_lifecycle_runbook.md](artifact_workspace_lifecycle_runbook.md).
   - Synchronize backups of `agentforge.db` with `agentforge-artifacts/` (SQLite backup manifests cover only `.db` tables, not disk `.patch` files) and protect with POSIX `0600` permissions.
4. **SQLite-to-PostgreSQL Future Transition (Multi-Replica Prerequisite):**
   - Do **not** scale `agentforge` beyond 1 replica on SQLite (`SQLITE_BUSY` / per-host file lock limit).
   - Multi-replica cutover requires a dedicated engineering sprint implementing `psycopg` v3 stores, row-level locking (`SELECT ... FOR UPDATE`), connection pooling (`psycopg_pool` / PgBouncer), and PL/pgSQL immutability triggers before setting `STORAGE_BACKEND=postgres`.

---

## F. Controlled Application Deployment Steps

1. **Inspect & Build Verified Pinned Images:**
   ```bash
   docker build -t agentforge-sandbox:latest -t agentforge-sandbox:0.11.0 -f sandbox/Dockerfile .
   docker compose -f docker-compose.prod.yml build
   ```
   Verify expected users (`agentforge`, `101:101`, `sandboxuser`) and confirm `docker` binary is absent from `agentforge:0.11.0` (`app-runtime`).
2. **Validate Production Compose Configuration:**
   ```bash
   docker compose -f docker-compose.prod.yml -f /secure/path/docker-compose.secrets.yml config -q
   ```
3. **Start Production Stack:**
   ```bash
   docker compose -f docker-compose.prod.yml -f /secure/path/docker-compose.secrets.yml up -d
   ```
4. **Probe Health & Readiness:**
   - Edge liveness: `curl -fsS --cacert /path/to/ca.crt https://agentforge.example.com/healthz` -> `ok`
   - Backend health: `curl -fsS --cacert /path/to/ca.crt https://agentforge.example.com/api/v1/health` -> `{"status":"healthy"}`
   - Readiness: `curl -fsS --cacert /path/to/ca.crt https://agentforge.example.com/api/v1/ready` -> `"ready": true` (`storage`, `docker_sandbox` in `"broker"` mode, `configuration`, `oidc` all `"ok"`)
   - Verify unauthenticated `GET /api/v1/metrics` returns HTTP `401`.
5. **Post-Cutover Smoke, Auth & AuthZ Verification:**
   - Confirm browser login via real CA certificate (zero TLS warning, PKCE `S256` redirect to Keycloak, callback to `/api/v1/auth/callback`, `agentforge_session` cookie `HttpOnly; Secure; SameSite=Lax`, `localStorage`/`sessionStorage` empty of tokens).
   - Verify non-ACL user receives `403` on repo mutation/generation, ACL-granted user succeeds with `X-CSRF-Token` + trusted `Origin`, SoD blocks self-approval (`403`), peer approver succeeds, `audit/verify` reports valid chain, and `/logout` revokes session (`401` on `/api/v1/auth/session`).
   - Confirm zero host port bindings on `agentforge` and `frontend` (`docker ps`).

---

## G. Rollback Procedure

1. Take an emergency diagnostic snapshot (`scripts/db_backup.py`) before making changes if post-cutover writes occurred.
2. Stop incoming traffic / `tls-proxy` and `agentforge`.
3. Pin `docker-compose` back to the verified prior immutable image digests (e.g., pre-release image IDs) and previous known-good configuration files.
4. If schema or state rollback is necessary, restore the verified pre-cutover SQLite backup using `scripts/db_restore.py` while `agentforge` is stopped.
5. Start prior stack version, re-verify `/api/v1/health`, `/api/v1/ready`, and `/api/v1/approval/requests/{id}/audit/verify`, and investigate root cause offline before re-attempting cutover.

---

## H. Explicit Go / No-Go Acceptance Criteria

| Criterion | Required Pass Condition | Failure Action (No-Go / Rollback) |
|---|---|---|
| **Supply Chain & Image Hygiene** | `agentforge:0.11.0`, `agentforge-broker:0.11.0`, `agentforge-frontend:0.11.0`, `agentforge-sandbox:latest`, pinned `nginx` and `docker-proxy` digests built/verified; zero secrets in `docker history`/`inspect` | Abort cutover; rebuild from pinned commit |
| **Non-Negotiable Invariants** | `AUTO_MERGE_ALLOWED=false`, `HOST_EXECUTION_FALLBACK_ALLOWED=false`, `API_KEY_AUTH_ENABLED=false` (under OIDC), `OIDC_ALLOW_INSECURE_HTTP=false`, `BFF_COOKIE_SECURE=true` | Abort cutover immediately |
| **Trusted TLS & Browser Trust** | Real CA certificate validates cleanly in Chromium & `curl` without `ignoreHTTPSErrors` or `-k`; single `Strict-Transport-Security` on HTTPS edge | Fix cert chain / Nginx before opening access |
| **OIDC & BFF Session Lifecycle** | Real PKCE `S256` login succeeds, `HttpOnly`/`Secure` session cookie active, logout revokes session (`401`) | Check Keycloak issuer/client secret/logout URI |
| **Governance & Sandbox Isolation** | Unauthenticated `/metrics` = `401`; non-ACL access = `403`; SoD denial = `403`; `/api/v1/ready` `docker_sandbox` = `ok` (`broker`); `dry_run` release with authorized `release` ACL succeeds without auto-merge | Halt releases and roll back |
| **Verified Pre-Cutover Backup** | Pre-cutover SQLite `.db` + `.sha256.json` exists off-host/protected with `integrity_check == "ok"` | Do not start cutover without verified backup |
