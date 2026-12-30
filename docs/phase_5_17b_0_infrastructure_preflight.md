# Phase 5.17B.0 — External Production Infrastructure Preflight & Reconciliation

- **Repository:** `D:\00. GITHUB\AgentForge`
- **Branch / Audited Baseline Commit:** `main` at `37903b48a46f02511ce07149ba1a95cc98dd394d` (`14` commits ahead of `origin/main` at `93b3fdf`)
- **Status:** **PLANNING ONLY — ZERO EXTERNAL INFRASTRUCTURE PROVISIONED**

---

## 1. Preserved Baseline Snapshot (Read-Only)

- **Workspace DB & Env:** `.env` (`289` B, SHA-256 `4443e63481daaaf7d48cbad24d57dde4285bbb49f69dca77133e3057cb6250a0`), `agentforge.db` (`245,760` B, `12/30/2026 12:55:11 PM`, SHA-256 `8DBDBD04BF28BD33C7B8AA6B9BC885AF051BFE913D5A30944F5D1053A75F0554`, read-only WAL sidecars untouched).
- **Local Workstation Docker (Dev/Rehearsal Only):** `7` running containers (`agentforge-tls-proxy`, `agentforge-app`, `agentforge-keycloak-iso`, `agentforge-kc-postgres-iso`, `agentforge-frontend`, `agentforge-execution-broker`, `agentforge-docker-proxy`), `6` exited historical dev/retest containers, `17` images, `10` networks, `11` volumes — all untouched.
- **Preserved Untracked Docs:** [`phase_5_14_persistence_audit.md`](phase_5_14_persistence_audit.md) and [`production_readiness_assessment.md`](production_readiness_assessment.md).

---

## 2. Production Infrastructure Requirements (Actual Architecture Audit)

### A. Application Host (`EXTERNAL_DEPENDENCY`)
- **OS & Engine:** Dedicated Ubuntu 24.04 LTS or Debian 12 Linux host with official Docker CE `24.0+` + Compose v2 plugin (`live-restore: true`, `json-file` log driver capped at `20m` × `5`).
- **Architecturally Estimated Sizing (Not Live-Benchmarked):** `>=4 vCPU / 8 GB RAM / 80 GB NVMe` minimum (`4–8 vCPU / 16 GB RAM / 120+ GB NVMe` recommended) matching Compose limits in [`docker-compose.prod.yml`](../docker-compose.prod.yml) (`agentforge` `2.0 CPU/1G`, `execution-broker` `1.0 CPU/512M`, `docker-proxy` `0.5 CPU/128M`, `frontend` `0.5 CPU/256M`, `tls-proxy` `0.5 CPU/256M`) plus `<=2.0 CPU/512m/64 PIDs` sandbox bursts.
- **Host Hardening:** Continuous NTP (`systemd-timesyncd`/`chrony` — mandatory for `OIDC_CLOCK_SKEW_SECONDS=30`), `ufw`/Cloud SG firewall (`443/tcp` open; `22/tcp` restricted to `<ADMIN_TRUSTED_CIDR>`; `8000`/`8001`/`2375`/`5432`/`9000` blocked), Ed25519 SSH (`PermitRootLogin no`, `PasswordAuthentication no`), LUKS/KMS disk encryption, `unattended-upgrades`, and external log/metric forwarding agents.

### B. External Identity Infrastructure (`EXTERNAL_DEPENDENCY`)
- **Keycloak `26.1.4+` + PostgreSQL `16.8+`:** Production `start` / `--optimized` mode over HTTPS (`https://<KEYCLOAK_DOMAIN>`, `sslRequired="all"`), backed by dedicated external PostgreSQL `16.8+` (`sslmode=verify-full`, `scram-sha-256`, isolated role, `pg_dump -Fc` + WAL PITR). Port `9000` management interface must remain private-only.
- **OIDC & Realm Contract:** Generated via [`render_keycloak_realm.py`](../scripts/render_keycloak_realm.py) (`agentforge-web` `publicClient=false`, `standardFlowEnabled=true`, implicit/direct/service-account disabled, `fullScopeAllowed=false`, PKCE `S256`, exact callback `https://<AGENTFORGE_DOMAIN>/api/v1/auth/callback`, exact `webOrigins`, `##`-delimited `post.logout.redirect.uris`, `300s` access TTL, `1800s` idle / `28800s` SSO max, `revokeRefreshToken=true`, `refreshTokenMaxReuse=0`).
- **SMTP & Admin Governance:** `verifyEmail=true` requires an authenticated external SMTP relay in the Keycloak realm (`AgentForge` has no SMTP client). Bootstrap admin accounts require TOTP MFA, separate credential lifecycle, and hold zero implicit AgentForge repository privileges (`authorization.py`).

### C. Application Database & Persistence (`IMPLEMENTED` Single-Node / `NOT_IMPLEMENTED` Automation)
- **Current Single-Node Boundary (`STORAGE_BACKEND=sqlite`):** Supports **`replicas=1`** on local POSIX NVMe (no NFS/SMB on `agentforge-storage`). Schema includes `schema_migrations` (`v1..v5`) and `identity_schema_migrations` (`v1..v3`), `_cross_process_migration_lock`, and verified pre-v5 snapshots. Multi-replica horizontal scaling (`G-DB-03`) remains `NOT_IMPLEMENTED`.
- **Backup & Restore:** [`db_backup.py`](../scripts/db_backup.py) / [`db_restore.py`](../scripts/db_restore.py) cover `agentforge.db` (plus `artifact_vault` BLOBs), but external `.patch` files under `agentforge-artifacts/{generation,repair}` are **not** bundled automatically (`G-BAK-01`). Automated 6-hourly encrypted off-host scheduling bundling `.db` + `agentforge-artifacts` + Keycloak `pg_dump -Fc` and monthly cold `/tmp/dr-drill` verification (`G-DR-01`) must be built/provisioned before exposure. *(Proposed targets — not proven SLAs: `RPO <= 6h` snapshot / `<= 5–15m` Postgres WAL PITR; `RTO <= 30m` single-host / `<= 2h` cold rebuild.)*

### D. Network & Ingress (`PARTIALLY_IMPLEMENTED` / `EXTERNAL_DEPENDENCY`)
- **Sole Public Ingress:** `tls-proxy` (`nginx:1.27-alpine@sha256:65645c7b...`, UID `101`, `172.30.10.250/32`) is the only container publishing host ports (`agentforge-internal` dynamic pool restricted to `172.30.10.0/25`, matching `RATE_LIMIT_TRUSTED_PROXIES=["172.30.10.250/32"]`; `broker-internal` `internal: true`; sandbox `--network none`).
- **Pre-Cutover Configurations Needed:** Override `AGENTFORGE_HTTPS_BIND=0.0.0.0` & `AGENTFORGE_HTTPS_PORT=443` (default `127.0.0.1:3443`); publish public `A`/`AAAA`/`CAA` DNS; issue public CA cert + deploy hook (`up -d --force-recreate --no-deps tls-proxy`); configure upstream LB `ngx_http_realip_module` if TLS terminates externally; address missing port 80 HTTP->HTTPS block externally; review SPA `'unsafe-inline'` CSP removal.

### E. Secrets (`IMPLEMENTED` Loaders / `EXTERNAL_DEPENDENCY` Provisioning)
- Host `/etc/agentforge/secrets/` (`0750 root:10001`), individual files (`0440 root:10001`): `broker_auth_token` (mounted to `agentforge` & `execution-broker`), `oidc_web_secret`, `gemini_api_key`, optional `github_token` / `openai_api_key` / `secret_key` (mounted solely to `agentforge` via `*_FILE`, never in frontend/proxy/sandbox/logs/Git/DB backups).

---

## 3. Reconciliation Across Phase 5.16–5.17A.2 & Code-vs-Doc Drift Audit

| Requirement Domain | Classification | Reconciled Source Evidence |
|---|---|---|
| Core App Security Invariants, Vault SHA-256, ACLs, SoD, Broker/Sandbox, Rate Limit, `.env`/DB Guards | `IMPLEMENTED` | Verified locally across Phases 5.16–5.17A.2 (`1183 passed, 18 skipped` reproducible backend runs, `49/49` regression tests, `8/8` Docker sandbox isolation, Playwright `4/4`). |
| `docker-compose.prod.yml` Ingress Defaults, Nginx LB Real-IP, SPA `'unsafe-inline'` CSP, Port 80 Redirect | `PARTIALLY_IMPLEMENTED` | Defaults bind `127.0.0.1:3443`; `agentforge-tls.conf.template` listens strictly on `8443 ssl`, assumes direct `$remote_addr`, and keeps `'unsafe-inline'` in `/` SPA CSP. |
| Coordinated DB + External `.patch` + Postgres Backup Automation, DR Drills, App Postgres HA, Native Prometheus Exporter | `NOT_IMPLEMENTED` | Only manual SQLite CLI scripts (`db_backup.py`/`db_restore.py`) and JSON `/api/v1/metrics` exist today. |
| Dedicated LTS Linux Host, Firewall, NTP, DNS, Public CA TLS + Renewal, External Keycloak 26.x + Postgres 16.8+ + SMTP, Host Secret Files, External Monitoring/Alerting | `EXTERNAL_DEPENDENCY` | Zero external infrastructure provisioned or modified yet. |
| Live CA Browser Verification, Positive `dry_run` Prod Release, Prod Gemini Smoke, Live Neg ACL, Off-Host Cold Restore Drill, Remote CI on Latest Commits | `NOT_VERIFIED` | Requires Phase 5.17B provisioning / authorized `git push`. |

**Documented Code-vs-Doc Drift Flagged (Do Not Treat Old Doc Text as Live Code):**
- [`production-cutover-checklist.md`](production-cutover-checklist.md) Step 14 refers to `identity_schema_migrations v1–v2`; actual code in [`identity_store.py`](../backend/app/approval/identity_store.py) (`IDENTITY_SCHEMA_LATEST_VERSION = 3`) and `agentforge.db` contain **`v1–v3`**. *(Update Step 14 in cutover checklist cleanly when executing Phase 5.17B.)*
- Documentation blueprints do **not** implement external dependencies (PostgreSQL, Keycloak 26.x, SMTP, CA TLS, or automated off-host backups remain `EXTERNAL_DEPENDENCY` / `NOT_IMPLEMENTED` until built and verified live).
