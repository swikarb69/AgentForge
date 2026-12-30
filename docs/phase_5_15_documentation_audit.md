# Phase 5.15 — Production Documentation & Operational Readiness Audit

- **Repository:** `D:\00. GITHUB\AgentForge` (`swikarb69/AgentForge`)
- **Branch / Audited Baseline Commit:** `main` at `882575d82605b83c9505eab16d0a2f03ccad1526` (`feat: harden artifact and workspace lifecycle recovery`)
- **Audit Scope:** Compare all operational, security, deployment, database, migration, lifecycle, monitoring, and test documentation against actual repository implementation without mutating live infrastructure, containers, volumes, or databases.

---

## 1. Files Created & Modified in Phase 5.15

### Created Canonical Operations Runbooks & Audit
- [`docs/production_deployment_runbook.md`](production_deployment_runbook.md)
- [`docs/database_operations_runbook.md`](database_operations_runbook.md)
- [`docs/artifact_workspace_lifecycle_runbook.md`](artifact_workspace_lifecycle_runbook.md)
- [`docs/security_operations_runbook.md`](security_operations_runbook.md)
- [`docs/monitoring_and_maintenance_runbook.md`](monitoring_and_maintenance_runbook.md)
- [`docs/phase_5_15_documentation_audit.md`](phase_5_15_documentation_audit.md) *(this audit record)*

### Synchronized Existing Documentation
- [`README.md`](../README.md)
- [`docs/production-cutover-runbook.md`](production-cutover-runbook.md)
- [`docs/production-cutover-checklist.md`](production-cutover-checklist.md)
- [`docs/deployment.md`](deployment.md)
- [`docs/phase-5-production-hardening.md`](phase-5-production-hardening.md)
- [`docs/production-readiness-report.md`](production-readiness-report.md)
- [`docs/security.md`](security.md)
- [`docs/testing.md`](testing.md)
- [`docs/keycloak-authentication.md`](keycloak-authentication.md)
- [`docs/production-backup-recovery.md`](production-backup-recovery.md)

*(Untracked audit files [`phase_5_14_persistence_audit.md`](phase_5_14_persistence_audit.md) and [`production_readiness_assessment.md`](production_readiness_assessment.md) were preserved untouched.)*

---

## 2. Documentation Discrepancy Register (Stage 1 Audit)

| # | Document & Section | Existing Claim | Actual Implementation Verified | Risk If Followed Incorrectly | Correction Applied |
|---|---|---|---|---|---|
| **D-01** | `docs/production-cutover-runbook.md` Section D Step 4 | `docker run --rm --user 101:101 ... nginx -t` without tmpfs mounts | Non-root UID `101` cannot write `/run/nginx.pid` or `/var/cache/nginx` without `--tmpfs /run:uid=101,gid=101 --tmpfs /var/cache/nginx:uid=101,gid=101` (confirmed in `.github/workflows/ci.yml`) | Deterministic pre-cutover `nginx -t` `Permission denied` failure | Added explicit `--tmpfs` flags in `production-cutover-runbook.md` & `production_deployment_runbook.md` |
| **D-02** | `docs/production-cutover-runbook.md` Section D Step 5 & `production-cutover-checklist.md` Step 18 | Use `docker exec agentforge-tls-proxy nginx -s reload` after renewing certs | `docker-compose.prod.yml` binds single files `tls.crt` / `tls.key`; atomic host replacement changes inode, requiring `up -d --force-recreate --no-deps tls-proxy` (matches `production-tls-setup.md`) | Edge silently serves expired cert after ACME renewal | Replaced with `--force-recreate --no-deps tls-proxy` in both files |
| **D-03** | `docs/production-cutover-runbook.md` Section A.2 & `phase-5-production-hardening.md` Section 2/6 | Key permission `0600` (without `root:101`), or mentions `deploy/tls/` for runtime cert storage | `tls-proxy` runs `101:101`, requiring `0640 root:101` key mode (and `0644 root:101` cert); `.dockerignore` excludes `deploy/tls/` and `.env` must stay out of repo | Nginx fails reading `tls.key` at startup (`Permission denied`) | Standardized `0644` / `0640` (`root:101`) external `/etc/agentforge/tls/` guidance |
| **D-04** | `docs/deployment.md` Section 5 | Bare `docker compose -f docker-compose.prod.yml up -d` | `docker-compose.prod.yml` fails closed without `OIDC_ISSUER_URL`, `APP_PUBLIC_BASE_URL`, `CORS_ORIGINS`, `TLS_CERT_PATH`, `TLS_KEY_PATH`, `*_FILE` secrets overlay, and `agentforge-sandbox:latest` image | Immediate startup failure on fresh host | Updated `deployment.md` Section 5 & created full `production_deployment_runbook.md` |
| **D-05** | `docs/phase-5-production-hardening.md` Section 1 | Architecture diagram routes `tls-proxy` -> `frontend` -> `agentforge` using `nginxinc/nginx-unprivileged` for `tls-proxy` | `docker-compose.prod.yml` uses `nginx:1.27-alpine` (`101:101`), pins `172.30.10.250`, and routes `/api/*` directly to `agentforge:8000` while routing `/` to `frontend:8080` | Operators misconfigure `RATE_LIMIT_TRUSTED_PROXIES` or `agentforge-tls.conf.template` | Fixed topology diagram and added `RATE_LIMIT_*` / `172.30.10.250/32` proxy docs |
| **D-06** | `docs/production-readiness-report.md` Header & Section 5 | Claims `PRODUCTION READY` (`2026-11-24`) & lists `/api/v1/metrics` as publicly exempt | Superseded by Phases 5.12–5.15 (`PUBLIC_METRICS_ENABLED=false` requires auth on `/metrics`; external infra not yet live) | False confidence prior to external provisioning; surprise `401` on `/metrics` | Added historical-context notice linking `production_readiness_assessment.md` & new runbooks |
| **D-07** | `docs/security.md` Sections 1, 7 & 8 | Describes Sprint 10 API-key-only auth and claims `/docs`, `/redoc`, `/openapi.json` are public | Production enforces `OIDC_ENABLED` / BFF PKCE `S256`, disables `/docs`, `/redoc`, `/openapi.json` (`docs_url=None`), requires broker token & `*_FILE`, enforces HTTP rate limiting | Misleading security model & unexpected `404` on `/docs` in production | Synchronized `docs/security.md` with actual `main.py` / `config.py` / `broker.py` behavior |
| **D-08** | `README.md` Sections Status, Structure, Testing, Roadmap | Wrong filenames (`patch_builder.py`, `providers.py`, `reviews.py`), outdated `727+` tests, omitted `approval/`, `core/` modules, `scripts/`, and prod Compose files | Actual paths are `patch.py`, `provider.py`, `review.py`; `1,144+` non-Docker tests; full OIDC/BFF, rate limiter, Migration v5, & `LifecycleReconciler` implemented | Developer/operator confusion locating code and docs | Synchronized `README.md` & added canonical Runbooks navigation table |
| **D-09** | `docs/testing.md` Sections 2 & 5 | Marks `tests/security/`, `tests/agent/`, `tests/execution/`, `tests/e2e/` as `[Planned]` | Suites live in `tests/unit/`, `tests/integration/`, `tests/e2e/test_agentforge_e2e.py`, and `frontend/e2e/` | Operators overlook existing Playwright and chaos verification suites | Updated directory map and exact local commands |
| **D-10** | `docs/keycloak-authentication.md` Section 9 & 11 | Omits `OIDC_WEB_CLIENT_SECRET_FILE`, `BFF_*` cookie/TTL keys, and cites `agentforge.conf` (HTTP) instead of `agentforge-tls.conf.template` | All 7 BFF/OIDC settings exist in `config.py`; TLS production uses `agentforge-tls.conf.template` | Incomplete proxy/secret setup during Keycloak integration | Updated Section 9 table & Section 11 HTTPS reference |
| **D-11** | `docs/production-backup-recovery.md` Section 1 | States `<= 6h` RPO / `<= 30m` RTO without clearly qualifying them as unvalidated targets and without highlighting SQLite vs `agentforge-artifacts` manifest split | `backup_sqlite_database()` manifests hash ONLY `agentforge.db`; disk `.patch` files under `agentforge-artifacts/` are external and cron/off-host storage isn't provisioned yet | Restoring `.db` alone breaks external `.patch` integrity; RPO/RTO misread as proven SLAs | Marked RPO/RTO explicitly as proposed targets; added artifact sync boundary warning |
| **D-12** | `.env.example` (Audit Finding Only) | Lists `*_FILE` in prose comment only (`line 121`) and omits 15 optional/advanced `Settings` keys (`EXECUTION_BROKER_AUTH_TOKEN_FILE`, `GEMINI_API_KEY_FILE`, `BFF_COOKIE_NAME`, `RATE_LIMIT_DB_PATH`, etc.) | `backend/app/core/config.py` defines 120 `Settings` fields including 7 `*_FILE` loaders | Operators may miss supported overrides if reading `.env.example` alone | Documented all `120` `Settings` keys in `production_deployment_runbook.md` Section B and recorded exact diff here *(left `.env.example` untouched to preserve dev baseline cleanly)* |

---

## 3. Claims Verified Against Actual Code

- **Non-Negotiable Invariants:** Confirmed `AUTO_MERGE_ALLOWED=False` and `HOST_EXECUTION_FALLBACK_ALLOWED=False` in [`config.py`](../backend/app/core/config.py), [`main.py`](../backend/app/main.py), and [`docker-compose.prod.yml`](../docker-compose.prod.yml).
- **Port & Network Isolation:** Confirmed `agentforge`, `frontend`, `execution-broker`, and `docker-proxy` expose zero host ports in `docker-compose.prod.yml`; only `tls-proxy` binds `${AGENTFORGE_HTTPS_BIND:-127.0.0.1}:${AGENTFORGE_HTTPS_PORT:-3443}:8443` and joins `agentforge-internal` at static IP `172.30.10.250` outside dynamic pool `172.30.10.0/25`.
- **Two-Layer Rate Limiting:** Confirmed `limit_req_zone` in [`agentforge-tls.conf.template`](../deploy/nginx/agentforge-tls.conf.template) and SQLite-backed `IngressRateLimitMiddleware` / `ActorRateLimitMiddleware` (`rate_limit.py`) trusting only explicit proxy CIDRs matching `TLS_PROXY_INTERNAL_IP`.
- **Migration v5 & Pre-Upgrade Backup Safety (Phase 5.15.1 Hardened):** Confirmed `SqliteGovernanceStore.__init__()` serializes disk initialization across OS processes using `_cross_process_migration_lock` (`<db>.migration.lock` via `O_CREAT | O_EXCL` with dead-PID + TTL reclamation), computes `compute_sqlite_state_digest()` inside `BEGIN IMMEDIATE`, enforces exact `(source_db, source_schema_version, source_state_digest)` manifest/integrity validation in `_ensure_v5_pre_upgrade_backup()`, writes backup manifests atomically in `db_maintenance.py`, never deletes/overwrites older backups, and blocks migration fail-closed on checksum, integrity, permission, or ENOSPC errors.
- **Lifecycle Reconciliation:** Confirmed `LifecycleReconciler` (`lifecycle_reconciler.py`) implements dry-run prediction, `FileLeaseLock`, orphan `.patch` quarantine, approval/release SHA-256 protection, `WORKSPACE_RETENTION_SECONDS=3600` terminal-only cleanup with TOCTOU recheck, and `20/20` chaos test pass (`test_phase5_14_lifecycle_chaos.py`), with no HTTP endpoint or CLI wrapper yet.

## 4. Claims Explicitly Left Unverified / Unimplemented in Repo

- **Live External Production Operation:** Public host OS, firewall, domain DNS, public CA TLS issuance/renewal, external HTTPS Keycloak 26.1.4+ with PostgreSQL, real-CA Chromium verification without bypass, and off-host encrypted backup/restore drills have **not** been executed because external infrastructure is unprovisioned.
- **Prometheus / OpenTelemetry / Unattended Alerting:** `/api/v1/metrics` emits authenticated JSON only (`MetricsResponse`); external log shipping, cron/systemd backup timers, alert notifications, and automated `LifecycleReconciler` scheduling do not exist in the repository.
- **Container Image Build & Runtime Reproduction in Phase 5.15:** Deliberately skipped modifying or recreating existing local Docker containers (`docker-compose` config validation and Nginx syntax check verified read-only).

## 5. Security Concerns Highlighted for Operator Sign-Off

1. **Default Loopback Ingress Port (`docker-compose.prod.yml`):** `tls-proxy` defaults to `127.0.0.1:3443:8443`; public direct deployment must set `AGENTFORGE_HTTPS_BIND=0.0.0.0` and `AGENTFORGE_HTTPS_PORT=443` (or terminate via upstream host reverse proxy).
2. **SPA CSP `'unsafe-inline'`:** [`agentforge-tls.conf.template`](../deploy/nginx/agentforge-tls.conf.template) still allows `'unsafe-inline'` in SPA `script-src` and `style-src` on `/` (`API` routes use `default-src 'self'`).
3. **Backup Boundary Split & Retention Hygiene:** `scripts/db_backup.py` manifests do not cover external `.patch` files in `agentforge-artifacts/` or Keycloak PostgreSQL dumps; uncoordinated restores can cause `INTEGRITY_VIOLATION` or orphan states. Additionally, because `_ensure_v5_pre_upgrade_backup()` never deletes pre-existing `.pre-v5.*.bak` backups, repeated schema mutations between failed upgrades accumulate backup files requiring periodic operator/bucket cleanup after off-host archival. *(Note: The former Phase 5.15 concurrent cold-startup backup race was resolved in Phase 5.15.1 via `_cross_process_migration_lock` + `source_state_digest` verification, assuming co-located processes do not bypass SQLite locks.)*

## 6. Reproducibility & Verification Results

| Verification Check | Command Scope | Outcome |
|---|---|---|
| Markdown relative link validation (`16` created/updated docs) | Python `Path.exists()` resolver across all relative Markdown links | **PASS (`0` broken links)** |
| Secret & credential leak scan across `README.md` + all runbooks/docs | Regex scan (`AIza`, `ghp_`, `PRIVATE KEY`) | **PASS (`0` matches)** |
| `Settings` schema documentation coverage (`120` fields) | Verified every field of `Settings.model_fields` appears in `docs/production_deployment_runbook.md` | **PASS (`120 / 120` documented)** |
| Docker Compose configuration validation (`4` stacks) | `docker-compose.yml`, `+frontend`, `prod`, `prod+secrets` via `docker compose ... config -q` | **PASS (exit code `0`)** |
| Read-only Nginx TLS & IPAM invariant check + offline Keycloak realm render check | Verified `agentforge-tls.conf.template` proxy routing / anti-spoofing headers & `scripts/render_keycloak_realm.py` schema | **PASS** |
| Config, backup/restore, Keycloak OIDC, rate-limiting & lifecycle chaos suites | `pytest tests/unit/test_config.py tests/unit/test_db_backup_restore.py tests/unit/test_keycloak_oidc_integration.py tests/unit/test_rate_limiting.py tests/unit/test_phase5_14_lifecycle_chaos.py -q` | **PASS (`71 passed` in `19.93s`)** |

## 7. Remaining Production Blockers

1. Provision external hardened Linux host, `ufw`/SG rules, DNS (`<AGENTFORGE_DOMAIN>`, `<KEYCLOAK_DOMAIN>`, `CAA`), and CA TLS certificates (`/etc/agentforge/tls/`).
2. Provision external PostgreSQL 16.8+ and Keycloak 26.1.4+ (`start`, `sslRequired="all"`), import rendered realm, and seed explicit repository ACLs.
3. Populate `/etc/agentforge/secrets/` (`0440 root:10001`) and execute all `28` gates in [`docs/production-cutover-checklist.md`](production-cutover-checklist.md) including real-CA browser login and non-prod restore drill.
4. Deploy off-host encrypted backup automation, external monitoring/alerting, and scheduled `LifecycleReconciler` maintenance.
5. Plan PostgreSQL persistence migration before ever scaling beyond `1` backend replica.
