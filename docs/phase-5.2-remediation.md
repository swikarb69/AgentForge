# AgentForge — Phase 5.2 Targeted Security & Reliability Remediation

**Repository:** `swikarb69/AgentForge` (`main` at commit `186f07cbc6b84b5e3bab5550e17d1923b9a8405f`)
**Baseline Audit:** [phase-5.1-independent-audit.md](phase-5.1-independent-audit.md)

---

## 1. Executive Summary

Phase 5.2 remediated every confirmed code and configuration defect from the Phase 5.1 independent audit without pulling uncached images, touching running Phase 4 containers, modifying persistent volumes/databases, or performing unapproved production cutovers.

---

## 2. Detailed Remediation Matrix

### `HIGH-01` — Container Image Digest Pinning
- **Original Finding & Root Cause:** External runtime images (`tls-proxy` using `nginxinc/nginx-unprivileged:1.27-alpine` in `docker-compose.prod.yml`) and upstream `FROM` base images (`Dockerfile`, `frontend/Dockerfile`) used mutable tags without SHA-256 digests. Additionally, inspection of local `nginx:1.27-alpine` showed BusyBox `wget` lacks `--no-check-certificate`, whereas `/usr/bin/curl` is installed.
- **Affected Components:** `docker-compose.prod.yml`, `docker-compose.keycloak.yml`, `tests/unit/test_security_hardening.py`.
- **Remediation:**
  - Pinned `tls-proxy` in `docker-compose.prod.yml` to locally verified `nginx:1.27-alpine@sha256:65645c7bb6a0661892a8b03b89d0743208a18dd2f3f17a54ef4b76fb8e2f2a10` running non-root `user: "101:101"` (`nginx` UID/GID verified in `/etc/passwd`) with `/var/run` on tmpfs and `/usr/bin/curl` healthcheck (`curl -fsSk https://127.0.0.1:8443/healthz`).
  - Pinned `postgres:16.8-alpine@sha256:3b057e1c2c6dfee60a30950096f3fab33be141dbb0fdd7af3d477083de94166c` and `quay.io/keycloak/keycloak:26.1.4@sha256:044a457e04987e1fff756be3d2fa325a4ef420fa356b7034ecc9f1b693c32761` in `docker-compose.keycloak.yml`.
  - Refused to invent uncached digests for `python:3.13-slim`, `node:24-alpine`, and `nginxinc/nginx-unprivileged:1.27-alpine` in `Dockerfile` / `frontend/Dockerfile`. Operators must resolve & pin exact build-base digests before locked release builds:
    ```bash
    docker buildx imagetools inspect python:3.13-slim --format '{{.Manifest.Digest}}'
    docker buildx imagetools inspect node:24-alpine --format '{{.Manifest.Digest}}'
    docker buildx imagetools inspect nginxinc/nginx-unprivileged:1.27-alpine --format '{{.Manifest.Digest}}'
    ```
- **Regression Tests:** `test_external_compose_images_use_sha256_digests_and_ci_permissions` (`tests/unit/test_security_hardening.py`).
- **Final Status:** **`FIXED AND VERIFIED`** *(Updated in [phase-5.3-supply-chain-runtime-verification.md](phase-5.3-supply-chain-runtime-verification.md): all upstream `FROM` base images in `Dockerfile`, `frontend/Dockerfile`, and `sandbox/Dockerfile` and all external runtime Compose images are now pinned to authoritative OCI index SHA-256 digests retrieved via `docker buildx imagetools inspect`, though rebuilt image builds await pull authorization under `HIGH-02`.)*

---

### `HIGH-02` — Live Production Compose & Docker Sandbox Runtime Verification
- **Original Finding & Root Cause:** `docker-compose.prod.yml` runtime startup and 21 live Docker/broker tests (`test_compose_broker_runtime.py`, `test_docker_runtime_isolation.py`) were not run against live containers.
- **Environment Inspection & Non-Destructive Feasibility Assessment:**
  - Cached local images: `agentforge:0.11.0`, `agentforge-frontend:0.11.0`, `nginx:1.27-alpine`, `tecnativa/docker-socket-proxy:latest`, `quay.io/keycloak/keycloak:26.1.4`, `postgres:16.8-alpine`.
  - Missing locally (cannot build/run offline without external pulls): `agentforge-sandbox:latest`, `python:3.13-slim`, `node:24-alpine`, `nginxinc/nginx-unprivileged:1.27-alpine`.
  - Active containers currently occupy host ports `3443`, `3000`, `8000`, `18445` and shared container names (`agentforge-app`, `agentforge-frontend`, `agentforge-execution-broker`, `agentforge-docker-proxy`, `agentforge-tls-proxy`).
  - Free disk available: `23.4 GB`.
- **Safe Isolated Pre-Cutover Plan (Requires Operator Authorization Before Execution):**
  1. Authorize pulling upstream base images (`python:3.13-slim`, `node:24-alpine`, `nginxinc/nginx-unprivileged:1.27-alpine`) and resolve/pin their SHA-256 digests cleanly.
  2. Build isolated images (`docker build -t agentforge-sandbox:latest -f sandbox/Dockerfile .`, `docker compose -f docker-compose.prod.yml build`).
  3. Run sandbox tests in CI/authorized host (`pytest tests/integration/test_docker_runtime_isolation.py -v`), then bring up a separate Compose project (`COMPOSE_PROJECT_NAME=agentforge-prod-rehearsal`) with distinct non-conflicting TLS port (`AGENTFORGE_HTTPS_PORT=13443`), synthetic TLS certs, isolated volumes, and synthetic Keycloak realm before any cutover.
- **What Was Verified Safely:** Validated `docker-compose.prod.yml config -q` AND executed isolated ephemeral non-root `nginx -t` on `nginx:1.27-alpine@sha256:65645c...` (`verify_nginx_tls.py` -> exit `0`).
- **Final Status:** **`DEFERRED`** *(Full `docker-compose.prod.yml` runtime & 21 live sandbox/broker integration tests remain **NOT VERIFIED** pending authorized image build & isolated cutover window.)*

---

### `MED-01` — Streaming & Negative Content-Length Request Size Bypass
- **Original Finding & Root Cause:** Header-only `RequestSizeLimitMiddleware` inspected only `Content-Length`, returning HTTP `200` on `Content-Length: -10` and streaming requests exceeding 2 MiB with omitted `Content-Length`.
- **Affected Component:** `backend/app/main.py` (`RequestSizeLimitMiddleware`).
- **Remediation:** Replaced with a pure ASGI middleware enforcing strict numeric non-negative `Content-Length` (`400` on negative/non-digit/conflicting headers, `413` above `MAX_REQUEST_BODY_BYTES`), bounded pre-handler chunk accumulation rejecting streaming/chunked bodies the instant received bytes exceed `MAX_REQUEST_BODY_BYTES` before calling any application handler, clean `499` handling on mid-stream `http.disconnect`, and defensive `receive()` wrapping on bodyless methods.
- **Regression Tests:** `test_request_size_limit_adversarial_asgi_cases` (`tests/unit/test_security_hardening.py`) covering negative/invalid `Content-Length`, declared oversize, >2 MiB chunked stream before handler invocation, multi-chunk exact-at-limit delivery, and mid-stream `http.disconnect`.
- **Final Status:** **`FIXED AND VERIFIED`**

---

### `MED-02` — Production Confidential OIDC Client Secret Validation
- **Original Finding & Root Cause:** `Settings.validate_configuration()` allowed `ENVIRONMENT=production` + `OIDC_ENABLED=true` + `BFF_SESSION_ENABLED=true` with empty or unset `OIDC_WEB_CLIENT_SECRET`, deferring failure until `/callback` token exchange.
- **Affected Components:** `backend/app/core/config.py`, `tests/unit/test_config.py`, `tests/unit/test_keycloak_oidc_integration.py`.
- **Remediation:** Enforced non-empty `OIDC_WEB_CLIENT_SECRET` whenever `is_production`, `OIDC_ENABLED`, and `BFF_SESSION_ENABLED` are active (supporting `OIDC_WEB_CLIENT_SECRET_FILE`), failing configuration validation closed without logging secret values or downgrading the confidential client (`agentforge-web`).
- **Regression Tests:** `test_production_oidc_allows_disabled_static_api_key` (`tests/unit/test_config.py`) testing `None`, `""`, `"   "`, and `OIDC_WEB_CLIENT_SECRET_FILE`.
- **Final Status:** **`FIXED AND VERIFIED`**

---

### `MED-03` — Mandatory SQLite Backup Manifest Integrity
- **Original Finding & Root Cause:** `verify_sqlite_backup()` and `restore_sqlite_database()` skipped SHA-256 checksum validation silently whenever `.sha256.json` was missing.
- **Affected Components:** `backend/app/core/db_maintenance.py`, `scripts/db_restore.py`, `tests/unit/test_db_backup_restore.py`.
- **Remediation:** Enforced mandatory `.sha256.json` manifest validation (`require_manifest=True` by default), validating JSON structure, 64-hex `sha256`, matching `size_bytes`, `integrity_check == "ok"`, dictionary `table_counts`, constant-time `hmac.compare_digest`, symlink prohibition, and distinct source/target paths. Added explicit opt-in `--allow-unverified-legacy` (`require_manifest=False`) with warning log solely for legacy recovery.
- **Regression Tests:** Extended `test_backup_verify_and_restore_roundtrip` (`tests/unit/test_db_backup_restore.py`) against synthetic temporary DBs.
- **Final Status:** **`FIXED AND VERIFIED`**

---

### `MED-04` — CI/CD Least Privilege & Nginx TLS Validation
- **Original Finding & Root Cause:** `.github/workflows/ci.yml` lacked top-level `permissions: contents: read`, used mutable action tags, and did not validate Nginx TLS template syntax (`nginx -t`).
- **Affected Components:** `.github/workflows/ci.yml`, `tests/unit/test_security_hardening.py`.
- **Remediation:** Added top-level and validation-job `permissions: contents: read`, added a CI TLS certificate generation + template render + pinned `nginx:1.27-alpine@sha256:65645c... nginx -t` step, added `OIDC_WEB_CLIENT_SECRET` placeholder for Compose validation, and explicitly documented that upstream GitHub Actions tags (`@v4`/`@v5`/`@v3`) remain pending SHA resolution.
- **Regression Tests:** `test_external_compose_images_use_sha256_digests_and_ci_permissions` + local non-root read-only `nginx -t` execution (`verify_nginx_tls.py` -> exit `0`).
- **Final Status:** **`FIXED, RUNTIME VERIFICATION PENDING`** *(CI config and local `nginx -t` verified; remote GitHub Actions execution awaits push/PR.)*

---

### `MED-05` — Production `/api/v1/metrics` Access Policy
- **Original Finding & Root Cause:** `PUBLIC_EXEMPT_PATHS` exposed `/api/v1/metrics` unauthenticated in `ENVIRONMENT=production`.
- **Affected Components:** `backend/app/main.py`, `backend/app/core/config.py`, `.env.example`, `tests/unit/test_telemetry.py`.
- **Remediation:** Added `PUBLIC_METRICS_ENABLED: bool = False`. In `production`, `/api/v1/metrics` now requires authentication (`401` unauthenticated, `200` authenticated) unless an operator explicitly sets `PUBLIC_METRICS_ENABLED=true` on an isolated scraper network. `/api/v1/health` and `/api/v1/ready` remain accessible for probes. Non-production development/test behavior remains preserved.
- **Regression Tests:** `test_production_metrics_requires_auth_unless_opted_in` (`tests/unit/test_telemetry.py`).
- **Final Status:** **`FIXED AND VERIFIED`**

---

### `MED-06` — Broker Structured JSON Logging & SQLite Scale Boundaries
- **Original Finding & Root Cause:** `broker_lifespan()` in `backend/app/execution/broker.py` ignored `LOG_FORMAT=json`; SQLite WAL single-host file locking prevents multi-replica backend scaling without a PostgreSQL port.
- **Affected Components:** `backend/app/execution/broker.py`, `docs/phase-5-production-hardening.md`, `tests/unit/test_telemetry.py`.
- **Remediation:** Wired `configure_logging(level=settings.LOG_LEVEL, log_format=settings.LOG_FORMAT)` into `broker_lifespan()` (enabling secret-scrubbed JSON logging cleanly on `execution-broker`). Documented SQLite single-instance scope and explicit PostgreSQL schema/locking prerequisites accurately without performing an unplanned migration.
- **Regression Tests:** `test_broker_lifespan_configures_json_redacting_logging` (`tests/unit/test_telemetry.py`).
- **Final Status:** **`FIXED AND VERIFIED`** *(Broker structured logging)* / **`DEFERRED`** *(Multi-replica PostgreSQL migration)*

---

### `LOW-01` — Duplicate Nginx Headers & Missing SPA CSP
- **Original Finding & Root Cause:** Both `frontend` (`security-headers.conf`) and `tls-proxy` (`security-headers-tls.conf`) emitted overlapping security headers, and SPA `/` lacked explicit CSP.
- **Remediation:** Split `location /api/` and `location /` cleanly in `deploy/nginx/agentforge-tls.conf.template`, added `proxy_hide_header` for proxied security headers before applying `security-headers-tls.conf`, enforced strict `default-src 'self'` CSP on `/api/` and React/Tailwind/theme-compatible CSP (`script-src 'self' 'unsafe-inline'`, `frame-ancestors 'none'`, `object-src 'none'`, `base-uri 'self'`) on `/`. Verified syntax with non-root `nginx -t`.
- **Final Status:** **`FIXED AND VERIFIED`**

### `LOW-02` — FastAPI `SecurityHeadersMiddleware` HSTS on Plain HTTP
- **Original Finding & Root Cause:** `backend/app/main.py` sets `Strict-Transport-Security` unconditionally even on HTTP `TestClient` responses.
- **Assessment & Mitigation:** Pre-existing sprint test `test_security_headers_present_on_health_check` explicitly requires `Strict-Transport-Security` on default `TestClient(app)` (`http://testserver`). Plain-HTTP `deploy/nginx/security-headers.conf` correctly omits HSTS, reserving edge HSTS strictly for `deploy/nginx/security-headers-tls.conf` over HTTPS. Documented without weakening `test_security_headers_present_on_health_check`.
- **Final Status:** **`MITIGATED`**

### `LOW-03` — Local HTTP Keycloak Realm Template vs Production HTTPS Realm
- **Original Finding & Root Cause:** Checked-in `deploy/keycloak/agentforge-realm.json` intentionally encodes localhost HTTP defaults for developer Compose while production requires HTTPS origins and `sslRequired="all"`.
- **Assessment & Verification:** Confirmed `scripts/render_keycloak_realm.py` generates production `sslRequired="all"` HTTPS realms cleanly (`render_keycloak_realm_for_production_https` + CLI audit on `https://audit.agentforge.example`) without altering checked-in dev defaults.
- **Final Status:** **`FIXED AND VERIFIED`**
