# AgentForge — Production Deployment Runbook

**Target Release:** `v0.11.0`  
**Verified Baseline Commit:** `882575d82605b83c9505eab16d0a2f03ccad1526` (`main`)  
**Verification Scope:** Configuration, Compose stack, non-root TLS Nginx config, Keycloak 26.1.4 realm renderer, and isolated staging flows are verified in code and CI; external production host, DNS, CA certificates, and external Keycloak provisioning are **not yet provisioned** (`Pending Operator Action`).

> [!CAUTION]
> Never enable `AUTO_MERGE_ALLOWED=true` or `HOST_EXECUTION_FALLBACK_ALLOWED=true`. Never commit secrets, TLS private keys, `.env` files, or real connection strings into Git. Never run `docker compose down -v` against live volumes.

---

## A. Prerequisites

### 1. Supported Operating System & Container Engine
- **Production Host OS (Required Architecture):** Hardened LTS Linux (**Ubuntu 24.04 LTS** or **Debian 12 Bookworm**). Windows 11 / Docker Desktop is supported strictly for local development and validation.
- **Docker:** Official `docker-ce` (`24.0+`) and Docker Compose v2 plugin (`docker compose version`), configured with JSON log rotation in `/etc/docker/daemon.json` (`"max-size": "20m"`, `"max-file": "5"`).
- **Non-Root Service UIDs:**
  - `10001:10001` (`agentforge`, `agentforge-execution-broker`, `agentforge-sandbox`)
  - `101:101` (`agentforge-frontend`, `agentforge-tls-proxy`)

### 2. Compute & Storage Sizing (*Operational Estimates*)
Because AgentForge currently persists state in single-node **SQLite WAL** (`STORAGE_BACKEND=sqlite`), horizontal scaling beyond `1` backend replica is **not supported**.

| Component | Compose Resource Limit (Defined) | Estimated Host Requirement |
|---|---|---|
| `agentforge` (`agentforge-app`) | `2.00 CPU` / `1G` RAM (`docker-compose.prod.yml`) | 2–4 vCPU / 1–2 GB RAM |
| `execution-broker` | `1.00 CPU` / `512M` RAM (`docker-compose.prod.yml`) | 1 vCPU / 512 MB RAM |
| `docker-proxy` | `0.50 CPU` / `128M` RAM (`docker-compose.prod.yml`) | 0.5 vCPU / 128 MB RAM |
| Ephemeral `agentforge-sandbox` | Enforced server ceiling `512m` / `2.0 CPU` (`broker.py`) | Allocate +1–2 GB peak headroom |
| `frontend` + `tls-proxy` | `0.50 CPU` / `256M` RAM each | 1 vCPU / 512 MB RAM |
| **External** Keycloak 26.x + Postgres 16.8+ | Separate node/stack recommended | *Estimate:* 2–4 GB RAM + 1 GB Postgres RAM |
| **Minimum Host Baseline (Estimated)** | — | **4 vCPU / 8–16 GB RAM / 80–120+ GB NVMe** |

### 3. Domain, DNS & TLS Prerequisites
- **Primary Canonical Origin (`<AGENTFORGE_DOMAIN>`):** Single-origin HTTPS hostname (e.g., `app.example.com`) serving both the React SPA (`/`) and FastAPI BFF/API (`/api/*`). Do **not** host `/api/*` on a separate public origin (`SameSite=Lax` BFF cookies and `Origin` CSRF validation assume same-origin routing).
- **Identity Provider Origin (`<KEYCLOAK_DOMAIN>`):** Dedicated HTTPS hostname (e.g., `sso.example.com`) reachable by both user browsers and the `agentforge` container over `agentforge-egress`.
- **Forbidden Public DNS Records:** Never publish DNS records pointing to `8000` (FastAPI), `8001` (Execution Broker), `2375` (Docker Proxy), `5432` (Keycloak PostgreSQL), or `9000` (Keycloak management port).
- **Trusted CA Certificates:** Valid public CA-signed leaf + full intermediate chain (`fullchain.pem` -> `/etc/agentforge/tls/tls.crt`, mode `0644`, owner `root:101`) and private key (`privkey.pem` -> `/etc/agentforge/tls/tls.key`, mode `0640`, owner `root:101`) stored outside Git. Enable HSTS (`max-age=31536000; includeSubDomains`) only after trusted TLS verification succeeds.
- **Private IdP CA (If Applicable):** If external Keycloak uses a private/enterprise CA, mount the PEM CA bundle read-only and set `SSL_CERT_FILE`.

### 4. External Keycloak & PostgreSQL Requirements
- Keycloak `26.1.4+` running `start` (production mode; **never** `start-dev`), backed by dedicated PostgreSQL `16.8+` on a private network, with `sslRequired="all"` over HTTPS.

### 5. Host Firewall & Network Boundaries (`ufw` / Cloud Security Group)
Allow inbound traffic **only** on:
- `443/tcp` (Public HTTPS ingress to `tls-proxy`)
- `22/tcp` restricted strictly to `<ADMIN_TRUSTED_CIDR>` (SSH key-only, `PermitRootLogin no`)
- `80/tcp` *only* if ACME HTTP-01 requires it (prefer DNS-01 when possible)

Deny all other inbound ports (`8000`, `8001`, `2375`, `5432`, `9000`).

---

## B. Environment Configuration (`backend/app/core/config.py`)

### 1. Required vs. Optional Production Settings

| Variable | Required in Prod? | Default / Prod Value | Notes |
|---|---|---|---|
| `ENVIRONMENT` | **Required** | `production` | Activates fail-closed validation, disables `/docs`, `/redoc`, `/openapi.json` |
| `STORAGE_BACKEND` | **Required** | `sqlite` | Production persistent storage |
| `DATABASE_URL` | **Required** | `sqlite:////app/agentforge-storage/agentforge.db` | Single-node WAL database; `:memory:` prohibited in prod |
| `AUTO_MERGE_ALLOWED` | **Immutable** | `false` | `validate_configuration()` rejects `true` |
| `HOST_EXECUTION_FALLBACK_ALLOWED` | **Immutable** | `false` | `validate_configuration()` rejects `true` |
| `DOCKER_CONTAINER_GATEKEEPER_ENFORCED` | **Required** | `true` | Rejected if `false` in prod |
| `OIDC_ENABLED` | **Required** | `true` | Mandatory auth with `API_KEY_AUTH_ENABLED=false` |
| `OIDC_ISSUER_URL` | **Required** | `https://<KEYCLOAK_DOMAIN>/realms/agentforge` | Must start with `https://` in prod |
| `OIDC_AUDIENCE` | **Required** | `agentforge-api` | Validated on every access token |
| `OIDC_WEB_CLIENT_ID` | Optional | `agentforge-web` | Must match Keycloak client |
| `OIDC_WEB_CLIENT_SECRET` / `_FILE` | **Required (BFF)** | File-mounted secret | Mandatory non-empty when `OIDC_ENABLED=true` and `BFF_SESSION_ENABLED=true` |
| `OIDC_ALLOW_INSECURE_HTTP` | **Forbidden** | `false` | Fails startup if `true` in prod |
| `BFF_SESSION_ENABLED` | **Required (UI)** | `true` | Server-side SQLite BFF sessions |
| `BFF_COOKIE_SECURE` | **Required** | `true` | Fails startup if `false` in prod |
| `APP_PUBLIC_BASE_URL` | **Required** | `https://<AGENTFORGE_DOMAIN>` | Must be valid `https://host[:port]` without path |
| `CORS_ORIGINS` | **Required** | `["https://<AGENTFORGE_DOMAIN>"]` | Wildcard `"*"` rejected in prod |
| `EXECUTION_BROKER_URL` | **Required** | `http://execution-broker:8001` | Internal `agentforge-internal` broker endpoint |
| `EXECUTION_BROKER_AUTH_TOKEN` / `_FILE` | **Required** | File-mounted secret (`>=32` bytes) | Shared only by `agentforge` & `execution-broker`; fail-closed on empty |
| `AI_PROVIDER` / `GENERATION_PROVIDER` | Optional | `gemini` (prod) / `mock` (CI) | `GEMINI_API_KEY` / `_FILE` mandatory if effective provider is `gemini` (`OPENAI_API_KEY` for `openai`) |
| `GITHUB_TOKEN` / `_FILE` | Conditional | Empty = `MockReleaseProvider` | Required only for live GitHub branch/PR creation (scoped PAT, no merge permissions) |
| `RATE_LIMIT_ENABLED` | **Required** | `true` | Rejected if `false` in prod |
| `RATE_LIMIT_FAIL_CLOSED` | **Required** | `true` | Rejected if `false` in prod |
| `RATE_LIMIT_TRUSTED_PROXIES` | **Required (Behind TLS Proxy)** | `["172.30.10.250/32"]` | Must match exact `/32` `TLS_PROXY_INTERNAL_IP`; must NOT overlap `AGENTFORGE_INTERNAL_IP_RANGE` (`172.30.10.0/25`) or broad private CIDRs |
| `TLS_PROXY_INTERNAL_IP` | **Compose Prod** | `172.30.10.250` | Must fall inside `AGENTFORGE_INTERNAL_SUBNET` and outside `AGENTFORGE_INTERNAL_IP_RANGE` |
| `AGENTFORGE_INTERNAL_SUBNET` / `_IP_RANGE` | **Compose Prod** | `172.30.10.0/24` / `172.30.10.0/25` | Prevents co-tenant spoofing inside Docker bridge |
| `TLS_CERT_PATH` / `TLS_KEY_PATH` | **Compose Prod** | `/etc/agentforge/tls/tls.crt` & `tls.key` | Required mount sources for `tls-proxy` |
| `NGINX_SERVER_NAME` | **Compose Prod** | `<AGENTFORGE_DOMAIN>` | Rendered into Nginx `server_name` |
| `AGENTFORGE_HTTPS_BIND` / `_PORT` | Optional (Default loopback!) | Default `127.0.0.1` / `3443` | Set `0.0.0.0` & `443` when `tls-proxy` is public edge |
| `LOG_FORMAT` / `LOG_LEVEL` | Optional | `json` / `INFO` | Structured redacted JSON logs |
| `PUBLIC_METRICS_ENABLED` | Optional | `false` | Keep `false` so `/api/v1/metrics` requires authentication |

### 2. Optional Tuned Settings Reference (All Remaining `Settings` Keys)

All remaining fields in `backend/app/core/config.py` (`120` total settings) default to safe operational bounds and are optional overrides in production:

- **App / Request / Storage Metadata:** `APP_NAME` (`AgentForge`), `APP_VERSION` (`0.11.0`), `API_V1_STR` (`/api/v1`), `MAX_REQUEST_BODY_BYTES` (`2097152`), `STORAGE_DIR` (`agentforge-storage`), `WORKSPACE_ROOT` (`agentforge-workspaces`), `WORKSPACE_SIZE_LIMIT` (`50000000`), `WORKSPACE_RETENTION_SECONDS` (`3600`), `GENERATION_ARTIFACT_DIR` (`agentforge-artifacts/generation`).
- **AI / GitHub / Repo / Issue / Generation Limits:** `AI_TIMEOUT_SECONDS` (`60`), `AI_MAX_RETRIES` (`3`), `AI_TEMPERATURE` (`0.2`), `GEMINI_MODEL` (`gemini-2.5-flash`), `OPENAI_MODEL` (`gpt-4o`), `GITHUB_API_URL` (`https://api.github.com`), `GITHUB_OWNER`, `GITHUB_REPO`, `MAX_FILE_SIZE` (`1048576`), `MAX_FILES` (`10000`), `MAX_ISSUE_TITLE_LENGTH` (`256`), `MAX_ISSUE_DESCRIPTION_LENGTH` (`65536`), `GENERATION_TIMEOUT` (`60`), `MAX_CONTEXT_SIZE` (`100000`), `MAX_GENERATED_OUTPUT` (`100000`), `MAX_FILES_PER_REQUEST` (`10`), `MAX_TASKS_PER_REQUEST` (`20`), `PROTECTED_PATHS` (`.env*`, `id_rsa*`, `*.pem`, `*.key`, etc.), `GENERATION_RETRY_LIMIT` (`2`).
- **Execution Broker & Sandbox Tuning:** `DOCKER_IMAGE` (`agentforge-sandbox:latest`), `SANDBOX_ALLOWED_IMAGES`, `SANDBOX_TIMEOUT` (`30`), `SANDBOX_MEMORY_LIMIT` (`512m`), `SANDBOX_CPU_LIMIT` (`1`), `EXECUTION_TIMEOUT` (`30`), `EXECUTION_MEMORY_LIMIT` (`512m`), `EXECUTION_CPU_LIMIT` (`1.0`), `EXECUTION_PROCESS_LIMIT` (`64`), `EXECUTION_MAX_OUTPUT` (`100000`), `EXECUTION_NETWORK_ENABLED` (`false`), `ALLOWED_PROFILES` (`["python-unit-tests","python-quality-checks"]`), `DOCKER_HOST` (broker uses `tcp://docker-proxy:2375`; `agentforge` leaves empty), `DOCKER_NAMED_VOLUME`, `DOCKER_PER_EXECUTION_VOLUMES` (`true`), `EXECUTION_BROKER_WORKSPACE_ROOT`.
- **Debugging / Repair Limits:** `DEBUGGING_ENABLED` (`true`), `DEBUGGING_MAX_ATTEMPTS` (`3`), `DEBUGGING_MAX_ATTEMPTS_LIMIT` (`5`), `DEBUGGING_ALLOW_PROVIDER_DIAGNOSIS` (`false`), `DEBUGGING_AUTO_EXECUTE_REPAIRS` (`true`), `DEBUGGING_MAX_EVIDENCE_BYTES` (`100000`), `DEBUGGING_MAX_TRACEBACK_LINES` (`50`), `DEBUGGING_REQUIRE_APPROVAL_FOR_HIGH_RISK` (`true`).
- **OIDC / BFF Advanced Tuning:** `OIDC_PROVIDER_NAME` (`keycloak`), `OIDC_DISCOVERY_URL`, `OIDC_JWKS_URI`, `OIDC_API_CLIENT_ID` (`agentforge-api`), `OIDC_ALLOWED_ALGORITHMS` (`["RS256","PS256","ES256"]`), `OIDC_ALLOWED_AZP` (`["agentforge-web","agentforge-api"]`), `OIDC_JWKS_CACHE_TTL_SECONDS` (`300`), `OIDC_JWKS_REFRESH_MIN_INTERVAL_SECONDS` (`15`), `OIDC_HTTP_TIMEOUT_SECONDS` (`5.0`), `OIDC_CLOCK_SKEW_SECONDS` (`30`), `OIDC_REQUIRE_EMAIL_VERIFIED` (`true`), `OIDC_AUTO_PROVISION_USERS` (`true`), `OIDC_REDIRECT_URI`, `BFF_COOKIE_NAME` (`agentforge_session`), `BFF_CSRF_COOKIE_NAME` (`agentforge_csrf`), `BFF_STATE_COOKIE_NAME` (`agentforge_oidc_state`), `BFF_SESSION_TTL_SECONDS` (`28800`), `BFF_DEFAULT_REDIRECT_PATH` (`/`).
- **Rate-Limit Quotas & Storage:** `RATE_LIMIT_DB_PATH` (defaults to `DATABASE_URL` when unset), `RATE_LIMIT_WINDOW_SECONDS` (`60`), `RATE_LIMIT_AUTH_LOGIN_MAX` (`20`), `RATE_LIMIT_AUTH_SESSION_MAX` (`60`), `RATE_LIMIT_EXPENSIVE_MAX` (`20`), `RATE_LIMIT_WRITE_MAX` (`30`), `RATE_LIMIT_DEFAULT_MAX` (`120`), `RATE_LIMIT_IP_MAX` (`240`).

### 3. Implemented `*_FILE` Secret Injection (`Settings._load_secret_files` & `broker.py`)
Only the following seven variables implement `*_FILE` loading (via `_read_secret_file()` in `backend/app/core/config.py`, plus `EXECUTION_BROKER_AUTH_TOKEN_FILE` in `backend/app/execution/broker.py`):
1. `SECRET_KEY_FILE` -> `SECRET_KEY` (`agentforge`)
2. `API_KEY_FILE` -> `API_KEY` (`agentforge`)
3. `GEMINI_API_KEY_FILE` -> `GEMINI_API_KEY` (`agentforge`)
4. `OPENAI_API_KEY_FILE` -> `OPENAI_API_KEY` (`agentforge`)
5. `GITHUB_TOKEN_FILE` -> `GITHUB_TOKEN` (`agentforge`)
6. `EXECUTION_BROKER_AUTH_TOKEN_FILE` -> `EXECUTION_BROKER_AUTH_TOKEN` (`agentforge` & `execution-broker`)
7. `OIDC_WEB_CLIENT_SECRET_FILE` -> `OIDC_WEB_CLIENT_SECRET` (`agentforge`)

**Rules & Permissions:**
- Point `*_FILE` only at regular, non-empty host files (never directories or missing paths; `_read_secret_files()` raises `ValueError` at startup otherwise).
- Host directory: `/etc/agentforge/secrets` mode `0750`, owner `root:10001`.
- Secret files: mode `0440`, owner `root:10001` (or `0400` owned by `10001:10001`), bind-mounted `:ro` using [`deploy/secrets/docker-compose.secrets.example.yml`](../deploy/secrets/docker-compose.secrets.example.yml).
- **Generate high-entropy tokens:** `openssl rand -hex 32` for `broker_auth_token`; regenerate `oidc_web_secret` inside Keycloak Admin Console; scope `github_token` to target repo `Contents: R/W`, `Pull requests: R/W`, `Metadata: R`.
- **Rotation:** Replace the host secret file atomically (`install -m 0440 -o root -g 10001`), then recreate only dependent service(s) (`execution-broker` + `agentforge` for `broker_auth_token`; `agentforge` alone for AI/OIDC/GitHub secrets), and revoke the old credential upstream.

### 3. Development-Only Settings Prohibited in Production
- `ENVIRONMENT=development` or `STORAGE_BACKEND=memory`
- `OIDC_ALLOW_INSECURE_HTTP=true` or `BFF_COOKIE_SECURE=false`
- `CORS_ORIGINS=["*"]`
- `API_KEY_AUTH_ENABLED=true` when OIDC SSO is active (keep static shared keys disabled)
- `RATE_LIMIT_ENABLED=false` or `RATE_LIMIT_FAIL_CLOSED=false`
- Broad proxy CIDRs (`10.0.0.0/8`, `172.16.0.0/12`, `192.168.0.0/16`, `0.0.0.0/0`) in `RATE_LIMIT_TRUSTED_PROXIES`
- `docker-compose.keycloak.yml` (`keycloak start-dev`, HTTP `8080`, `BFF_COOKIE_SECURE=false`)

---

## C. Production Compose Deployment (`docker-compose.prod.yml`)

### 1. Actual Compose Stack Responsibilities & Port Exposure
| Compose File | Intended Role | External / Host Ports Exposed | Notes |
|---|---|---|---|
| [`docker-compose.prod.yml`](../docker-compose.prod.yml) | **Hardened production stack** (5 services: `docker-proxy`, `execution-broker`, `agentforge`, `frontend`, `tls-proxy`) | **`tls-proxy` ONLY**: `${AGENTFORGE_HTTPS_BIND:-127.0.0.1}:${AGENTFORGE_HTTPS_PORT:-3443}:8443` (`edge-public`) | Zero host ports on `agentforge`, `frontend`, `execution-broker`, `docker-proxy`. Must override `AGENTFORGE_HTTPS_BIND=0.0.0.0` & `AGENTFORGE_HTTPS_PORT=443` if exposing directly without host LB. |
| [`deploy/secrets/docker-compose.secrets.example.yml`](../deploy/secrets/docker-compose.secrets.example.yml) | **Additive `:ro` secrets overlay** | None | Mounts `/run/secrets/*:ro` for `agentforge` and `execution-broker`. |
| [`docker-compose.yml`](../docker-compose.yml) | **Local backend dev stack** | `127.0.0.1:8000:8000` on `agentforge` | Never use in public production. |
| [`docker-compose.frontend.yml`](../docker-compose.frontend.yml) | **Local dev SPA overlay** | `127.0.0.1:3000:8080` on `frontend` | Plain HTTP proxy; for dev only. |
| [`docker-compose.keycloak.yml`](../docker-compose.keycloak.yml) | **Local dev Keycloak overlay** | `127.0.0.1:8080:8080` on `keycloak` | Runs `start-dev` with HTTP issuers; **never** deploy to production. |

### 2. Service Dependencies, Healthchecks & Ingress Verification
- Startup DAG (`docker-compose.prod.yml`):
  1. `docker-proxy` (`broker-internal`, `:ro` socket, `BUILD=0`, `EXEC=0`, `SECRETS=0`, `NETWORKS=0`)
  2. `execution-broker` -> depends on `docker-proxy`, healthcheck `http://127.0.0.1:8001/health`
  3. `agentforge` (`app-runtime`, no Docker CLI, `read_only`, `cap_drop ALL`, `UID 10001`) -> waits for `execution-broker` (`service_healthy`), healthcheck `http://127.0.0.1:8000/api/v1/health`
  4. `frontend` (`nginxinc/nginx-unprivileged`, `UID 101`) -> waits for `agentforge` (`service_healthy`), healthcheck `http://127.0.0.1:8080/healthz`
  5. `tls-proxy` (`nginx:1.27-alpine`, `UID 101`, static IP `172.30.10.250` on `agentforge-internal`) -> waits for `frontend` and `agentforge` (`service_healthy`), healthcheck `https://127.0.0.1:8443/healthz`
- **Public Ingress Routing (`deploy/nginx/agentforge-tls.conf.template`):**
  - `tls-proxy` terminates TLS (`TLSv1.2` / `TLSv1.3`), enforces edge `limit_req_zone` zones (`agentforge_auth_edge` `30r/m`, `agentforge_api_edge` `180r/m`), resets `X-Forwarded-For` to `$remote_addr` (clearing `Forwarded`, `True-Client-IP`, `X-Client-IP`), proxies `^/api(/|$)` directly to `http://agentforge:8000` (with API CSP `default-src 'self'`), and proxies `/` to `http://frontend:8080`.
  - **Disclosed Configuration Limitations:**
    - Frontend SPA CSP in `deploy/nginx/agentforge-tls.conf.template` permits `'unsafe-inline'` in `script-src` and `style-src` while API paths restrict to `default-src 'self'`.
    - Built images (`agentforge:0.11.0`, `agentforge-broker:0.11.0`, `agentforge-frontend:0.11.0`, `agentforge-sandbox:latest`) reference local Compose build tags unless pushed and pinned by digest in a private registry.
    - No management port or PostgreSQL port is exposed by `docker-compose.prod.yml`; ensure external Keycloak provisioning also keeps Keycloak port `9000` and PostgreSQL port `5432` firewalled on private networks only.

---

## D. Keycloak / OIDC Production Setup & Admin Lifecycle

1. **Render Production Realm (`scripts/render_keycloak_realm.py`):**
   ```bash
   python scripts/render_keycloak_realm.py \
     --public-base-url https://<AGENTFORGE_DOMAIN> \
     --ssl-required all \
     --output /etc/agentforge/keycloak/agentforge-realm.prod.json
   ```
   Verify output contains `sslRequired: "all"`, `agentforge-web` (`publicClient: false`, `pkce.code.challenge.method: "S256"`, `fullScopeAllowed: false`), exact `redirectUris` (`https://<AGENTFORGE_DOMAIN>/api/v1/auth/callback`), exact `webOrigins` (`https://<AGENTFORGE_DOMAIN>`), `##`-delimited `post.logout.redirect.uris` (`https://<AGENTFORGE_DOMAIN>/##https://<AGENTFORGE_DOMAIN>/login`), zero `users`, and zero client `secret`.
2. **Import & Secret Extraction:** Import JSON into your external HTTPS Keycloak `26.1.4+` cluster, copy the generated `agentforge-web` confidential client secret into `/etc/agentforge/secrets/oidc_web_secret` (`0440 root:10001`), and verify discovery from the AgentForge host: `curl -fsS https://<KEYCLOAK_DOMAIN>/realms/agentforge/.well-known/openid-configuration`.
3. **BFF PKCE S256 & CSRF Behavior (`backend/app/api/routes/auth.py`):**
   - Browser never receives access/refresh tokens (`localStorage`/`sessionStorage` stay empty).
   - `GET /api/v1/auth/login` sets `HttpOnly` `agentforge_oidc_state` cookie and persists single-use state + PKCE verifier in SQLite `oidc_auth_states`.
   - `GET /api/v1/auth/callback` validates binding cookie, exchanges code server-side, validates ID + access tokens, creates SHA-256 hashed server session in `bff_sessions`, and sets `agentforge_session` (`HttpOnly`, `Secure`, `SameSite=Lax`) and `agentforge_csrf`.
   - Mutating routes require matching `X-CSRF-Token` header and exact `Origin` matching `APP_PUBLIC_BASE_URL` / `CORS_ORIGINS`.
4. **No Automatic Email Linking:** `SqliteIdentityStore.resolve_or_provision_oidc_identity()` resolves users strictly by `(issuer, subject)`. Matching email addresses across different issuers or pre-existing local accounts **never** merge or overwrite users.
5. **Bootstrap Administrator & Repository ACL Provisioning:**
   - Assigning Keycloak realm role `administrator` grants AgentForge `ApprovalRole.ADMIN`, **NOT** automatic repository ACLs (`keycloak` OIDC identities are blocked from `ADMIN` repo/release bypasses).
   - Grant initial admin users explicit per-repository ACLs (`READ`/`TRIAGE`/`WRITE`/`APPROVE`/`RELEASE`/`ADMIN`) via an existing `ADMIN` calling `POST /api/v1/auth/users/{actor_id}/permissions` (with CSRF + `Origin`), or seed initial bootstrap operator ACLs during controlled maintenance using `SqliteIdentityStore.grant_repository_permission()` inside the stopped/maintenance container context, then rotate/revoke temporary bootstrap privileges cleanly.
6. **Recovery If Initial Administrator Is Unavailable:**
   - **Keycloak Master Admin Unavailable:** Use the external Keycloak host console / `kcadm.sh` or emergency password reset directly inside Keycloak's PostgreSQL-backed admin plane per Keycloak documentation (protected by host SSH & PostgreSQL access controls — never leave `admin` passwords or OTP bypasses unmonitored).
   - **AgentForge Repo-Admin Unavailable:** With audited operator sign-off, take an online DB backup first (`scripts/db_backup.py`), then use `SqliteIdentityStore.set_user_active(..., is_active=False)` on the compromised/departed admin's `actor_id` and `SqliteIdentityStore.grant_repository_permission()` for the designated replacement `actor_id` (every mutation writes an immutable row in `identity_audit_events`). Never re-enable static shared `API_KEY` as a backdoor.

---

## E. First Deployment Procedure

1. **Preflight Checks (Host):**
   ```bash
   # Verify TLS config syntax with UID 101 writable tmpfs (replace vars cleanly in temp file)
   docker run --rm --user 101:101 \
     --tmpfs /run:uid=101,gid=101 \
     --tmpfs /var/cache/nginx:uid=101,gid=101 \
     -v /tmp/default.conf:/etc/nginx/conf.d/default.conf:ro \
     -v "$(pwd)/deploy/nginx/security-headers-tls.conf:/etc/nginx/snippets/security-headers-tls.conf:ro" \
     -v /etc/agentforge/tls/tls.crt:/etc/nginx/tls/tls.crt:ro \
     -v /etc/agentforge/tls/tls.key:/etc/nginx/tls/tls.key:ro \
     nginx:1.27-alpine@sha256:65645c7bb6a0661892a8b03b89d0743208a18dd2f3f17a54ef4b76fb8e2f2a10 \
     nginx -t

   # Validate Compose & Settings safety rules without starting traffic
   docker compose -f docker-compose.prod.yml -f /etc/agentforge/docker-compose.secrets.yml config -q
   docker compose -f docker-compose.prod.yml -f /etc/agentforge/docker-compose.secrets.yml \
     run --rm --no-deps --entrypoint python agentforge -c \
     "from backend.app.core.config import settings; errs = settings.validate_configuration(); assert errs == [], errs"
   ```
2. **Build & Start:**
   ```bash
   docker build -f sandbox/Dockerfile -t agentforge-sandbox:latest -t agentforge-sandbox:0.11.0 .
   docker compose -f docker-compose.prod.yml build
   docker compose -f docker-compose.prod.yml -f /etc/agentforge/docker-compose.secrets.yml up -d
   ```
3. **Verify Health, Readiness & Logs:**
   ```bash
   docker compose -f docker-compose.prod.yml ps
   curl -fsS https://<AGENTFORGE_DOMAIN>/healthz
   curl -fsS https://<AGENTFORGE_DOMAIN>/api/v1/health
   curl -fsS https://<AGENTFORGE_DOMAIN>/api/v1/ready
   # Expect HTTP 401 on metrics when unauthenticated:
   curl -s -o /dev/null -w "%{http_code}\n" https://<AGENTFORGE_DOMAIN>/api/v1/metrics
   docker logs --tail 50 agentforge-app
   ```
   Expected startup logs emit structured JSON lines containing `"AgentForge 0.11.0 starting up in production environment."` with zero credential strings.
4. **OIDC Login & Governance Smoke Check:**
   - Open `https://<AGENTFORGE_DOMAIN>/` in a standard browser with **trusted CA** (no cert bypass), complete Keycloak PKCE login, inspect `GET /api/v1/auth/session` (`200`), verify `localStorage`/`sessionStorage` contain zero tokens, test CSRF + SoD + `dry_run` release, then log out and verify `/api/v1/auth/session` returns `401`.
5. **Certificate Renewal Deploy Hook (Safe Single-File Inode Reload):**
   When replacing `/etc/agentforge/tls/tls.crt` and `tls.key`, **recreate `tls-proxy`** rather than running `nginx -s reload` so Docker refreshes bind-mounted host file inodes:
   ```bash
   docker compose -f docker-compose.prod.yml -f /etc/agentforge/docker-compose.secrets.yml \
     up -d --force-recreate --no-deps tls-proxy
   docker exec agentforge-tls-proxy nginx -t
   ```
6. **Safe Rollback Boundaries & Troubleshooting:**
   - Never run `docker compose down -v`.
   - Before rolling back versions, run `scripts/db_backup.py` first (`db_operations_runbook.md`), stop ingress/backend (`docker compose -f docker-compose.prod.yml stop tls-proxy agentforge`), restore matching `.db` + `agentforge-artifacts` snapshot if schema/data changed, and revert container image tags/digests.
   - **Startup fails with `Configuration validation failed`:** Check `docker logs agentforge-app` for exact `validate_configuration()` field error (common causes: `http://` OIDC URL, `CORS_ORIGINS=["*"]`, `RATE_LIMIT_TRUSTED_PROXIES` mismatch with `TLS_PROXY_INTERNAL_IP`, or missing `*_FILE` regular file).
   - **Ready returns `503` with `docker_sandbox: unavailable`:** Check `agentforge-execution-broker` and `agentforge-docker-proxy` health and matching `EXECUTION_BROKER_AUTH_TOKEN_FILE`.
