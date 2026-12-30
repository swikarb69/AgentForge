# Phase 5.16 — External Infrastructure & Architecture Audit

- **Repository:** `D:\00. GITHUB\AgentForge` (`swikarb69/AgentForge`)
- **Branch / Audited Baseline Commit:** `main` at `3ab9fafbf6f6cbe6561ce6a9751c62e953afb80d` (`test: harden rate-limit and migration lock reliability`)
- **Audit Scope:** Strictly non-destructive Stage 0 baseline/runtime inventory + Stage 1 cross-file implementation vs. infrastructure audit. Zero containers, volumes, networks, DBs, DNS records, or external services were created or modified.

---

## 1. Stage 0 Runtime & Local Workstation Inventory (Read-Only Snapshot)

Observed non-destructively prior to Phase 5.16 blueprint authoring:
- **Git State:** `main` @ `3ab9fafbf6f6cbe6561ce6a9751c62e953afb80d`, `10` commits ahead of `origin/main`, preserving untracked [`phase_5_14_persistence_audit.md`](phase_5_14_persistence_audit.md) and [`production_readiness_assessment.md`](production_readiness_assessment.md).
- **Local Workstation Docker State (Dev / Rehearsal — NOT External Production):**
  - **Active Compose Projects (`docker compose ls -a`):** `agentforge` (`docker-compose.yml` + `4f-cutover` + `frontend` + `keycloak`), `agentforge-kc-iso`, plus exited historical `agentforge-kc-retest` and `agentforge-kc-tls`.
  - **Running Containers (`7`):** `agentforge-app` (`0.0.0.0:8000->8000`), `agentforge-frontend` (`127.0.0.1:3000->8080`), `agentforge-tls-proxy` (`127.0.0.1:3443->443`), `agentforge-keycloak-iso` (`127.0.0.1:18445->8443`), `agentforge-kc-postgres-iso` (`5432`), `agentforge-execution-broker`, `agentforge-docker-proxy` *(plus `6` exited dev/retest containers cleanly untouched)*. Notice the running local `agentforge-app` reflects the **dev `docker-compose.yml` host port bind (`8000`)**, whereas target **`docker-compose.prod.yml` binds zero host ports on `agentforge` and `frontend`**.
  - **Local Volumes (`11`) & Disk Paths:** `agentforge-storage`, `agentforge-artifacts`, `agentforge-workspaces`, `keycloak-postgres-data`, `keycloak-postgres-iso-data` (and historical test volumes); on workspace disk: `.env` present (not read/exposed), `agentforge.db` present, `agentforge-artifacts/` holds `1,253` files, `agentforge-workspaces/` `0` dirs, `backups/` absent.

---

## 2. Stage 1 Cross-Repository Architecture Findings

### 1. Existing Implemented Capabilities (Verified in Source)
- **Container & Sandbox Isolation:** [`Dockerfile`](../Dockerfile) (`app-runtime` omits Docker CLI, UID `10001`; `broker-runtime` adds Docker CLI only to broker), [`frontend/Dockerfile`](../frontend/Dockerfile) (UID `101` unprivileged Nginx), [`sandbox/Dockerfile`](../sandbox/Dockerfile) (`sandboxuser` UID `10001`), [`docker-compose.prod.yml`](../docker-compose.prod.yml) (all upstream digests pinned, `read_only`, `cap_drop ALL`, `no-new-privileges`, `internal: true` networks, resource limits), [`backend/app/execution/broker.py`](../backend/app/execution/broker.py) (mandatory bearer auth, immutable ceilings).
- **Edge & Rate Limiting:** [`deploy/nginx/agentforge-tls.conf.template`](../deploy/nginx/agentforge-tls.conf.template) (`TLSv1.2`/`1.3`, HSTS via [`security-headers-tls.conf`](../deploy/nginx/security-headers-tls.conf), `limit_req_zone`, `$remote_addr` forwarding, API CSP `default-src 'self'`), [`backend/app/core/rate_limit.py`](../backend/app/core/rate_limit.py) (SQLite WAL counter store + fail-closed `503` + exact `/32` proxy trust validation in `config.py`).
- **Identity, Auth & Governance:** `auth.py`, `oidc.py`, `identity_store.py` (`(issuer, subject)` strict mapping, zero auto email-link, PKCE `S256`, hashed `HttpOnly`/`Secure` BFF sessions, CSRF + `Origin`), `authorization.py` (centralized ACLs; Keycloak `administrator` denied repo bypasses), `artifact_vault.py`, `governance_store.py` (`_cross_process_migration_lock` with `pid_start_token` + heartbeat + atomic manifests + `source_state_digest`), `service_history.py`, `lifecycle_reconciler.py`, `scripts/db_backup.py`, `scripts/db_restore.py`, `scripts/render_keycloak_realm.py`.

### 2. Missing Capabilities (Not Implemented in Repo / External Infra)
- Zero live external infrastructure provisioned (Linux host, firewall, DNS, public CA cert/renewal timer, external HTTPS Keycloak 26.x + Postgres 16.8+, host `/etc/agentforge/secrets/`).
- No automated off-host backup cron/systemd jobs packaging **`agentforge.db` + external `agentforge-artifacts/*.patch` + Keycloak `pg_dump`** together cleanly (`scripts/db_backup.py` covers `.db` only).
- No Prometheus `/metrics` exporter, OpenTelemetry pipeline, external log shipper, alert rules, or Grafana dashboards (`/api/v1/metrics` returns authenticated JSON only).
- No `agentforge-app` PostgreSQL backend yet (`replicas > 1` blocked on single-host SQLite WAL).
- No standalone CLI wrapper in `scripts/` or HTTP admin endpoint for `LifecycleReconciler` (verified Python API only).

### 3. Partially Implemented Capabilities
- `docker-compose.prod.yml` binds `tls-proxy` to `${AGENTFORGE_HTTPS_BIND:-127.0.0.1}:${AGENTFORGE_HTTPS_PORT:-3443}:8443`, requiring explicit `0.0.0.0`/`443` or upstream LB config cleanly in production; internal `agentforge*` image names use version tags until pushed by digest to a private registry.
- Frontend SPA Nginx route in `agentforge-tls.conf.template` keeps `'unsafe-inline'` in `script-src`/`style-src` while `/api/*` uses strict `default-src 'self'`.
- `Settings` covers `120` fields including `7` `*_FILE` loaders (now fully documented in `production_deployment_runbook.md`), though `.env.example` omits `15` optional/advanced key names in sample listings.

### 4. Security Assumptions
- Cooperating host processes do not hold root/DB-owner privileges to tamper out-of-band with SQLite triggers, `.migration.lock`, or plaintext disk `.patch` files.
- If an external Cloud LB terminates TLS upstream of `tls-proxy`, explicit `ngx_http_realip_module` directives must be added to `agentforge-tls.conf.template` so rate limiting does not collapse all callers onto the LB IP.
- `verifyEmail=true` in `deploy/keycloak/agentforge-realm.json` assumes Keycloak has a working external SMTP relay configured if self-service email verification / password reset is used.

### 5. Operational Risks & Documentation Drift Summary
- Operational discrepancies across older pre-Phase-5.15 docs (`nginx -t` missing UID `101` tmpfs, `nginx -s reload` vs `--force-recreate`, RPO/RTO SLA wording, outdated `README`/`testing.md`/`security.md`) were resolved in Phase 5.15 and Phase 5.15.1; `agentforge-app` remote CI verification on commits `5.13`–`5.16` remains pending an authorized `git push`.
