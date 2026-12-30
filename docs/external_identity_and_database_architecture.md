# AgentForge — External Identity, Database & Secret Architecture

**Audited Baseline:** `3ab9fafbf6f6cbe6561ce6a9751c62e953afb80d` (`main`)  
**Scope:** External Keycloak `26.x`, PostgreSQL Architecture (Keycloak DB + Future App DB Migration Target), Current SQLite Persistence (`STORAGE_BACKEND=sqlite`), and `*_FILE` Secret Lifecycle.

---

## 1. Identity & Database Dependency Topology

```mermaid
flowchart TD
    Browser["User Browser"]
    TLS["agentforge-tls-proxy (HTTPS)"]
    BFF["agentforge-app BFF (/api/v1/auth/*)"]
    KC["External Keycloak 26.x (HTTPS, start prod)"]
    KCPG[("External Keycloak Postgres 16.8+ (TLS, PITR)")]
    AppDB[("Current: Single-Host SQLite WAL (agentforge.db)")]
    FuturePG[("Future Target: App PostgreSQL 16+ (Required for >1 Replica)")]
    Secrets["Host /etc/agentforge/secrets/ (0440 root:10001, *_FILE :ro)"]

    Browser -->|"PKCE S256 Redirect / Session Cookie"| TLS --> BFF
    BFF -->|"Authorization Code + OIDC_WEB_CLIENT_SECRET"| KC
    BFF -->|"GET JWKS (RS256/PS256/ES256)"| KC
    KC --> KCPG
    BFF --> AppDB
    Secrets -.->|":ro Bind Mount"| BFF
    AppDB -.->|"Future Migration Sprint"| FuturePG
```

---

## A. External Keycloak 26.x Architecture

Operational setup steps live in [production-keycloak-setup.md](production-keycloak-setup.md) and [keycloak-authentication.md](keycloak-authentication.md); architectural requirements are summarized below:

- **Deployment Mode & Transport:** External or dedicated hardened container/cluster running Keycloak `26.1.4+` in **`start` (or `--optimized`)** production mode — **never `start-dev`**. Served strictly over HTTPS (`sslRequired="all"`, `KC_HOSTNAME=https://<KEYCLOAK_DOMAIN>`), keeping port `9000` (health/management) on private interfaces only.
- **Backing Database:** Dedicated external PostgreSQL `16.8+` (`kc_db`) with TLS and automated `pg_dump`/PITR backups; never embedded H2 file storage.
- **Realm & Client Configuration (`scripts/render_keycloak_realm.py`):** Renders `deploy/keycloak/agentforge-realm.json` cleanly with zero static users/secrets, `publicClient=false`, `standardFlowEnabled=true`, `implicitFlowEnabled=false`, `directAccessGrantsEnabled=false`, `fullScopeAllowed=false`, PKCE `S256`, exact `https://<AGENTFORGE_DOMAIN>/api/v1/auth/callback` redirect URI, exact `webOrigins`, and Keycloak 26 `##`-delimited `post.logout.redirect.uris`.
- **Session & Token Lifetimes (Configured in Realm JSON):**
  - Access token: `300s` (5m)
  - Authorization code: `60s`
  - Single-use rotating refresh tokens: `revokeRefreshToken=true`, `refreshTokenMaxReuse=0`
  - SSO idle / max lifespan: `1800s` / `28800s` (`8h`, aligned with `BFF_SESSION_TTL_SECONDS=28800`)
  - Brute-force lockout enabled (`failureFactor=5`), password policy (`12+` chars, complexity, history `5`), `CONFIGURE_TOTP` + `VERIFY_EMAIL` required actions.
- **Identity Mapping & Admin Governance:** Strictly `(issuer, subject)` inside `SqliteIdentityStore`; zero automatic email merging; Keycloak `administrator` never bypasses repository ACLs (`user_repository_permissions`).
- **Keycloak Backup, Upgrade & Rollback Strategy:** Coordinate logical `pg_dump -Fc` + redacted realm export before any Keycloak minor/major version bump; test upgrades in isolated staging first; rollback by stopping Keycloak, restoring matching `pg_dump` dump, and reverting pinned Keycloak digest.

---

## B. PostgreSQL Architecture (Keycloak DB Active / AgentForge App DB Target)

### 1. Current Reality vs. Future Requirement
- **Implemented Today (AgentForge App):** Single-node SQLite WAL (`DATABASE_URL=sqlite:////app/agentforge-storage/agentforge.db`), hardened with `PRAGMA foreign_keys=ON`, immutability triggers, `_cross_process_migration_lock`, and `compute_sqlite_state_digest()` pre-v5 freshness checks. **Horizontal multi-replica scaling (`replicas > 1`) is blocked on SQLite.**
- **Required External Today (Keycloak):** Dedicated PostgreSQL `16.8+` instance for Keycloak.
- **Future Target (AgentForge Multi-Replica App DB):** Dedicated PostgreSQL `16+` engineering sprint implementing `psycopg` v3 async stores, `SELECT ... FOR UPDATE` row locking, and PL/pgSQL audit/vault immutability triggers.

### 2. Required Production PostgreSQL Controls (Applies to Keycloak DB Today & Future App DB)
- **TLS Encryption in Transit:** Require TLS (`sslmode=verify-full` / `scram-sha-256` auth in `pg_hba.conf`); reject plain-text TCP client connections.
- **Least-Privilege Roles:** Separate **`app_runtime` role** (`SELECT/INSERT/UPDATE/DELETE` on application tables, **no** `SUPERUSER`, **no** DDL `CREATE/ALTER/DROP`, **no** `BYPASSRLS`) from **`migration_admin` role** (used strictly during controlled schema maintenance windows, never embedded in runtime app containers). For Keycloak Postgres, dedicate an isolated database/role (`keycloak`) used solely by Keycloak.
- **Connection Pooling & Limits:** Enforce explicit `max_connections` headroom on Postgres and bounded connection pooling (e.g., PgBouncer transaction/session pooling sized to worker count + reserved superuser slots for emergencies) so traffic bursts cannot exhaust DB connections.
- **Encryption at Rest, Backup & PITR:** Volume/KMS disk encryption enabled; continuous WAL archiving (Point-in-Time Recovery) plus coordinated 6-hourly logical `pg_dump -Fc` snapshots stored encrypted off-host with `pg_restore --list` verification.
- **Migration Compatibility:** Pre-upgrade logical/physical snapshot mandatory before any schema change; forward-compatible additive migrations preferred to allow fast application image rollback cleanly.
- **Proposed Recovery Targets (*Design Targets — Not Proven SLAs*):** `RPO <= 5 minutes` (with WAL PITR) / `<= 6 hours` (snapshot-only baseline); `RTO <= 30 minutes`.

---

## C. Application Secrets Architecture (`*_FILE`)

Detailed file-level variable reference lives in [`deploy/secrets/README.md`](../deploy/secrets/README.md) and [`production_deployment_runbook.md`](production_deployment_runbook.md); architectural governance rules follow:

1. **Implemented Secret Loaders (`Settings._load_secret_files()` + `broker.py`):** Exactly seven runtime secret pairs (`SECRET_KEY_FILE`, `API_KEY_FILE`, `GEMINI_API_KEY_FILE`, `OPENAI_API_KEY_FILE`, `GITHUB_TOKEN_FILE`, `EXECUTION_BROKER_AUTH_TOKEN_FILE`, `OIDC_WEB_CLIENT_SECRET_FILE`). Missing, directory, or empty secret files fail startup closed (`ValueError`).
2. **Ownership &Least-Privilege Container Scoping:** Host `/etc/agentforge/secrets/` (`0750 root:10001`), individual files (`0440 root:10001`) mounted `:ro` via [`deploy/secrets/docker-compose.secrets.example.yml`](../deploy/secrets/docker-compose.secrets.example.yml).
   - `EXECUTION_BROKER_AUTH_TOKEN_FILE` mounts ONLY into `agentforge` and `execution-broker`.
   - `GEMINI_API_KEY_FILE`, `OPENAI_API_KEY_FILE`, `GITHUB_TOKEN_FILE`, `OIDC_WEB_CLIENT_SECRET_FILE`, `SECRET_KEY_FILE` mount ONLY into `agentforge` — **never** into `frontend`, `tls-proxy`, `execution-broker`, `docker-proxy`, or sandbox containers.
3. **Provisioning & Auditability:** Provision out-of-band on the host (`install -m 0440 -o root -g 10001`) or inject via KMS/Vault agent (`tmpfs`/read-only CSI). Audit directory permissions, file SHA-256 checksums, and upstream key IDs without ever recording plaintext values.
4. **Rotation & Emergency Revocation:**
   - Generate replacement token (`openssl rand -hex 32`) or new scoped AI/GitHub/OIDC credential upstream.
   - Update host secret file atomically, recreate solely impacted container(s) (`--no-deps`), verify `/api/v1/ready` and provider auth, then **revoke old credential upstream**.
   - On suspected leak, reverse order: **revoke upstream / stop ingress FIRST**, rotate secret & invalidate BFF sessions (`bff_sessions`), then inspect audit chains ([security_operations_runbook.md](security_operations_runbook.md)).
5. **Leakage Prevention Controls:** `SecretStr` in `Settings` (`get_redacted_summary()` -> `"[CONFIGURED]"`), header-only API key transmission (`x-goog-api-key`, `Bearer`), `RedactingLogFilter` + `StructuredJsonFormatter` (`logging_config.py`), `.gitignore` + `.dockerignore` excluding `.env*`, `*.pem`, `*.key`, `backups/`, `*.db`, and CI `bandit`/`pip-audit` checks.
