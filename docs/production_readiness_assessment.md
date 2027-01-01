# AgentForge — Phase 5.12 Comprehensive Production Readiness & Deployment Gap Assessment

- **Repository:** `D:\00. GITHUB\AgentForge` (`swikarb69/AgentForge`)
- **Audited Branch / Commit:** `main` at `93b3fdf9a6d8f134016cb2a5b68b3db290957a03` (`ci: fix Ubuntu TLS validation and backend E2E dependencies`)
- **Remote Synchronization:** `origin/main` = `93b3fdf9a6d8f134016cb2a5b68b3db290957a03` (`0` ahead / `0` behind)
- **Latest Verified CI Run:** GitHub Actions Run [`52506889375`](https://github.com/swikarb69/AgentForge/actions/runs/52506889375) (`event: push`, `head_sha: 93b3fdf9a6d8f134016cb2a5b68b3db290957a03`, **`9/9` jobs `completed / success`**)
- **Assessment Type:** Strictly Read-Only Audit (no source/config modifications, commits, pushes, tags, Docker mutations, or provisioning executed)

---

## Executive Summary & Final Verdict

AgentForge's application security architecture, non-root container isolation, OIDC PKCE + HttpOnly/CSRF BFF sessions, per-repository authorization boundaries, SHA-256 artifact-bound approval governance, SQLite WAL backup/restore tooling, and automated CI/CD pipeline (`9/9` passing jobs on commit `93b3fdf`) form a strong software baseline. However, **successful CI and isolated local staging do not equate to live production acceptance**: external infrastructure does not exist yet, and specific technical/documentation gaps remain around HTTP rate limiting, non-SQLite in-memory subsystem lookups, live real-CA/positive-release acceptance testing, and contradictions in older runbook files.

**Final Verdict:** **`2. CONDITIONALLY READY — EXTERNAL BLOCKERS REMAIN`**

---

## Part A — Baseline Verification

| Baseline Check | Observed State |
|---|---|
| Repository root & branch | `D:\00. GITHUB\AgentForge` on `main` |
| Local `HEAD` & `origin/main` | Both equal `93b3fdf9a6d8f134016cb2a5b68b3db290957a03` |
| Working tree cleanliness at audit start | Clean (no modified tracked files, no staged changes, no untracked files; `Test-Path docs/production_readiness_assessment.md` = `False`) |
| Tags | Only pre-existing `v0.11.0` (`1d5f9ecf0ea6dbd3e7eed0dfdb2daea4c183725c`) |
| Remote CI (`52506889375`) | Triggered by `push` to `main` at exact SHA `93b3fdf9a6d8f134016cb2a5b68b3db290957a03`; all `9` jobs completed `success` (`lint-and-format`, `type-check`, `security-scan`, `test-suite`, `runtime-isolation`, `broker-compose-e2e`, `frontend-quality`, `compose-and-config-validation`, `container-build`) |
| Existing deployment & runbook artifacts | `docker-compose.yml`, `docker-compose.prod.yml`, `docker-compose.frontend.yml`, `docker-compose.keycloak.yml`, `Dockerfile`, `frontend/Dockerfile`, `sandbox/Dockerfile`, `deploy/nginx/*`, `deploy/keycloak/agentforge-realm.json`, `deploy/secrets/*`, `scripts/db_backup.py`, `scripts/db_restore.py`, `scripts/render_keycloak_realm.py`, and production docs under `docs/` |

---

## Part B — Production Architecture Verification (Code vs. Docs)

1. **FastAPI Backend (`backend/app/main.py`, `backend/app/core/config.py`):**
   - Production startup enforces `settings.validate_configuration()` inside `lifespan()` and raises `RuntimeError` (fail-closed) when `ENVIRONMENT=production` has any violation; `/docs`, `/redoc`, and `/openapi.json` are disabled (`None`) when `settings.is_production` is true.
   - `RequestSizeLimitMiddleware` enforces `MAX_REQUEST_BODY_BYTES` (`2_097_152` bytes / 2 MB) on ASCII `Content-Length`, conflicting duplicate `Content-Length` headers (`400`), streamed chunked payloads (`413`), and disconnect aborts cleanly.
   - **Gap Observed:** FastAPI contains **no request rate limiting middleware** on public/auth or expensive generation endpoints.
2. **React Frontend (`frontend/Dockerfile`, `deploy/nginx/agentforge.conf`, `frontend/src/lib/api/client.ts`):**
   - Built with `node:24-alpine@sha256:deb5d667...` and served by non-root `nginxinc/nginx-unprivileged:1.27-alpine@sha256:65e3e85d...` (`UID/GID 101`) proxying `/api/` to `http://agentforge:8000` with `10s`/`60s`/`60s` timeouts and `client_max_body_size 2m`.
   - Frontend client uses same-origin `window.location.origin` paths, sends `credentials: 'include'`, attaches `X-CSRF-Token` from non-HttpOnly `agentforge_csrf` cookie, and never stores OAuth tokens in `localStorage`/`sessionStorage`.
3. **Nginx TLS Reverse Proxy (`deploy/nginx/agentforge-tls.conf.template`, `security-headers-tls.conf`):**
   - Enforces `TLSv1.2` + `TLSv1.3`, strong AEAD ciphers, `ssl_session_tickets off`, `server_tokens off`, `X-Forwarded-Proto https`, and header deduplication via `proxy_hide_header` before applying `security-headers-tls.conf` (`Strict-Transport-Security: max-age=31536000; includeSubDomains` at TLS edge only).
   - **Gaps Observed:** SPA CSP in `agentforge-tls.conf.template` allows `'unsafe-inline'` in `script-src` and `style-src`; Nginx templates define **no `limit_req_zone` / rate limiting**.
4. **Keycloak OIDC/BFF Authentication (`backend/app/api/routes/auth.py`, `backend/app/approval/oidc.py`, `backend/app/approval/identity_store.py`):**
   - Uses Authorization Code Flow + PKCE `S256` (`oidc.py`, `auth.py`), short-lived single-use `state`/`nonce` bound to `HttpOnly` cookie (`agentforge_oidc_state`), open-redirect validation (`validate_safe_redirect_path`), ID-token `nonce` + subject match against access token, asymmetric algorithm allowlist (`RS256`, `PS256`, `ES256`; forbids `none` and HMAC), explicit `iss`/`aud`/`azp`/`email_verified` validation, and SHA-256 hashed server-side `bff_sessions` with logout revocation.
5. **Execution Broker & Docker Isolation (`backend/app/execution/broker.py`, `Dockerfile`, `docker-compose.prod.yml`):**
   - `app-runtime` omits Docker CLI (`docker` absent from `agentforge:0.11.0`) and delegates exclusively over `agentforge-internal` to `execution-broker` (`broker-runtime`) with mandatory `EXECUTION_BROKER_AUTH_TOKEN` / `*_FILE` verified via `hmac.compare_digest` (`verify_broker_auth`).
   - `execution-broker` communicates over `broker-internal` (`internal: true`) with `tecnativa/docker-socket-proxy@sha256:be1ac64f...` (`BUILD=0`, `EXEC=0`, `SECRETS=0`, `NETWORKS=0`, `:ro` socket) and enforces server-owned ceilings (`60s`, `512 MB`, `2.0 CPU`, `64` PIDs, `--network none`, `--read-only`).
6. **Repository Authorization & ACL Enforcement (`backend/app/approval/authorization.py`, `backend/app/api/dependencies.py`):**
   - Centralized `enforce_route_repo_permission` / `enforce_hidden_resource_read` gates every repo-scoped endpoint; shared `X-API-Key` never acts as user identity on repo endpoints; when `actor.auth_provider == "keycloak"`, `requester` role never substitutes for missing repository `WRITE` permission.
7. **Approval & Release Governance (`backend/app/approval/service.py`, `release_service.py`, `governance_store.py`):**
   - Cryptographic SHA-256 verification of UTF-8 bound patch bytes occurs inside `ControlledReleaseService`, immutable audit hash chains use SQLite triggers, and Separation of Duties blocks requester self-approval.
8. **SQLite Persistence & Backup/Restore (`backend/app/core/db_maintenance.py`, `scripts/db_backup.py`, `scripts/db_restore.py`, `backend/app/orchestration/storage.py`):**
   - SQLite stores enable WAL mode and `busy_timeout=30000` (`agentforge-storage` volume), with atomic online `.backup()`, SHA-256 `.sha256.json` manifests, and fail-closed restore checks.
   - **Architecture Gap Observed:** Source inspection confirmed `debugging/service.py`, `execution/service.py`, `generation/service.py`, and `review/service.py` retain in-memory `self._* : dict[...]` state in worker RAM (not persisted across container restarts), and SQLite limits `agentforge-app` strictly to single-replica deployment.
9. **Gemini AI Provider & Credential Handling (`backend/app/generation/provider.py`, `backend/app/core/config.py`):**
   - Uses `google-genai` SDK with `api_version="v1beta"`, `httpx.AsyncClient` lifecycle managed cleanly in `lifespan`, ms timeout conversion, `SecretStr` storage, `_read_secret_file()` validation, and `_redact()` filtering in provider exceptions.
10. **Logging, Metrics & Monitoring (`backend/app/core/logging_config.py`, `backend/app/core/telemetry.py`):**
    - Structured JSON logging (`LOG_FORMAT=json`) scrubs Bearer tokens, Google/GitHub/OpenAI keys, and session/state cookies; `/api/v1/metrics` requires authentication in production (`PUBLIC_METRICS_ENABLED=false`).
    - **Operational Gap Observed:** `/api/v1/metrics` serves custom JSON rather than Prometheus/OpenTelemetry scrape metrics, and external alerting/log shipping are not provisioned.
11. **Docker Compose Production Stack (`docker-compose.prod.yml`, `deploy/secrets/docker-compose.secrets.example.yml`):**
    - External images pinned by SHA-256 digest (`docker-proxy`, `nginx:1.27-alpine`, `python:3.13-slim`, `node:24-alpine`, `nginxinc/nginx-unprivileged:1.27-alpine`); `agentforge` and `frontend` bind zero host ports; `read_only: true`, `cap_drop: [ALL]`, `no-new-privileges:true`, and resource limits are enforced; built images (`agentforge:0.11.0`, `agentforge-broker:0.11.0`, `agentforge-frontend:0.11.0`) use local tags until pushed by digest to a private registry.
12. **Health Checks & Service Recovery:**
    - Ordered `depends_on: condition: service_healthy` across `docker-proxy -> execution-broker -> agentforge -> frontend -> tls-proxy`; `restart: unless-stopped`; `/api/v1/ready` verifies storage, broker, configuration safety rules, and OIDC config (`503` when broker stops).

---

## Part C — Security Readiness & Invariant Verification

Every mandatory security invariant was verified directly in source and configuration:

- `AUTO_MERGE_ALLOWED=false`: Verified in `config.py`, `docker-compose.prod.yml`, `approval` release service, and `validate_configuration()`.
- `HOST_EXECUTION_FALLBACK_ALLOWED=false`: Verified in `config.py`, `docker-compose.prod.yml`, and broker fail-closed path (`broker.py`).
- Human approval mandatory: Verified in `approval` routes/readiness/release boundaries.
- Broker authentication mandatory: `broker_lifespan()` fails closed if `EXECUTION_BROKER_AUTH_TOKEN` / `*_FILE` is empty (`broker.py`); `/v1/execute` enforces `verify_broker_auth`.
- No automatic identity linking by email: `SqliteIdentityStore.resolve_or_provision_oidc_identity()` (`identity_store.py:914-979`) resolves strictly by `(issuer, subject)` and never queries/merges on `email`.
- Global `ADMIN` does not grant repository ACL access: Confirmed via `AuthorizationEngine` + real-backend Playwright E2E persona `carol.kcadmin` (Keycloak `administrator` role sees zero unauthorized repos).
- No Gemini credentials in frontend, logs, prompts, or Git: Stored as `SecretStr`, excluded from broker/sandbox/frontend, scrubbed by `RedactingLogFilter` & `provider._redact()`, zero hits in Git.
- **Security Controls Missing or Qualified:** No HTTP/Nginx rate limiting (`P1`), `'unsafe-inline'` in SPA CSP (`P2`), internal `SecurityHeadersMiddleware` emits HSTS over internal HTTP (stripped & re-set by `tls-proxy`), backup manifests provide SHA-256 integrity without built-in backup encryption (`age`/`gpg` external encryption documented, pending automation).

---

## Part D — Infrastructure Readiness (Code vs. External Provisioning)

- **Implemented & Validated in Repo / CI / Local Rehearsal:** Dockerfiles, `docker-compose.prod.yml`, secret overlay example (`*_FILE`), `render_keycloak_realm.py`, Nginx TLS config (`nginx -t`), SQLite WAL & `db_backup.py`/`db_restore.py`, cutover docs/checklists.
- **Require External Provisioning (None Live Yet):** Production Linux host (`>=4 vCPU / 8-16 GB RAM / NVMe`), hosting provider & region selection, domain registration & DNS records (`<AGENTFORGE_DOMAIN>`, `<KEYCLOAK_DOMAIN>`), CA-issued TLS certificate & Certbot renewal timer, external PostgreSQL-backed Keycloak 26.1.4+ cluster, `/etc/agentforge/secrets/` root-owned files, `ufw`/Cloud SG firewall, automated 6-hourly cron backup + encrypted off-server object storage, monthly restore drill, external monitoring/alerting stack, and verified SMTP relay (only needed if future email notifications/Keycloak email verification are activated — AgentForge itself has no built-in SMTP client).

---

## Part E — Deployment Documentation Audit Findings

Inspecting all deployment/operational guides revealed discrepancies between the Phase 5.7/5.8 guides (accurate) and two earlier Phase 5 docs (not yet synchronized):

1. **[docs/production-cutover-runbook.md](file:///D:/00. GITHUB/AgentForge/docs/production-cutover-runbook.md) (Contradictions & Unsafe Legacy Commands):**
   - Section D Step 4 shows `docker run --rm --user 101:101 ... nginx -t` **without** `--tmpfs /run:uid=101,gid=101 --tmpfs /var/cache/nginx:uid=101,gid=101`, which deterministically fails non-root `nginx -t` on Linux (`open() "/run/nginx.pid" failed (13: Permission denied)`).
   - Section D Step 5 instructs `docker exec agentforge-tls-proxy nginx -s reload` after atomic cert replacement, directly contradicting [docs/production-tls-setup.md](file:///D:/00. GITHUB/AgentForge/docs/production-tls-setup.md) (single-file bind mounts in `docker-compose.prod.yml` pin the old inode until `tls-proxy` is recreated via `up -d --force-recreate --no-deps tls-proxy`).
   - Section A Step 2 mentions `0600` private-key mode without specifying `root:101` group `0640` permissions needed for container UID `101`.
2. **[docs/deployment.md](file:///D:/00. GITHUB/AgentForge/docs/deployment.md) (Incomplete Production Command):**
   - Section 5 lists bare `docker compose -f docker-compose.prod.yml up -d` without mentioning required interpolation env vars (`OIDC_ISSUER_URL`, `APP_PUBLIC_BASE_URL`, `CORS_ORIGINS`, `TLS_CERT_PATH`, `TLS_KEY_PATH`), the `*-secrets` overlay (`*_FILE`), or building `agentforge-sandbox:latest`.
3. **[.env.example](file:///D:/00. GITHUB/AgentForge/.env.example) (Incomplete Coverage):**
   - Mentions `*_FILE` briefly in a comment (`line 121`) without listing `SECRET_KEY_FILE`, `API_KEY_FILE`, `GEMINI_API_KEY_FILE`, `EXECUTION_BROKER_AUTH_TOKEN_FILE`, `OIDC_WEB_CLIENT_SECRET_FILE`, `GITHUB_TOKEN_FILE`, or `BFF_STATE_COOKIE_NAME` / `BFF_CSRF_COOKIE_NAME` as explicit keys, while [deploy/secrets/README.md](file:///D:/00. GITHUB/AgentForge/deploy/secrets/README.md) documents them accurately.
4. **Missing Historical Audit File (Already Disclosed):**
   - `docs/phase-5.6-independent-commit-readiness-audit.md` does not exist on disk (transparently noted in `docs/phase-5.7-release-finalization.md`).

---

## Part F — Evidence-Based Readiness Matrix

| Area | Status | Evidence | Remaining Work |
|---|---|---|---|
| CI/CD Pipeline (`9/9` Jobs) | **VERIFIED** | Remote GitHub Actions Run [`52506889375`](https://github.com/swikarb69/AgentForge/actions/runs/52506889375) at `93b3fdf` (`all 9 jobs success`) | None for repository CI |
| Core Application Security Invariants & Governance | **VERIFIED** | `config.py`, `broker.py`, `authorization.py`, `identity_store.py`, `release_service.py`, `test_security_hardening.py` (`22 passed`), Playwright real-backend E2E | Keep re-verifying in cutover gate Step 20–24 |
| Container Hardening, Non-Root & Broker Isolation | **VERIFIED** | `Dockerfile`, `frontend/Dockerfile`, `docker-compose.prod.yml`, `sandbox/Dockerfile`, CI `broker-compose-e2e` & `runtime-isolation` (`success`), local UID `101` `nginx -t` | Push internal built images to private registry pinned by SHA-256 digest if using remote registry |
| Request Body Size Limits | **VERIFIED** | `RequestSizeLimitMiddleware` (`main.py`), Nginx `client_max_body_size 2m`, adversarial ASGI tests | None |
| HTTP / Auth / Generation Rate Limiting | **NOT VERIFIED** | Search across `backend/` & `deploy/` confirmed **zero** `limit_req` / API rate-limiting code exists | Implement Nginx `limit_req_zone` (or upstream WAF/API limiter) before public internet exposure (`P0/P1`) |
| Production CSP Strictness (`script-src`) | **PARTIALLY VERIFIED** | `agentforge-tls.conf.template` enforces strict headers & HSTS, but retains `'unsafe-inline'` in `script-src` | Verify Vite production build works without `script-src 'unsafe-inline'` and tighten header (`P2`) |
| Persistence Across App Restarts | **PARTIALLY VERIFIED** | Workflows (`STORAGE_BACKEND=sqlite`), approvals, vault, identities, BFF sessions, & audit persist in SQLite WAL (`db_backup.py`/`db_restore.py` unit-tested); `generation`/`execution`/`debugging`/`review` use in-memory dicts | Keep SQLite strictly single-instance; accept ephemeral RAM loss of sub-stage lookup dicts on restart or migrate remaining dicts to SQLite/Postgres (`P1`/`P2`) |
| Positive `release` (`dry_run`) + Trusted CA Browser Flow | **PARTIALLY VERIFIED** | Covered in local Playwright + FastAPI E2E (`real-backend.spec.ts`); Phase 5.4.1 rehearsal used `ignoreHTTPSErrors: true` on self-signed cert & tested negative `403` dry-run denial in live rehearsal | Execute Cutover Checklist Steps `18` & `23` against real CA + live `release`-ACL actor |
| Production Deployment Docs Consistency | **PARTIALLY VERIFIED** | Phase 5.8 docs (`production-tls-setup.md`, `production-cutover-checklist.md`, `deploy/secrets/*`) accurate; older `production-cutover-runbook.md` Section D & `deployment.md` Section 5 conflict/omit steps | Synchronize `production-cutover-runbook.md` & `deployment.md` with Phase 5.8 corrections (`P0`) |
| Linux Production Host, Provider & Firewall | **BLOCKED BY EXTERNAL RESOURCE** | Architecture & sizing documented in `docs/production-server-setup.md` | Purchase/provision VPS or cloud VM, configure `ufw`/Cloud SG (`443` only, restricted SSH), install Docker CE |
| Domain, DNS & Trusted Public CA TLS Certs | **BLOCKED BY EXTERNAL RESOURCE** | Topology & Nginx/ACME guides in `docs/production-dns-setup.md`, `docs/production-tls-setup.md` | Acquire domain, publish `A`/`AAAA`/`CAA` DNS records, issue Let's Encrypt/CA cert, enable systemd renewal timer recreating `tls-proxy` |
| External Keycloak 26.x + Dedicated PostgreSQL | **BLOCKED BY EXTERNAL RESOURCE** | Rehearsed locally with `quay.io/keycloak/keycloak:26.1.4`; renderer tested in CI | Deploy managed/dedicated HTTPS Keycloak 26.1.4+ + Postgres 16.8+, import rendered prod realm, configure MFA on bootstrap admin |
| On-Host Production Secrets (`/etc/agentforge/secrets/`) | **BLOCKED BY EXTERNAL RESOURCE** | Overlay & `*_FILE` schema validated (`config -q` exit `0`) | Provision `0440 root:10001` files (`broker_auth_token`, `oidc_web_secret`, `gemini_api_key`, optional `github_token`) directly on server |
| Automated Off-Host Backups, Encryption & Restore Drill | **BLOCKED BY EXTERNAL RESOURCE** | `db_backup.py` & `db_restore.py` unit-tested on SQLite WAL | Configure encrypted (`age`/`gpg`/KMS) 6-hourly cron + off-server object storage + Keycloak `pg_dump` + run live drill |
| External Monitoring, Log Aggregation & Alerting | **BLOCKED BY EXTERNAL RESOURCE** | JSON redacting logs & authenticated `/api/v1/metrics` implemented | Deploy log shipper, uptime/TLS expiry probes, disk/readiness alerting |
| SMTP Outbound Email Service | **NOT APPLICABLE** | Confirmed no SMTP client in AgentForge today (`production-cutover-checklist` / `runbook` notes Keycloak optional email only) | Configure Keycloak SMTP separately only if email verification/password reset via Keycloak is enabled |

---

## Part G — Prioritized Action Plan

### P0 — Must Be Resolved Before Production Cutover

1. **Synchronize Older Deployment Docs with Verified Phase 5.8 Procedures**
   - *Requirement:* Fix `Section D` steps 2, 4, and 5 of `docs/production-cutover-runbook.md` (add `--tmpfs /run:uid=101,gid=101 --tmpfs /var/cache/nginx:uid=101,gid=101`, change `nginx -s reload` to `docker compose ... up -d --force-recreate --no-deps tls-proxy`, clarify `0640 root:101` key permissions) and update `docs/deployment.md` Section 5 (document required env vars, secret overlay, and `sandbox/Dockerfile` build).
   - *Why:* Prevents operators from following stale commands that fail pre-flight `nginx -t` or silently serve expired TLS certificates after 60 days.
   - *Files:* `docs/production-cutover-runbook.md`, `docs/deployment.md` (optional `.env.example` comment polish).
   - *Dependencies / Cost:* None (`$0`, no external infra).
   - *Acceptance Criteria:* Both documents match `docs/production-tls-setup.md` and `docs/production-cutover-checklist.md`; `nginx -t` example exits `0` cleanly.

2. **Provision External Production Infrastructure, DNS, Trusted CA TLS & External Keycloak 26.x**
   - *Requirement:* Execute `docs/production-cutover-checklist.md` Steps `1–15`: provision Linux LTS host (`>=4 vCPU / 8-16 GB RAM`), firewall (`443/tcp`), DNS records, CA-issued TLS cert, hardened HTTPS Keycloak 26.1.4+ with Postgres `pg_dump` backup, rendered realm, and `/etc/agentforge/secrets/` (`0440 root:10001`).
   - *Why:* Zero production environment or identity/TLS trust exists today.
   - *Files:* `docs/production-server-setup.md`, `docs/production-dns-setup.md`, `docs/production-tls-setup.md`, `docs/production-keycloak-setup.md`, `deploy/secrets/docker-compose.secrets.example.yml`.
   - *Dependencies / Cost:* **Requires external spending / infrastructure** (VPS/cloud host + domain + object storage).
   - *Acceptance Criteria:* `settings.validate_configuration() == []`, `docker compose ... config -q` exits `0`, OIDC discovery returns `200` over trusted HTTPS.

3. **Configure Edge Rate Limiting Before Exposing to Public Internet**
   - *Requirement:* Add Nginx `limit_req_zone` / `limit_req` rules (in `deploy/nginx/agentforge-tls.conf.template` or upstream Cloud WAF/ALB) protecting `/api/v1/auth/*` and `/api/v1/generation/create` against credential stuffing, state-table exhaustion, and Gemini cost/quota abuse.
   - *Why:* FastAPI and Nginx currently impose payload size caps (`2m`) but zero request-rate limits.
   - *Files:* `deploy/nginx/agentforge-tls.conf.template` (or external WAF config).
   - *Dependencies / Cost:* Code/template update (`$0`) OR cloud WAF feature (optional spending).
   - *Acceptance Criteria:* Excessive burst requests to `/api/v1/auth/login` or `/api/v1/generation/create` return HTTP `429` cleanly while normal UI flows pass untouched; `nginx -t` exits `0`.

4. **Execute Pre-Traffic Cutover & Security Acceptance Gates**
   - *Requirement:* Execute `docs/production-cutover-checklist.md` Steps `16–28`: trusted-CA Chromium test without `ignoreHTTPSErrors`, real Keycloak SSO + logout, negative ACL tests, Gemini smoke test, SoD block, positive `dry_run` release with `release` ACL (`HTTP 201`), hash-chain `audit/verify`, and isolated `/tmp/drill` `db_restore.py` test.
   - *Why:* Closes remaining Phase 5.4.1 evidence gaps under actual production TLS and Keycloak.
   - *Files:* `docs/production-cutover-checklist.md`.
   - *Dependencies / Cost:* Depends on P0 items 1–3 (**external infrastructure active**).
   - *Acceptance Criteria:* All `28` checklist steps pass with retained non-secret evidence.

### P1 — Required for Reliable Continuous Production Operation

5. **Automate Encrypted Off-Server Backups & Monthly Restore Drills**
   - *Requirement:* Schedule 6-hourly cron/systemd timers running `scripts/db_backup.py`, Keycloak `pg_dump -Fc`, client-side encryption (`age`/`gpg`/KMS), off-server bucket sync, and automated disk/backup-failure alerts.
   - *Why:* Unencrypted or host-local-only backups fail on VM/disk loss.
   - *Files:* `scripts/db_backup.py`, `scripts/db_restore.py`, `docs/production-backup-recovery.md`.
   - *Dependencies / Cost:* **Requires external object storage bucket** (S3/R2/B2).
   - *Acceptance Criteria:* Automated off-server `.db` + `.sha256.json` + `.dump` upload verified by non-prod restore drill (`integrity_check == "ok"`).

6. **Configure Production Monitoring, Log Aggregation & TLS Expiry Alerting**
   - *Requirement:* Forward `LOG_FORMAT=json` container logs, probe `https://<AGENTFORGE_DOMAIN>/healthz` + `/api/v1/ready`, alert on cert `<14d` remaining / Certbot timer failure, and monitor disk `>=75%`/`85%`.
   - *Why:* Currently telemetry exists only as in-process JSON metrics without external alerting or log retention.
   - *Files:* `backend/app/core/telemetry.py`, `backend/app/core/logging_config.py`, `docs/production-tls-setup.md`.
   - *Dependencies / Cost:* **Requires external monitoring/alerting endpoint** (e.g., managed monitoring, Prometheus/Alertmanager, or Uptime check).
   - *Acceptance Criteria:* Synthetic readiness degradation, test cert-expiry warning, and container log ingestion alert cleanly to operator channels.

7. **Document/Persist Volatile Sub-Stage Lookup Caches (`generation`/`execution`/`debugging`/`review`)**
   - *Requirement:* Either persist lookup records (`generation_service._results`, `execution`, `debugging`, `review`) into SQLite or explicitly treat them as transient task telemetry backed by durable `agentforge-artifacts` + SQLite `workflows`/`approval_requests`.
   - *Why:* Restarting `agentforge-app` drops in-memory `GET /api/v1/generation/{id}` / review / execution dictionary lookups even though workflows and approvals persist.
   - *Files:* `backend/app/generation/service.py`, `backend/app/execution/service.py`, `backend/app/debugging/service.py`, `backend/app/review/service.py`.
   - *Dependencies / Cost:* Internal Python engineering (`$0`).
   - *Acceptance Criteria:* Container restart preserves critical workflow/approval governance continuity and lookup behavior matches operator expectations.

### P2 — Post-Launch Hardening & Scalability Improvements

8. **SQLite-to-PostgreSQL Migration for Multi-Replica High Availability**
   - *Requirement:* Implement `psycopg` v3 async stores with row-level locks (`SELECT ... FOR UPDATE`), connection pooling, and PL/pgSQL audit immutability triggers before scaling beyond `1` `agentforge-app` instance.
   - *Files:* `backend/app/orchestration/storage.py`, `backend/app/approval/*_store.py`, `backend/app/core/config.py`.
   - *Dependencies / Cost:* **External managed PostgreSQL (`$`)**.
   - *Acceptance Criteria:* Zero SQLite write lock contention across `>=2` backend replicas under concurrency tests.

9. **Tighten Production CSP (`script-src`) & Pin Internal Registry Image Digests**
   - *Requirement:* Remove `'unsafe-inline'` from `script-src` in `deploy/nginx/agentforge-tls.conf.template` (verify Vite `index.html` needs zero inline scripts) and reference pushed `agentforge*` registry digests in `docker-compose.prod.yml`.
   - *Files:* `deploy/nginx/agentforge-tls.conf.template`, `docker-compose.prod.yml`.
   - *Dependencies / Cost:* Internal config + optional container registry (`$0`/minimal).
   - *Acceptance Criteria:* SPA loads with zero CSP violations in Chromium without `'unsafe-inline'` in `script-src`.
