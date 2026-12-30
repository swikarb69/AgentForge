# AgentForge — Phase 5 Production Hardening & Release Engineering Guide

**Repository:** `swikarb69/AgentForge` (`main`)
**Scope:** Keycloak OIDC Hardening, TLS Edge Reverse Proxy, Network & Docker Isolation, Authentication Policy, SQLite/PostgreSQL Strategy, Secret Management, Observability, CI/CD, and Operations

---

## 1. Final Production Architecture

```text
Internet / Corporate Users
  │ HTTPS (TLSv1.2 / TLSv1.3, HSTS, limit_req_zone)
  ▼
agentforge-tls-proxy (nginx:1.27-alpine UID 101:101, 172.30.10.250, read_only, cap_drop ALL)
  ├──[/api/*]──► agentforge-app (agentforge:0.11.0 app-runtime, NO host ports, NO Docker CLI, UID 10001)
  │                ├──► Keycloak 26.x IdP (HTTPS issuer + RS256/PS256/ES256 JWKS)
  │                ├──► Gemini API (gemini-2.5-flash via provider-owned httpx.AsyncClient)
  │                ├──► SQLite WAL Store (/app/agentforge-storage/agentforge.db, 0600, v5 durable histories)
  │                └──► agentforge-execution-broker (HTTP broker-auth on agentforge-internal)
  │                       └──► agentforge-docker-proxy (pinned sha256 digest on broker-internal)
  │                              └──► agentforge-sandbox (--network none, --read-only)
  └──[/]──────► agentforge-frontend (nginxinc/nginx-unprivileged:1.27-alpine, NO host ports, UID 101:101)
```

---

## 2. Deployment Prerequisites

- **Runtime Engine:** Linux host / VM or Docker Engine 24+ with Docker Compose v2.
- **Identity Provider:** External or managed Keycloak 26.1.4+ over HTTPS (`sslRequired="all"`).
- **TLS Certificate Material:** CA-signed certificate (`tls.crt` + full chain) and private key (`tls.key`) stored **outside Git** with restrictive permissions (`0600`).
- **Gemini Credential:** Valid `GEMINI_API_KEY` injected at runtime (never committed or built into images).
- **Python 3.13+ & Node 24** for running operator tools and CI checks.

---

## 3. Environment Configuration

Copy [`.env.example`](../.env.example) to `.env` or inject environment values via your orchestrator/secrets manager. Critical production values:

- `ENVIRONMENT=production`
- `LOG_FORMAT=json`
- `AUTO_MERGE_ALLOWED=false` *(mandatory non-negotiable invariant)*
- `HOST_EXECUTION_FALLBACK_ALLOWED=false` *(mandatory non-negotiable invariant)*
- `OIDC_ENABLED=true`
- `OIDC_ALLOW_INSECURE_HTTP=false`
- `BFF_COOKIE_SECURE=true`
- `API_KEY_AUTH_ENABLED=false` *(disables legacy shared static `X-API-Key` fallback in OIDC production)*
- `APP_PUBLIC_BASE_URL=https://<your-domain>`
- `OIDC_ISSUER_URL=https://<your-keycloak-domain>/realms/agentforge`
- `CORS_ORIGINS=["https://<your-domain>"]`
- `RATE_LIMIT_ENABLED=true`, `RATE_LIMIT_FAIL_CLOSED=true`, `RATE_LIMIT_TRUSTED_PROXIES=["172.30.10.250/32"]`, `TLS_PROXY_INTERNAL_IP=172.30.10.250`
- `TLS_CERT_PATH=/etc/agentforge/tls/tls.crt` and `TLS_KEY_PATH=/etc/agentforge/tls/tls.key`
- `NGINX_SERVER_NAME=<your-domain>`

*(See [production_deployment_runbook.md](production_deployment_runbook.md) for full `*_FILE` secret provisioning, rate-limit proxy trust validation, and preflight checks.)*

---

## 4. Secret Management & File-Based Injection

`Settings` (`backend/app/core/config.py`) and `verify_broker_auth` (`backend/app/execution/broker.py`) support Docker/Kubernetes file-mounted secrets cleanly:

- `API_KEY_FILE`
- `SECRET_KEY_FILE`
- `GEMINI_API_KEY_FILE`
- `OPENAI_API_KEY_FILE`
- `GITHUB_TOKEN_FILE`
- `EXECUTION_BROKER_AUTH_TOKEN_FILE`
- `OIDC_WEB_CLIENT_SECRET_FILE`

**Invariants:**
1. Missing, directory, or whitespace-only `*_FILE` targets fail startup closed.
2. `get_redacted_summary()` replaces all `SecretStr` values with `"[CONFIGURED]"`.
3. `StructuredJsonFormatter` + `RedactingLogFilter` scrub `AIza...`, `ghp_...`, `github_pat_...`, `sk-...`, `Bearer ...`, and session cookies before emitting logs.
4. No `GEMINI_API_KEY`, client secret, or broker token is passed into `frontend/`, browser storage, Vite build args, or sandbox containers.

---

## 5. Keycloak Setup & Realm Provisioning

[`deploy/keycloak/agentforge-realm.json`](../deploy/keycloak/agentforge-realm.json) provides the local baseline using `##`-delimited `post.logout.redirect.uris` (`http://localhost:8000/##http://localhost:8000/login##http://localhost:3000/##http://localhost:3000/login`) as required by Keycloak 26.

For any HTTPS production host, render a deployment-specific realm import without static secrets or wildcards:

```bash
python scripts/render_keycloak_realm.py \
  --public-base-url https://agentforge.example.com \
  --ssl-required all \
  --output /secure/path/agentforge-realm.prod.json
```

**Enforced Realm Properties:** `sslRequired="all"`, `registrationAllowed=false`, `bruteForceProtected=true`, `revokeRefreshToken=true`, `refreshTokenMaxReuse=0`, PKCE `S256`, `fullScopeAllowed=false`, `directAccessGrantsEnabled=false`, `defaultRoles=["user"]`, and explicit `agentforge-api` audience mapper. Configure `agentforge-web`'s client secret directly in Keycloak or via Keycloak Admin CLI/IaC — never commit it to Git.

---

## 6. TLS Certificate Provisioning & Proxy Configuration

1. Provision your trusted CA certificate (`tls.crt`, `0644 root:101`) and private key (`tls.key`, `0640 root:101`) into an external host path (e.g., `/etc/agentforge/tls/`, never committed to Git; `.dockerignore` excludes `deploy/tls/`).
2. [`deploy/nginx/agentforge-tls.conf.template`](../deploy/nginx/agentforge-tls.conf.template) configures:
   - `TLSv1.2` + `TLSv1.3` only, strong AEAD ciphers, `ssl_session_tickets off`, `server_tokens off`, `client_max_body_size 2m`.
   - Controlled `X-Forwarded-Proto https` header injection toward internal `frontend:8080`.
   - [`deploy/nginx/security-headers-tls.conf`](../deploy/nginx/security-headers-tls.conf), which enables `Strict-Transport-Security "max-age=31536000; includeSubDomains" always;` strictly on the TLS edge listener.

---

## 7. Docker Hardened Deployment (`docker-compose.prod.yml`)

[`docker-compose.prod.yml`](../docker-compose.prod.yml) eliminates direct host port exposure on the backend (`agentforge`) and SPA (`frontend`), uses explicit multi-target Dockerfiles (`target: app-runtime` excludes Docker CLI from `agentforge-app`, reducing image size to `442 MB` vs `801 MB` for `agentforge-broker:0.11.0` `target: broker-runtime`) with all upstream `FROM` base images pinned to immutable OCI SHA-256 index digests, pins `tecnativa/docker-socket-proxy` and `nginx:1.27-alpine` by immutable SHA-256 digest (`tls-proxy` running non-root `101:101` with `/usr/bin/curl` healthcheck), enforces `read_only: true`, `cap_drop: [ALL]`, `no-new-privileges:true`, and resource limits. (See [phase-5.3-supply-chain-runtime-verification.md](phase-5.3-supply-chain-runtime-verification.md) for digest evidence and [phase-5.4-full-stack-runtime-rehearsal.md](phase-5.4-full-stack-runtime-rehearsal.md) for full-stack isolated runtime verification closing `HIGH-02`.)

> **Compose `tmpfs` Note:** In rehearsal and Compose setups on Windows Docker Desktop under `read_only: true`, use bare path entries (e.g., `- /tmp`) for `agentforge` and `execution-broker` services, while `tls-proxy` retains explicit ownership options (`/tmp:uid=101,gid=101`, `/var/run:uid=101,gid=101`, etc.) cleanly.

Validate & start (with external secrets overlay and env variables populated; see [production_deployment_runbook.md](production_deployment_runbook.md)):
```bash
docker compose -f docker-compose.prod.yml -f /etc/agentforge/docker-compose.secrets.yml config -q
docker compose -f docker-compose.prod.yml -f /etc/agentforge/docker-compose.secrets.yml up -d
```

For local HTTP developer work, [`docker-compose.yml`](../docker-compose.yml) binds backend port `8000` exclusively to `127.0.0.1:8000:8000` rather than `0.0.0.0:8000`.

---

## 8. Database Architecture & PostgreSQL Migration Assessment

- **Current Production-Ready State (Single-Instance):** SQLite WAL mode with `PRAGMA busy_timeout=30000`, `PRAGMA foreign_keys=ON`, restrictive `0600` POSIX permissions, SQL triggers protecting immutability (`BEFORE UPDATE`/`BEFORE DELETE`), schema migrations, and atomic lease reservations (`SqliteGovernanceStore`, `SqliteArtifactVault`, `SqliteIdentityStore`, `SqliteWorkflowStore`).
- **When PostgreSQL Is Required:** Multi-replica horizontal backend scaling, active-active HA, or network-attached shared DB tiers require migrating from SQLite to PostgreSQL 16+ because SQLite WAL locks per host file.
- **PostgreSQL Migration Blueprint (Future Authorized Sprint):**
  1. Translate SQLite tables (`schema_migrations`, `identity_schema_migrations`, `users`, `external_identities`, `user_repository_permissions`, `identity_audit_events`, `oidc_auth_states`, `bff_sessions`, `artifact_vault`, `approval_requests`, `approval_audit_events`, `release_executions`, `resource_ownership`, `workflows`, `stages`, `idempotency_keys`, `workflow_locks`) cleanly with `BIGSERIAL` / `TIMESTAMPTZ` / `BYTEA` types and PL/pgSQL immutability trigger functions.
  2. Replace file-level lock + WAL transactions with `SELECT ... FOR UPDATE` inside `psycopg` (v3) transactions.
  3. Export SQLite rows using online backup -> checksummed ETL verification before switching `STORAGE_BACKEND=postgres`. Do **not** switch live SQLite runtime until migration rehearsal passes full governance/immutability tests.

---

## 9. Backup & Restore Procedures

- Verified online backup & restore tools live in `backend/app/core/db_maintenance.py`, [`scripts/db_backup.py`](../scripts/db_backup.py), and [`scripts/db_restore.py`](../scripts/db_restore.py). Checksum manifest `.sha256.json` validation is mandatory by default unless `--allow-unverified-legacy` is explicitly passed for legacy recovery:

```bash
# Online WAL-consistent backup + SHA-256 manifest + integrity check
python scripts/db_backup.py \
  --source /app/agentforge-storage/agentforge.db \
  --output /backups/agentforge-$(date -u +%Y%m%dT%H%M%SZ).db

# Verify & atomically restore (stops writes / app first in maintenance window)
python scripts/db_restore.py \
  --backup /backups/agentforge-20261229T000000Z.db \
  --target /app/agentforge-storage/agentforge.db
```

---

## 10. Health Checks

- Edge proxy liveness: `GET https://<host>/healthz` -> HTTP `200 ok`
- App liveness: `GET /api/v1/health` -> HTTP `200 {"status": "healthy"}`
- Subsystem readiness: `GET /api/v1/ready` -> probes SQLite workflow storage, **HTTP `execution-broker` `/health` when `EXECUTION_BROKER_URL` is configured** (or local CLI fallback in dev), configuration invariants, and OIDC readiness (`503` if degraded).

---

## 11. Monitoring & Observability

- Structured JSON logs (`LOG_FORMAT=json`) emit `timestamp`, `level`, `logger`, `correlation_id` (`X-Correlation-ID` / `X-Request-ID`), and scrubbed messages.
- `GET /api/v1/metrics` requires authentication in `ENVIRONMENT=production` by default (unless `PUBLIC_METRICS_ENABLED=true` is explicitly configured inside an isolated monitoring network) and returns workflow counts, host uptime/PID metrics, and non-sensitive `operations` counters (`auth_failures`, `authz_denials`, `generation_successes`, `generation_failures`, `broker_failures`).
- Both `agentforge-app` and `agentforge-execution-broker` enforce secret-scrubbed JSON logging when `LOG_FORMAT=json`.

---

## 12. Troubleshooting

- **`503` on `/api/v1/ready` (`docker_sandbox`):** Check `agentforge-execution-broker` health and `agentforge-docker-proxy` connectivity (`docker logs agentforge-execution-broker`).
- **Keycloak logout `"Invalid redirect uri"`:** Verify `post.logout.redirect.uris` uses `##` delimiters and exact `/login` URL rendered via `scripts/render_keycloak_realm.py`.
- **`401` on `X-API-Key`:** Expected when `OIDC_ENABLED=true` and `API_KEY_AUTH_ENABLED=false`; authenticate via OIDC Bearer JWT or BFF session cookie + CSRF header.

---

## 13. Incident Response

1. **Suspected session or user compromise:** Disable actor in `POST /api/v1/auth/users/{actor_id}/disable`, revoke Keycloak sessions via Keycloak Admin Console, and review `identity_audit_events`.
2. **Suspected broker/sandbox anomaly:** Inspect `agentforge-docker-proxy` and `agentforge-execution-broker` logs; stop `execution-broker` to enforce immediate fail-closed execution denial (zero host fallback).
3. **Suspected API key / secret exposure:** Immediately rotate compromised secret (Section 14) and inspect `identity_audit_events` + release logs.

---

## 14. Credential Rotation

Rotate secrets in order without rebuilding images:
1. **`EXECUTION_BROKER_AUTH_TOKEN`:** Update mounted secret file or `.env`, recreate `execution-broker` and `agentforge-app` together.
2. **`OIDC_WEB_CLIENT_SECRET`:** Regenerate in Keycloak client `agentforge-web`, update mounted secret file, recreate `agentforge-app`.
3. **`GEMINI_API_KEY` / `GITHUB_TOKEN`:** Replace mounted secret file and restart `agentforge-app`.
4. **TLS Certificate / Key:** Replace read-only mounted files and reload `tls-proxy` (`docker exec agentforge-tls-proxy nginx -s reload`).

---

## 15. Upgrade Procedure

1. Take an online verified DB backup (`scripts/db_backup.py`).
2. Pull/tag target commit and run full CI checks.
3. Validate Compose: `docker compose -f docker-compose.prod.yml config -q`.
4. Build updated images and perform rolling recreate (`docker compose -f docker-compose.prod.yml up -d --build`).
5. Verify `/api/v1/health` and `/api/v1/ready` (`ready: true`).

---

## 16. Rollback Procedure

1. Redeploy previous pinned image tag with the verified backup Compose definition.
2. If schema or state rollback is necessary, stop `agentforge-app`, restore verified backup with `scripts/db_restore.py`, and restart `agentforge-app`.

---

## 17. Summary of Security Controls

- Zero auto-merge (`AUTO_MERGE_ALLOWED=false`) and zero host execution fallback (`HOST_EXECUTION_FALLBACK_ALLOWED=false`).
- Broker-mediated sandbox containers (`--network none`, `--read-only`, `--cap-drop ALL`, `no-new-privileges`), zero Docker CLI/socket inside `agentforge-app`.
- PKCE S256 OIDC + hashed server-side BFF sessions (`HttpOnly`, `Secure`, `SameSite=Lax`) + CSRF + Origin checks.
- Least-privilege Keycloak role mapping + explicit per-repository ACLs in `user_repository_permissions`.
- HTTP request payload cap (`MAX_REQUEST_BODY_BYTES=2097152`) and structured secret-scrubbed logs.

---

## 18. Known Remaining Limitations (Real Environment Boundaries)

1. **Multi-replica backend scaling** requires migrating SQLite WAL stores to PostgreSQL 16+ (documented blueprint in Section 8).
2. **External PKI / DNS domain provisioning** (DNS A/AAAA records, corporate CA or Let's Encrypt issuance) must be supplied by the deployment environment before exposing `docker-compose.prod.yml` publicly.
3. **Host-side PostgreSQL / Keycloak HA** assumes an external managed or replicated Keycloak cluster matching the hardened realm template.
