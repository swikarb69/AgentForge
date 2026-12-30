# Phase 5.17A — Offline Production Deployment Rehearsal Report

- **Repository:** `D:\00. GITHUB\AgentForge` (`swikarb69/AgentForge`)
- **Branch / Audited Baseline Commit:** `main` at `495e36c8c039f3448dc7a3f6d0a64ae0da818be2`
- **Gate Matrix:** [phase_5_17a_rehearsal_gate_matrix.md](phase_5_17a_rehearsal_gate_matrix.md) (`15 PASS`, `2 PARTIAL`, `0 FAIL`, `3 NOT_VERIFIED`, `0 NOT_APPLICABLE`)
- **Verdict:** **`PASS` *(Offline Package Internally Consistent)* — NOT Yet Authorized or Provisioned for Public Production Exposure (`Phase 5.17B` Required).**

> [!IMPORTANT]
> A passing offline rehearsal proves internal consistency across Compose manifests, container contracts, Nginx/TLS templates, Keycloak realm rendering, fail-closed `*_FILE` secrets, SQLite migration/backup/restore workflows, and CI checks. **It does NOT replace live external infrastructure verification (`Phase 5.17B`).**

---

## 1. Executive Summary & Evidence Separation

All offline rehearsal stages (**Stages 0–9**) ran against strictly disposable temporary directories (`%TEMP%\af-517a-*`), unique isolated Docker networks (`agentforge-517a-int-*`, `agentforge-517a-brk-*`, `agentforge-517a-edge-*`), uniquely named temporary volumes, disposable self-signed certificates, and fake test credentials:

| Evidence Category | Summary of What Was Proven vs. Bounded |
|---|---|
| **Static Validation** | `docker-compose.prod.yml` and `deploy/secrets/docker-compose.secrets.example.yml` render cleanly (`exit 0`, `356` lines) using safe placeholders; `render_keycloak_realm.py` emits hardened `sslRequired="all"` PKCE `S256` JSON; Ruff, Ruff Format (`241` files), MyPy (`133` files), Bandit, Prettier, ESLint, TypeScript, and `git diff --check` all passed (`exit 0`). Dedicated `hadolint` CLI was unavailable locally (`NOT_VERIFIED`). |
| **Disposable Runtime Validation** | Isolated multi-container runtime (`docker-proxy` -> `execution-broker` -> `agentforge`, `frontend`, `tls-proxy` on `127.0.0.1:18449`, plus `--network none` `agentforge-sandbox`) started healthy, enforced UID `10001`/`101`, `--read-only`, `no-new-privileges`, `SIGTERM` exit `0`, TLS 1.2+ (rejecting 1.1), HSTS/CSP/XFO headers, `413` `>2MB` cap, `429` burst rate limiting, missing/empty `*_FILE` fail-closed startup, and isolated DB pre-v5 lock reclaim + backup/restore mismatch detection (`INTEGRITY_VIOLATION` when `.patch` missing; `0` violations on coordinated restore). |
| **Existing Local Environment Validation** | `8` live sandbox isolation tests (`test_docker_runtime_isolation.py`), `104` focused persistence/rate-limit/backup tests, `18` Vitest tests, and `4` Chromium Playwright E2E tests (`governance.spec.ts` + ephemeral-OIDC `real-backend.spec.ts`) passed against local runtime/harnesses. Existing `7` running + `6` exited local containers, `17` images, `10` networks, `11` volumes, `.env`, and untracked audit docs remained completely untouched. *(Note: full `pytest` in repo cwd loaded developer `.env`, causing `9` Gemini/default-config failures vs `10/10` pass under explicit `mock` CI env, and bumped `agentforge.db` mtime once at `12:55:11` with size unchanged at `245,760` bytes.)* |
| **External Infrastructure Validation** | **Not performed offline (`NOT_VERIFIED`):** real LTS VM provisioning, `ufw`/SG rules, public DNS, trusted CA cert/certbot hook, external HTTPS Keycloak `26.1.4+` + PostgreSQL `16.8+` + SMTP delivery, host POSIX `0440 root:10001` ACLs, off-host encrypted S3/bucket backups, external alerting, and remote GitHub Actions CI on commits `5.13`–`5.17A` await explicit **Phase 5.17B / push authorization**. |

---

## 2. Stage 0 & Post-Rehearsal Preservation Inventory

| Resource Class | Before Rehearsal (Stage 0) | After Rehearsal (Stage 10) | Preservation Status |
|---|---|---|---|
| **Running Containers (`7`)** | `agentforge-tls-proxy`, `agentforge-app`, `agentforge-keycloak-iso`, `agentforge-kc-postgres-iso`, `agentforge-frontend`, `agentforge-execution-broker`, `agentforge-docker-proxy` | Identical `7` running (`Up ~1 hour`, zero restarts/recreations) | **Preserved** |
| **Exited Containers (`6`)** | `agentforge-kc-tls`, `agentforge-kc-postgres-tls`, `agentforge-kc-retest`, `agentforge-kc-postgres-retest`, `agentforge-keycloak-dev`, `agentforge-keycloak-postgres` | Identical `6` exited | **Preserved** |
| **Docker Images (`17`)** | `agentforge:0.11.0` (`5d4c8f187747`), `agentforge-broker:0.11.0` (`c0270fb5e513`), `agentforge-frontend:0.11.0` (`aaabb373ef65`), `agentforge-sandbox:latest` (`f9db5a25bfef`), pinned upstream & dev images | Identical `17` images (`0` overwritten or pruned) | **Preserved** |
| **Docker Networks (`10`) & Volumes (`11`)** | `agentforge-internal`, `broker-internal`, `agentforge-storage`, `agentforge-artifacts`, `agentforge-workspaces`, `keycloak-postgres-*`, etc. | Identical `10` networks & `11` volumes (temp `agentforge-517a-*` resources cleaned individually) | **Preserved** |
| **Workspace Files & Untracked Docs** | `.env` (`289` B), `agentforge.db` (`245,760` B @ `12:12:29`), `agentforge-artifacts/` (`2`), `agentforge-workspaces/` (`0`), `backups/` absent, `2` untracked Phase 5.14/assessment docs | `.env`, artifacts, workspaces, backups, & untracked docs identical; `agentforge.db` still `245,760` B (mtime `12:55:11` from default-cwd pytest opening local `.env` DB URL cleanly without schema alteration) | **Preserved** |

---

## 3. Rehearsal Validation Details by Domain

### A. Stage 1 — Production Compose & Resource Collision Safety
- `docker compose --env-file <temp>/prod-placeholder.env -f docker-compose.prod.yml config -q` -> exit `0`.
- `docker compose --env-file <temp>/prod-placeholder.env -f docker-compose.prod.yml -f deploy/secrets/docker-compose.secrets.example.yml config -q` -> exit `0` (`356` rendered lines).
- **Network Membership Verified:**
  - `tls-proxy` (`172.30.10.250` on `agentforge-internal` + `edge-public`; **only** service with host `ports:`)
  - `frontend` (`agentforge-internal` only, `ports:` absent)
  - `agentforge` (`agentforge-internal` + `agentforge-egress`, `ports:` absent)
  - `execution-broker` (`agentforge-internal` + `broker-internal`, `ports:` absent)
  - `docker-proxy` (`broker-internal` only, `ports:` absent)
- **Operational Collision Warning:** `docker-compose.prod.yml` declares explicit `container_name:`, `networks.*.name:`, and `volumes.*.name:`. Running it directly on a host that already runs dev containers would collide even with a custom `-p` project name; therefore, production must run on its dedicated LTS host (Stage 2 isolated its rehearsal stack onto `af-517a-*` containers, `172.31.10.0/24` subnet, and temporary `agentforge-517a-*` volumes).

### B. Stage 2 — Isolated Docker Runtime Contracts
Executed an isolated 5-container stack (`tecnativa/docker-socket-proxy@sha256:be1ac64f...`, `agentforge-broker:0.11.0`, `agentforge:0.11.0`, `agentforge-frontend:0.11.0`, `nginx:1.27-alpine@sha256:65645c7bb6a0...`) plus ephemeral `agentforge-sandbox:latest` container (`run_id=27bf4838`):
- **Non-Root UIDs:** `agentforge` (`10001`), `execution-broker` (`10001`), `sandboxuser` (`10001`), `frontend` (`101`), `tls-proxy` (`101`).
- **Binary Hygiene:** `command -v docker` returned empty in `agentforge:0.11.0` (`ABSENT`) and `/usr/bin/docker` solely in `execution-broker:0.11.0`.
- **Read-Only Root & Writable Paths:** `touch /app/ro-check` failed with `Read-only file system`, while `/tmp/rw-check` and mounted temp volumes succeeded.
- **Health Checks & Startup Probes:** All containers reached `running|healthy`; `GET /api/v1/ready` inside `agentforge` returned `ready=true`, `storage=ok` (`sqlite`), `docker_sandbox={"available": true, "mode": "broker", "fallback_allowed": false}`, `configuration=ok`, `oidc=ok`. *(Initial failure before wiring isolated `docker-proxy` proved `execution-broker` fails closed `503` if Docker socket proxy is unreachable.)*
- **Graceful Shutdown (`SIGTERM`):** `docker stop -t 10` exited `0` across all four application/proxy containers.

### C. Stage 3 — TLS & Nginx Validation
- **UID `101` Static Config Test:** Rendered `deploy/nginx/agentforge-tls.conf.template` via `envsubst` inside `--user 101:101 --read-only` Nginx with `--tmpfs` on `/tmp`, `/var/run`, `/var/cache/nginx`, `/etc/nginx/conf.d` -> `nginx -t` succeeded cleanly (`syntax is ok`, `test is successful`). *(Standalone `nginx -t` requires `--add-host agentforge:127.0.0.1 --add-host frontend:127.0.0.1` when run outside the internal Compose network, matching CI.)*
- **Live Edge HTTPS Verification (`https://127.0.0.1:18449` with temp cert):**
  - Protocol policy: `TLSv1.2` negotiated; `TLSv1.1` rejected at handshake.
  - Endpoints & headers: `GET /healthz` -> `200 ok`; `GET /` -> `200` with `Strict-Transport-Security: max-age=31536000; includeSubDomains`, `X-Frame-Options: DENY`, `nosniff`, COOP, CORP, Permissions-Policy; `GET /api/v1/health` -> `200 {"status":"healthy"}` with strict `Content-Security-Policy: default-src 'self'; object-src 'none'; frame-ancestors 'none'; base-uri 'self'`.
  - Protection controls: `POST` payload `>2MB` -> `413`; unauthenticated `/api/v1/metrics` and `/api/v1/docs` -> `401` (`AuthMiddleware` precedes routing; OpenAPI schema disabled); synthetic burst of `18` requests to `/api/v1/auth/login` triggered **`429`** on requests `12–18` (`limit_req_zone agentforge_auth_edge burst=10 nodelay`; requests `1–11` returned `503` because `sso.rehearsal.invalid` has no live IdP offline).
- **Flagged Pre-Cutover Items (`R-TLS-03`):**
  1. Replace temp self-signed cert with public CA chain (`0644`/`0640 root:101`) + ACME deploy hook recreating `tls-proxy` (`--force-recreate --no-deps`).
  2. `agentforge-tls.conf.template` listens strictly on `8443 ssl` (no port 80 HTTP-to-HTTPS server block) and assumes direct client TCP connections (`$remote_addr`); if terminated behind an upstream Cloud LB/WAF, add explicit `ngx_http_realip_module` (`set_real_ip_from <EXPLICIT_LB_CIDR>`).
  3. `/` SPA block retains `'unsafe-inline'` in `script-src`/`style-src`; audit Vite production bundle before removing.

### D. Stage 4 — Keycloak & OIDC Contract Validation
- Ran [`render_keycloak_realm.py`](../scripts/render_keycloak_realm.py) targeting temp output `--public-base-url https://agentforge.rehearsal.invalid --ssl-required all` (never touching local Keycloak DB/realms).
- Confirmed rendered realm contains zero `users` and zero `secret`, enforces `sslRequired="all"`, `publicClient=false`, `standardFlowEnabled=true`, `implicitFlowEnabled=false`, `directAccessGrantsEnabled=false`, `serviceAccountsEnabled=false`, `fullScopeAllowed=false`, PKCE `S256`, exact `redirectUris` (`.../api/v1/auth/callback`), exact `webOrigins`, `##`-delimited `post.logout.redirect.uris`, `accessTokenLifespan=300`, `ssoSessionIdleTimeout=1800`, `ssoSessionMaxLifespan=28800`, `revokeRefreshToken=true`, and `refreshTokenMaxReuse=0`.
- **Flagged Dependency:** `verifyEmail=true` requires configuring an external SMTP relay inside the production Keycloak realm (`AgentForge` backend has zero SMTP client).

### E. Stage 5 — Secret-File Contract Validation
- Ephemeral container runs proved startup **fails closed (`exit 1`)** on missing `GEMINI_API_KEY_FILE`, whitespace/empty `OIDC_WEB_CLIENT_SECRET_FILE`, and empty `EXECUTION_BROKER_AUTH_TOKEN_FILE`.
- Production `Settings().validate_configuration()` returned `[]` using `:ro` fake secret mounts (`broker_auth_token`, `oidc_web_secret`, `gemini_api_key`), while `get_redacted_summary()` returned `"[CONFIGURED]"` and `docker inspect` across all `4` runtime containers contained **zero** fake secret values.

### F. Stages 6 & 8 — Database, Migration, Backup, Restore & Rollback Rehearsal
Executed isolated temporary harness (`rehearsal_stage6_8.py`) + 28 deterministic unit tests:
1. **Fresh Init & Integrity:** Verified `schema_migrations=[2,3,4,5]`, `identity_schema_migrations=[1,2,3]`, `PRAGMA foreign_keys=ON`, `PRAGMA integrity_check == "ok"`, `PRAGMA foreign_key_check == []`.
2. **Pre-v5 Upgrade & Lock Reclaim:** Seeded synthetic `v4` DB with dead `.migration.lock` -> `SqliteGovernanceStore` reclaimed stale lock, created and verified `.pre-v5.*.bak` (`source_schema_version=4`), upgraded to `v5`, and cleaned up the lock file cleanly.
3. **Coordinated Backup & Mismatch Proof:** Created `agentforge-backup.db` via [`db_backup.py`](../scripts/db_backup.py) (`integrity_check="ok"`) + `artifacts.tar` (`GEN-517A01.patch`).
   - **DB-only restore (artifacts absent):** [`db_restore.py`](../scripts/db_restore.py) restored SQLite, and `LifecycleReconciler.reconcile(dry_run=True)` immediately flagged **`integrity_violation: 1`** (`"Database generation record references missing patch file."`).
   - **Coordinated restore:** Extracted `artifacts.tar` BEFORE restoring DB (after stopping `SqliteWorkflowStore._conn` writers — proving stopping active `-wal` holders is mandatory on Windows/POSIX before `db_restore.py`), confirmed `pre_restore_snapshot_created=true`, `manifest_verified=true`, `integrity_check="ok"`, and `LifecycleReconciler` returned **`retained: 1`** with **zero violations**.
   - **Corrupt backup check:** Single-byte tamper in backup DB caused `db_restore.py` to abort (`exit 1`, `ValueError: Backup checksum mismatch...`) leaving the live target DB **bit-identical**.
- **Rollback Scope Boundary:** Reversible image-digest rollback (verified cleanly via container `SIGTERM` + unchanged schema) applies only to non-breaking code updates; any stateful schema/data rollback requires stopping writers, restoring synchronized `agentforge-artifacts` + `agentforge.db` + external Keycloak PostgreSQL `pg_restore` (which cannot be exercised until Phase 5.17B provisions external PG and off-host Object Lock storage).

### G. Stage 7 & Security Invariant Verification
Verified `AUTO_MERGE_ALLOWED=false`, `HOST_EXECUTION_FALLBACK_ALLOWED=false`, human approval SoD & SHA-256 `ArtifactBinding`, broker auth + `docker-socket-proxy` isolation + `--network none` sandbox, strict `(issuer, subject)` OIDC BFF cookies (`HttpOnly`/`Secure`/`SameSite=Lax`) with CSRF/`Origin` validation, and centralized repository ACLs (Keycloak `administrator` denied repo bypass) via Compose inspection, live container validation, and Playwright E2E.

---

## 4. Stage 9 Commands, Test Results, Failures & Skips

| Check | Exact Command | Exit Code | Exact Outcome |
|---|---|---|---|
| **Compose Validation** | `docker compose --env-file <temp>/prod-placeholder.env -f docker-compose.prod.yml [-f deploy/secrets/docker-compose.secrets.example.yml] config -q` | `0` | Valid (`356` rendered lines) |
| **Isolated Runtime (Stages 2–5)** | `python .../scratch/rehearsal_stage2_5.py` | `0` | All container, TLS `1.2/1.1`, header, `413`, `429`, Keycloak render & secret tests passed |
| **Isolated DB/DR (Stages 6 & 8)** | `python .../scratch/rehearsal_stage6_8.py` | `0` | Fresh init, pre-v5 reclaim, coordinated restore & tampered-backup fail-closed passed |
| **Ruff / Format / MyPy / Bandit** | `ruff check .`; `ruff format --check .`; `mypy backend/app`; `bandit -r backend/app -q` | `0` each | Ruff `0`, `241` formatted, `133` mypy files clean, `0` Bandit findings |
| **Focused Suites** | `pytest tests/unit/test_phase5_15_migration_backup_hardening.py tests/unit/test_rate_limiting.py tests/unit/test_phase5_14_workflow_recovery_persistence.py tests/unit/test_phase5_14_lifecycle_chaos.py tests/unit/test_phase5_14_service_histories.py tests/unit/test_db_backup_restore.py -ra --tb=short` | `0` | **`104 passed`** in `46.82s` |
| **Docker Sandbox Runtime** | `pytest tests/integration/test_docker_runtime_isolation.py -ra --tb=short` | `0` | **`8 passed`** in `11.24s` |
| **Full Backend Suite (CWD `.env` Active)** | `pytest --ignore=tests/integration/test_docker_runtime_isolation.py --ignore=tests/integration/test_compose_broker_runtime.py -ra --tb=short` | `1` | **`9 failed, 1165 passed, 5 skipped`** in `366.41s` *(Failures: `test_config.py::test_default_settings` + `8` pipeline/AI/lifespan tests loaded local `.env` Gemini config & hit transient Gemini `503`/loop teardown; Skipped: `2` `AGENTFORGE_LIVE_INTEGRATION_TESTS` Gemini, `2` OpenAI, `1` Windows symlink privilege; Ignored: `8` sandbox isolation run separately above + `test_compose_broker_runtime.py` which skips offline when `EXECUTION_BROKER_URL` unset)* |
| **Mock CI Env Verification of Failures** | `$env:AI_PROVIDER='mock'; $env:GENERATION_PROVIDER='mock'; $env:STORAGE_BACKEND='memory'; pytest <the 7 failed targets> -ra --tb=short` | `0` | **`10 passed`** in `4.07s` *(proving CI mock defaults pass cleanly)* |
| **Frontend Quality & Unit Tests** | `Set-Location frontend; npm run typecheck; npm run lint; npm run format:check; npm test` | `0` each | `typecheck`, `eslint`, `prettier`, & **`5 files / 18 tests`** passed (`8.15s`) |
| **Frontend `npm audit`** | `npm audit --omit=dev --json`; `npm audit --json` | `0` (`--omit=dev`) / `1` (full) | **`0` prod vulns** (`14` deps); **`5` dev-tool vulns** (`1` moderate `@vitest/mocker`, `2` high `jsdom`/`parse5`, `2` critical `tinypool`/`vitest`) |
| **Playwright E2E** | `Set-Location frontend; npx playwright test` | `0` | **`4 passed`** (`23.0s`: `governance.spec.ts` `1–18`, `real-backend.spec.ts` `1–12`) |
| **Dockerfile Linting (`hadolint`)** | `Get-Command hadolint`; `docker images hadolint/hadolint` | `N/A` | Not installed locally (`NOT_VERIFIED`) |
| **Git Whitespace** | `git diff --check` | `0` | Clean |
| **Remote GitHub Actions CI** | *Not run in 5.17A (`git push` unauthorized)* | `N/A` | Last remote CI green run on `93b3fdf`; commits `5.13`–`5.17A` await authorized push |

---

## 5. Remaining Phase 5.17B Prerequisites Before Public Exposure

1. Provision dedicated LTS Linux host, `ufw`/Cloud SG firewall (`443/tcp` open; `8000`/`8001`/`2375`/`5432`/`9000` blocked), NTP, `unattended-upgrades`, and `/etc/docker/daemon.json`.
2. Publish public DNS (`A`/`AAAA`/`CAA`), issue CA TLS certificates + ACME `--force-recreate` renewal hook (`R-TLS-03`), configure `AGENTFORGE_HTTPS_BIND=0.0.0.0` / `PORT=443`, and decide upstream LB `real_ip` & SPA `'unsafe-inline'` CSP hardening.
3. Deploy external HTTPS Keycloak `26.1.4+` + PostgreSQL `16.8+` (`sslmode=verify-full`, WAL PITR) + realm SMTP relay (`R-OIDC-02`), render production realm, and provision `/etc/agentforge/secrets/*` (`0440 root:10001`).
4. Implement and verify automated 6-hourly encrypted off-host DB + `agentforge-artifacts` + `pg_dump` backups, external monitoring/alerting (`R-DR-02`), and live monthly DR drill.
5. Push verified commits when authorized to capture remote GitHub Actions CI pass on latest `main`, then execute [production-cutover-checklist.md](production-cutover-checklist.md) live gates (`G-OPS-02`, `G-E2E-01`, `G-SEC-02`) before opening public traffic.
