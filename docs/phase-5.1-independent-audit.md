# AgentForge — Phase 5.1 Independent Production Hardening Audit

**Repository:** `swikarb69/AgentForge` (`main` at commit `186f07cbc6b84b5e3bab5550e17d1923b9a8405f`)
**Audit Date:** 2026-12-29
**Role:** Independent Security, DevSecOps & Reliability Audit
**Overall Verdict:** **CONDITIONAL PASS** (0 Critical, 2 High, 6 Medium, 3 Low)

---

## 1. Executive Summary

An independent, skeptical, evidence-driven audit of AgentForge's Phase 5 implementation verified that core governance, identity, isolation, secret-redaction, and SQLite backup invariants hold cleanly across code and non-destructive test runs:
- Zero critical authentication bypasses, authorization leaks, secret exposures, or governance violations (`AUTO_MERGE_ALLOWED=false`, `HOST_EXECUTION_FALLBACK_ALLOWED=false`) were found.
- Key Phase 5 hardening changes are real and verified: `OIDC_ENABLED=true` with `API_KEY_AUTH_ENABLED=false` rejects static `X-API-Key` headers fail-closed (`401`), `deploy/keycloak/agentforge-realm.json` uses Keycloak 26 `##`-delimited logout redirects including `/login`, `scripts/render_keycloak_realm.py` enforces `sslRequired="all"` HTTPS targets, `docker-compose.prod.yml` eliminates `0.0.0.0:8000` / `3000:8080` ingress exposure, `Dockerfile` removes `docker-cli`/`docker.io` from `app-runtime`, `*_FILE` secret loading rejects missing/empty secret files, and online SQLite backups capture active WAL transactions.
- **Why Verdict is CONDITIONAL PASS (not PASS):** Immutable SHA-256 digest pinning is missing on `tls-proxy` (`nginxinc/nginx-unprivileged:1.27-alpine`) and Dockerfile base images, the new `docker-compose.prod.yml` stack and 21 live Docker/broker tests remain **NOT VERIFIED** in a live runtime environment, and six concrete Medium hardening gaps (chunked/negative body size bypass on direct ASGI calls, unset `OIDC_WEB_CLIENT_SECRET` allowed at startup, optional missing backup manifest bypass, missing GitHub Actions `permissions: contents: read`, unauthenticated `/api/v1/metrics` in production, and SQLite single-writer scale / broker JSON logging) require attention before live production cutover.

---

## 2. Scope & Methodology

- Inspected Git HEAD, staged/unstaged diffs across all 21 modified tracked files and 12 untracked files.
- Audited source code directly (`backend/app/core/*`, `backend/app/main.py`, `backend/app/api/dependencies.py`, `backend/app/execution/broker.py`, `backend/app/approval/*`, `deploy/nginx/*`, `deploy/keycloak/*`, `scripts/*`, `docker-compose*.yml`, `Dockerfile`, `.github/workflows/ci.yml`, `frontend/vite.config.ts`).
- Executed isolated non-destructive adversarial probes against `RequestSizeLimitMiddleware`, `Settings.validate_configuration()`, active WAL `backup_sqlite_database()`, and `verify_sqlite_backup()` / `restore_sqlite_database()` inside temporary directories (`scratch/audit_phase5_probes.py`).
- Executed full independent static analysis and test suites (backend mock suite, frontend unit + Playwright E2E, Compose config validations, synthetic realm rendering) without altering live containers, persistent volumes, Windows root certificates, or production databases.

---

## 3. Git Baseline & Working-Tree Inventory

- **Branch & HEAD:** `main` at `186f07cbc6b84b5e3bab5550e17d1923b9a8405f` (`origin/main` synchronized).
- **Staged changes:** `0` staged changes. `git diff --check` exited `0`.
- **Tracked modified files (21, `+603/-43`):**
  `.dockerignore`, `.env.example`, `.github/workflows/ci.yml`, `.gitignore`, `Dockerfile`, `backend/app/api/dependencies.py`, `backend/app/api/routes/generation.py`, `backend/app/approval/artifact_vault.py`, `backend/app/approval/governance_store.py`, `backend/app/core/config.py`, `backend/app/core/telemetry.py`, `backend/app/execution/broker.py`, `backend/app/main.py`, `backend/app/orchestration/storage.py`, `deploy/keycloak/agentforge-realm.json`, `docker-compose.yml`, `docs/deployment.md`, `tests/unit/test_config.py`, `tests/unit/test_keycloak_oidc_integration.py`, `tests/unit/test_security_hardening.py`, `tests/unit/test_telemetry.py`.
- **Pre-existing untracked files preserved (12):**
  `backend/app/core/db_maintenance.py`, `backend/app/core/logging_config.py`, `deploy/nginx/agentforge-tls.conf.template`, `deploy/nginx/security-headers-tls.conf`, `deploy/tls/.gitkeep`, `docker-compose.prod.yml`, `docs/phase-4-final-acceptance.md`, `docs/phase-5-production-hardening.md`, `scripts/db_backup.py`, `scripts/db_restore.py`, `scripts/render_keycloak_realm.py`, `tests/unit/test_db_backup_restore.py`.
- **Audit addition (1):** `docs/phase-5.1-independent-audit.md` (this report).

---

## 4. Authentication & OIDC Audit

- **Token & Flow Validation (`backend/app/approval/oidc.py`, `backend/app/api/routes/auth.py`):** Asymmetric-only JWT verification (`RS256`/`PS256`/`ES256`), strict `iss`, `aud`, `exp`, `nbf`, `sub`, `kid`, PKCE `S256`, single-use server-side state/nonce, `HttpOnly`/`Secure`/`SameSite=lax` cookies, CSRF double-submit + trusted `Origin` enforcement, `(issuer, subject)` identity binding without email auto-linking, and strict separation between Keycloak global roles and explicit `user_repository_permissions` ACLs were confirmed intact.
- **API-Key Policy (`backend/app/core/config.py`, `backend/app/main.py`):**
  - `ENVIRONMENT=production` + `OIDC_ENABLED=true` + `API_KEY_AUTH_ENABLED=false` disables static `X-API-Key` fallback cleanly (`401` returned on shared key attempts).
  - `OIDC_ENABLED=false` retains mandatory `API_KEY_AUTH_ENABLED=true` and non-empty `API_KEY` enforcement.
  - **Gap Identified (`MED-02`):** `Settings.validate_configuration()` returns `[]` cleanly when `OIDC_ENABLED=true` and `OIDC_WEB_CLIENT_SECRET=None` in `ENVIRONMENT=production`.

---

## 5. Keycloak Realm & Renderer Audit

- **Checked-In Template (`deploy/keycloak/agentforge-realm.json`):** Updated to `"post.logout.redirect.uris": "http://localhost:8000/##http://localhost:8000/login##http://localhost:3000/##http://localhost:3000/login"`, fixing the Keycloak 26 space-delimiter bug observed during Phase 4 browser logout testing. Enforces `bruteForceProtected=true`, `revokeRefreshToken=true`, `refreshTokenMaxReuse=0`, `fullScopeAllowed=false`, `directAccessGrantsEnabled=false`, `implicitFlowEnabled=false`, `defaultRoles=["user"]`, PKCE `S256`, zero users, and zero embedded client secrets.
- **Production Renderer (`scripts/render_keycloak_realm.py`):** Tested with synthetic `https://audit.agentforge.example` (`--ssl-required all`); correctly emits `"sslRequired": "all"`, exact `https://audit.agentforge.example/api/v1/auth/callback`, exact `##`-delimited logout redirects, and fails closed on plain `http://` or `*` wildcards.
- **Template vs. Phase 4 Runtime Difference (`LOW-03`):** Phase 4 isolated verification patched an already-running realm (`agentforge-keycloak-iso`) on localhost ports `18445`/`3443` using a local dev CA; target production requires running the renderer for the real HTTPS host and configuring `agentforge-web`'s secret out-of-band.

---

## 6. TLS & Nginx Audit

- **Configuration (`deploy/nginx/agentforge-tls.conf.template`, `deploy/nginx/security-headers-tls.conf`):** Enforces `TLSv1.2` + `TLSv1.3` only, strong AEAD ciphers, `ssl_session_tickets off`, `server_tokens off`, `client_max_body_size 2m`, forced `X-Forwarded-Proto https` toward `http://frontend:8080`, and HSTS (`max-age=31536000; includeSubDomains`) strictly on HTTPS responses. TLS key and certificate paths stay external to Git (`.gitignore`, `.dockerignore`, `deploy/tls/.gitkeep`).
- **Findings (`HIGH-01`, `LOW-01`, `LOW-02`):** `tls-proxy` image `nginxinc/nginx-unprivileged:1.27-alpine` is not pinned by SHA-256 digest; duplicate security headers occur when `frontend` (`security-headers.conf`) and `tls-proxy` (`security-headers-tls.conf`) both inject them, while `security-headers-tls.conf` lacks CSP for SPA HTML responses; FastAPI `SecurityHeadersMiddleware` emits HSTS unconditionally even on non-HTTPS responses.

---

## 7. Docker & Network Security Audit

- **`docker-compose.prod.yml`:** Eliminates direct backend (`8000`) and frontend (`3000`) host bindings; isolates `docker-proxy` on `broker-internal`, `execution-broker` on `broker-internal` + `agentforge-internal`, `frontend` on `agentforge-internal`, and exposes only `tls-proxy` (`8443`). Pinned `tecnativa/docker-socket-proxy@sha256:be1ac64f33bd82043beb504822a17ba6b71668ea1ad7cf51a9a01d27bb7ab047` with `EXEC=0`, `BUILD=0`, `SECRETS=0`, `NETWORKS=0`, `:ro` Docker socket mount.
- **`Dockerfile`:** Separates `app-runtime` (excludes `docker-cli` and `docker.io`) from `broker-runtime`, both running as unprivileged UID `10001`.
- **Findings (`HIGH-01`, `HIGH-02`):** Base images (`python:3.13-slim`, `node:24-alpine`, `nginxinc/nginx-unprivileged:1.27-alpine`) lack digest pins; `docker-compose.prod.yml` has passed static Compose validation (`config -q`) only and has **not** yet been runtime-verified with live builds/containers (including BusyBox/Alpine `wget` compatibility for the `tls-proxy` HTTPS healthcheck).

---

## 8. Database, Backup & Restore Audit

- **SQLite Concurrency & Permissions:** All four SQLite stores (`artifact_vault.py`, `governance_store.py`, `identity_store.py`, `orchestration/storage.py`) enforce `PRAGMA busy_timeout=30000`, `PRAGMA journal_mode=WAL`, and `PRAGMA foreign_keys=ON`.
- **Backup & Restore (`backend/app/core/db_maintenance.py`, `scripts/db_backup.py`, `scripts/db_restore.py`):**
  - Isolated adversarial WAL test proved active un-checkpointed WAL transactions are captured atomically (`wal_active_backup_count == 2`), backups run `PRAGMA integrity_check == "ok"`, temp files clean up on error, POSIX backups set mode `0o600`, and pre-restore snapshots protect target DBs. Note: backups store session hashes and governance/repository metadata and must be protected at rest with strict storage ACLs.
  - **Findings (`MED-03`, `MED-06`):** `verify_sqlite_backup()` and `restore_sqlite_database()` allow verification/restore to succeed without SHA-256 checking if `.sha256.json` is absent (`verify_succeeds_without_manifest == True`). Also SQLite WAL restricts AgentForge to single-instance host storage; the documented PostgreSQL blueprint (`docs/phase-5-production-hardening.md`) is sound directionally but will require translating SQLite `BEFORE UPDATE`/`BEFORE DELETE` triggers and `sqlite3` SQL dialect across all four stores before horizontal scaling.

---

## 9. Secret Management Audit

- Verified `Settings._load_secret_files()` (`backend/app/core/config.py`) and `get_expected_broker_token()` (`backend/app/execution/broker.py`) support `*_FILE` paths cleanly, strip trailing newlines, fail closed on missing/directory/empty files in `Settings`, and keep secrets excluded from `get_redacted_summary()`, frontend `vite.config.ts` (`VITE_*` contains only dev proxy URL), `frontend/src/`, `.gitignore`, and `.dockerignore`. Zero credentials appear in Phase 5 diffs (only synthetic test strings in `tests/unit/test_telemetry.py`).

---

## 10. Application Security Audit

- Verified `RequestSizeLimitMiddleware`, `APIKeyAuthMiddleware`, centralized `AuthorizationEngine` dependencies, vault secret scrubbing, path traversal defenses, and non-negotiable governance invariants (`AUTO_MERGE_ALLOWED=false`, `HOST_EXECUTION_FALLBACK_ALLOWED=false`).
- **Confirmed Defect (`MED-01`):** Reproduced directly via ASGI and `TestClient`: `RequestSizeLimitMiddleware` inspects only the `Content-Length` header, returning HTTP `200` on `Content-Length: -10` and HTTP `200` on streaming requests exceeding `2 MiB` (`35 * 64 KiB` chunks) when `Content-Length` is omitted (mitigated on external ingress behind Nginx `client_max_body_size 2m`).

---

## 11. Observability & Readiness Audit

- Verified `StructuredJsonFormatter` + `RedactingLogFilter` (`backend/app/core/logging_config.py`) scrub `AIza...`, `ghp_...`, `github_pat_...`, `sk-...`, `Bearer ...`, and session/state cookies into valid JSON with correlation IDs.
- Verified `/api/v1/ready` probes `BrokerDockerClient` HTTP `/health` when `EXECUTION_BROKER_URL` is configured (returning `503` on unhealthy/error) and checks OIDC readiness. `MetricsResponse.operations` tracks non-sensitive atomic counters without leaking user/repo data.
- **Findings (`MED-05`, `MED-06`):** `/api/v1/metrics` remains in `PUBLIC_EXEMPT_PATHS` unauthenticated in production; `broker_app` (`backend/app/execution/broker.py`) does not invoke `configure_logging()` in `broker_lifespan` despite `LOG_FORMAT=json` in `docker-compose.prod.yml`.

---

## 12. CI/CD & Release Engineering Audit

- Verified `.github/workflows/ci.yml` executes backend lint/format/MyPy/Bandit/`pip-audit`/Pytest, frontend Prettier/TSC/ESLint/Vitest/Vite build/Playwright/`npm audit --omit=dev`, Compose config validation, Keycloak realm renderer validation, and multi-target image builds (`app-runtime`, `broker-runtime`, `frontend`), failing on error without printing secrets or triggering auto-deploys.
- **Finding (`MED-04`):** `.github/workflows/ci.yml` omits a top-level least-privilege `permissions: contents: read` block, references actions by mutable major tags (`@v4`/`@v5`/`@v3`) rather than commit SHAs, and does not run `nginx -t` or a live `docker-compose.prod.yml` TLS smoke test.

---

## 13. Independent Test & Regression Results

All verification ran cleanly in Phase 5.1 against the unmodified working tree:

- **Backend Static Analysis & Tests (`AI_PROVIDER=mock`, `GENERATION_PROVIDER=mock`, `AGENTFORGE_LIVE_INTEGRATION_TESTS=false`):**
  - `ruff check .` — `All checks passed!`
  - `ruff format --check .` — `232 files already formatted`
  - `mypy backend/app` — `Success: no issues found in 130 source files`
  - `bandit -r backend/app -q` — exited `0` (`# nosec B108` warnings in `docker_runner.py` & `B608` validated identifier lookup in `db_maintenance.py`; zero failed issues)
  - `pytest -p no:langsmith_plugin -q -rs` — **`1064 passed, 26 skipped, 1 warning`** in `122.17s`
    - Skipped (`NOT VERIFIED` in host pytest): `13` in `tests/integration/test_compose_broker_runtime.py` (`EXECUTION_BROKER_URL` unset), `8` in `tests/integration/test_docker_runtime_isolation.py` (`agentforge-sandbox:latest`/live sandbox unset), `2` live Gemini + `2` live OpenAI tests in `tests/unit/test_ai_providers.py`, `1` Windows privileged symlink test in `tests/unit/test_workspace_security.py`.
- **Frontend (`frontend/`):**
  - `npm run format:check`, `npm run typecheck`, `npm run lint`: exited `0`
  - `npm test`: `5` files, `18` Vitest tests passed
  - `npm run build`: Vite production build succeeded
  - `npx playwright test`: `4` Playwright E2E tests passed
  - `npm audit --omit=dev`: `found 0 vulnerabilities`
- **Configuration & CLI Validation:**
  - `docker compose -f docker-compose.yml config -q`, `docker compose -f docker-compose.yml -f docker-compose.frontend.yml config -q`, `docker compose -f docker-compose.prod.yml config -q`: exited `0`
  - `python scripts/render_keycloak_realm.py --public-base-url https://audit.agentforge.example --ssl-required all`: exited `0`

---

## 14. Summary of Findings

| ID | Severity | Component / File | Verified Evidence & Impact | Production Blocker |
|---|---|---|---|---|
| `HIGH-01` | HIGH | `docker-compose.prod.yml`, `Dockerfile`, `frontend/Dockerfile` | Only `docker-socket-proxy` is digest-pinned; `nginxinc/nginx-unprivileged:1.27-alpine`, `python:3.13-slim`, and `node:24-alpine` use mutable tags, risking supply-chain tag drift. | Yes (reproducible builds policy) |
| `HIGH-02` | HIGH | `docker-compose.prod.yml`, `tests/integration/test_*` | Production Compose stack (`tls-proxy -> frontend -> app-runtime -> broker-runtime`) and 21 live Docker/broker tests remain **NOT VERIFIED** live; `tls-proxy` HTTPS healthcheck via BusyBox `wget` unverified in-container. | Yes (pre-cutover runtime validation) |
| `MED-01` | MEDIUM | `backend/app/main.py` (`RequestSizeLimitMiddleware`) | Negative `Content-Length` (`-10` -> `200`) and >2 MiB streaming without `Content-Length` (`200`) bypass ASGI guard if reached without Nginx. | Mitigated behind Nginx; fix before direct exposure |
| `MED-02` | MEDIUM | `backend/app/core/config.py` (`validate_configuration`) | `OIDC_ENABLED=true` in `production` permits empty/None `OIDC_WEB_CLIENT_SECRET` (`errors == []`), deferring failure to `/callback`. | Recommended startup guard |
| `MED-03` | MEDIUM | `backend/app/core/db_maintenance.py` | Missing `<bak>.sha256.json` silently skips SHA-256 verification during `verify_sqlite_backup()` / `restore_sqlite_database()`. | Recommended fix for tamper-evident restores |
| `MED-04` | MEDIUM | `.github/workflows/ci.yml` | Missing top-level `permissions: contents: read`; Actions use `@v4`/`@v5`/`@v3` tags instead of commit SHAs; no `nginx -t` or live prod Compose check. | No (CI hardening) |
| `MED-05` | MEDIUM | `backend/app/main.py` (`PUBLIC_EXEMPT_PATHS`) | `/api/v1/metrics` is unauthenticated in production, exposing `process_id`, `platform`, and security counters. | Recommended restriction |
| `MED-06` | MEDIUM | `backend/app/execution/broker.py`, SQLite stores | `broker_app` ignores `LOG_FORMAT=json`; SQLite WAL locks per host file, blocking multi-replica backend scaling without future PostgreSQL migration. | Blocker only for multi-replica HA |
| `LOW-01` | LOW | `deploy/nginx/agentforge.conf`, `security-headers-tls.conf` | Duplicate security headers across `frontend` + `tls-proxy` on `/`/`/assets/`; SPA `/` lacks explicit CSP header. | No |
| `LOW-02` | LOW | `backend/app/main.py` (`SecurityHeadersMiddleware`) | Sends `Strict-Transport-Security` even on non-HTTPS dev/internal HTTP responses. | No |
| `LOW-03` | LOW | `deploy/keycloak/agentforge-realm.json` | Checked-in template uses HTTP localhost defaults (`sslRequired="external"`); operator must render HTTPS realm before production import. | Handled via `render_keycloak_realm.py` |

---

## 15. Production Deployment Blockers

1. Provision external operator DNS hostname, CA-signed TLS certificate + private key (`tls.crt` / `tls.key`), and external HTTPS Keycloak 26 deployment imported via `scripts/render_keycloak_realm.py`.
2. Pin SHA-256 image digests in `docker-compose.prod.yml` (`tls-proxy`), `Dockerfile`, and `frontend/Dockerfile`.
3. Execute an authorized staging/production runtime acceptance test of `docker-compose.prod.yml` (verifying `tls-proxy` healthcheck, end-to-end HTTPS OIDC login/logout, read-only container filesystems, and live broker/sandbox tests).
4. Execute future PostgreSQL migration sprint before deploying more than one backend replica.

---

## 16. Remediation Recommendations

1. Enforce ASGI streaming byte counting and reject negative `Content-Length` in `RequestSizeLimitMiddleware`.
2. Require non-empty `OIDC_WEB_CLIENT_SECRET` in `Settings.validate_configuration()` when `OIDC_ENABLED=true` and `BFF_SESSION_ENABLED=true` in `production` (updating existing config test fixtures accordingly).
3. Fail closed in `verify_sqlite_backup()` when `.sha256.json` is absent unless `--allow-unverified` is explicitly set.
4. Pin `nginxinc/nginx-unprivileged:1.27-alpine`, `python:3.13-slim`, and `node:24-alpine` by SHA-256 digest and verify `tls-proxy` healthcheck live.
5. Add top-level `permissions: contents: read` and commit-SHA Action pinning in `.github/workflows/ci.yml`, configure `configure_logging()` in `broker_lifespan`, and restrict `/api/v1/metrics` in `ENVIRONMENT=production`.

---

## 17. Final Independent Verdict

**CONDITIONAL PASS** — Zero Critical vulnerabilities or governance/authorization regressions exist, and Phase 5 delivered genuine defense-in-depth improvements across OIDC/API-key isolation, Compose network segmentation, TLS edge templates, file-secret injection, structured redacting logs, and online SQLite backup/restore tooling. Production deployment remains **conditional** on remediating image digest pinning, streaming request-size enforcement, manifest-mandatory restore checks, and executing live runtime acceptance against the `docker-compose.prod.yml` stack and sandbox broker.

---

## Addendum — Phase 5.2 Remediation Status

All original Phase 5.1 findings above are preserved intact. Subsequent code/config remediations and supply-chain verification are recorded in [phase-5.2-remediation.md](phase-5.2-remediation.md) and [phase-5.3-supply-chain-runtime-verification.md](phase-5.3-supply-chain-runtime-verification.md):

- `MED-01` (with HTTP 499 disconnect fix), `MED-02`, `MED-03`, `MED-05`, `MED-06` (broker logging), `LOW-01`, `LOW-03`: **FIXED AND VERIFIED**
- `HIGH-01`: **FIXED AND VERIFIED** *(Compose external images and `Dockerfile`/`frontend/Dockerfile`/`sandbox/Dockerfile` base images pinned via authoritative `docker buildx imagetools inspect` OCI index SHA-256 digests)*
- `MED-04`: **FIXED, RUNTIME VERIFICATION PENDING** *(remote CI workflow execution; local non-root `nginx -t` and live TLS proxy healthcheck verified)*
- `LOW-02`: **MITIGATED** *(documented alongside existing HTTP header contract)*
- `HIGH-02` & multi-replica PostgreSQL migration (`MED-06`): **BLOCKED / DEFERRED** *(isolated `tls-proxy` live runtime rehearsal verified; full `docker-compose.prod.yml` & 21 live sandbox/broker integration tests remain **BLOCKED** pending authorized base-image pulls & builds)*
