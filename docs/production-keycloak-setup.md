# AgentForge — External Keycloak 26.x Production Setup

**Status Legend:** Realm Renderer, OIDC Client, BFF & ACL Separation = **Implemented / Locally Validated / Rehearsed in Isolated Staging** | Production External Keycloak Instance = **Pending Operator Provisioning**

---

## 1. Deployment Topology & Security Requirements

`docker-compose.prod.yml` intentionally excludes a local dev `keycloak` service (`start-dev` MUST NEVER run in production). Keycloak `26.1.4+` must be deployed externally or as an independently hardened HTTPS PostgreSQL-backed service reachable on `https://<KEYCLOAK_DOMAIN>`.

- **Keycloak Engine:** Keycloak `26.1.4+` running `start` (production mode, **never** `start-dev`), TLS enabled at edge/Keycloak (`KC_HTTP_ENABLED=false` or behind trusted TLS proxy with `KC_PROXY_HEADERS=xforwarded`), `sslRequired="all"`.
- **Backing Database:** Dedicated PostgreSQL `16.8+` (`keycloak-postgres`) on an internal private network only (port `5432` never public), encrypted/backed up independently with `pg_dump` and persistent storage volume.
- **Port & Network Restrictions:** Never expose Keycloak management/health port `9000` or PostgreSQL port `5432` publicly. Only HTTPS `443` (`https://<KEYCLOAK_DOMAIN>`) should be externally reachable.

---

## 2. Production Realm Rendering (`scripts/render_keycloak_realm.py`)

Generate a clean production realm JSON bound to exact public hostnames without static secrets or wildcards:

```bash
python scripts/render_keycloak_realm.py \
  --public-base-url https://<AGENTFORGE_DOMAIN> \
  --ssl-required all \
  --output /secure/path/agentforge-realm.prod.json
```

**Verified Controls Emitted by [`scripts/render_keycloak_realm.py`](../scripts/render_keycloak_realm.py) + [`deploy/keycloak/agentforge-realm.json`](../deploy/keycloak/agentforge-realm.json):**
- `sslRequired`: `"all"` (blocks plain `http://` redirects/issuers; `scripts/render_keycloak_realm.py` rejects `http://` and `*` wildcards).
- `registrationAllowed=false`, `bruteForceProtected=true`, `revokeRefreshToken=true`, `refreshTokenMaxReuse=0`, `verifyEmail=true`.
- **`agentforge-web` (Confidential BFF Client):**
  - `publicClient=false`
  - `standardFlowEnabled=true`, `implicitFlowEnabled=false`, `directAccessGrantsEnabled=false`, `serviceAccountsEnabled=false`, `fullScopeAllowed=false`
  - `attributes["pkce.code.challenge.method"] = "S256"`
  - `redirectUris = ["https://<AGENTFORGE_DOMAIN>/api/v1/auth/callback"]`
  - `webOrigins = ["https://<AGENTFORGE_DOMAIN>"]`
  - `attributes["post.logout.redirect.uris"] = "https://<AGENTFORGE_DOMAIN>/##https://<AGENTFORGE_DOMAIN>/login"` (`##`-delimited per Keycloak 26 requirement)
  - Protocol mapper injects `aud = "agentforge-api"` into access tokens cleanly.
- **`agentforge-api` (Resource Audience Client):** `bearerOnly=true`, `fullScopeAllowed=false`.
- **Realm Roles:** Only `user` (`defaultRoles`), `requester`, `reviewer`, `approver`, `operator`, `administrator` are exposed via `scopeMappings` (`fullScopeAllowed=false`). Zero static users or passwords are embedded.

---

## 3. AgentForge OIDC & BFF Production Alignment

Verified in [`backend/app/core/config.py`](../backend/app/core/config.py) and [`docker-compose.prod.yml`](../docker-compose.prod.yml):
- `ENVIRONMENT=production`, `OIDC_ENABLED=true`, `OIDC_ALLOW_INSECURE_HTTP=false`, `BFF_COOKIE_SECURE=true`, `BFF_SESSION_ENABLED=true`.
- `API_KEY_AUTH_ENABLED=false` (shared static `X-API-Key` rejected with `401` under OIDC).
- `OIDC_ISSUER_URL=https://<KEYCLOAK_DOMAIN>/realms/agentforge` (must match `iss` claim byte-for-byte).
- `OIDC_DISCOVERY_URL` (optional; defaults to `${OIDC_ISSUER_URL}/.well-known/openid-configuration` — use only if container internal TLS DNS differs from public URL, with valid TLS cert/CA in `SSL_CERT_FILE`).
- `OIDC_AUDIENCE=agentforge-api` (`OIDC_ALLOWED_ALGORITHMS=["RS256","PS256","ES256"]`; `"none"` and HS* fail startup closed).
- `OIDC_WEB_CLIENT_SECRET_FILE=/run/secrets/oidc_web_secret` (validated mandatory non-empty at startup).
- **BFF & CSRF Invariants:** Server-side hashed sessions (`bff_sessions`), `HttpOnly`, `Secure`, `SameSite=Lax` cookies, single-use state/nonce PKCE, strict `X-CSRF-Token` + `Origin` validation on state-changing routes, logout revocation.

---

## 4. Separation of Realm Roles vs. Repository ACLs

Enforced server-side in [`backend/app/approval/authorization.py`](../backend/app/approval/authorization.py) and [`backend/app/api/dependencies.py`](../backend/app/api/dependencies.py):
- Keycloak realm roles map strictly to identity role labels (`KEYCLOAK_ROLE_MAPPING`); arbitrary `groups` claims are ignored.
- Assigning `administrator`, `operator`, or `requester` in Keycloak **never** grants automatic access to any repository.
- Every repository operation requires explicit entries in SQLite `user_repository_permissions`:
  - **Repository `READ` / `TRIAGE`:** Inspect repository metadata/workflows/issues.
  - **Repository `WRITE`:** Required for generation (`POST /api/v1/generation/create`), planning, repairs, and creating approval requests (`auth_provider == "keycloak"` rejects requester role substitution).
  - **Repository `APPROVE`:** Required for human approval decisions (blocked if actor == requester via SoD).
  - **Repository `RELEASE`:** Required for controlled release dry-run/PR creation (global `administrator` without `release` ACL fails closed with `403`).
  - **Repository `ADMIN`:** Distinct from global `ADMIN`; required for repository-scoped governance administration.

---

## 5. Operator Provisioning, Backup, Upgrade & Security Checklist (`Pending`)

1. Provision external PostgreSQL 16.8+ and Keycloak 26.1.4+ with CA-trusted HTTPS certificate on `https://<KEYCLOAK_DOMAIN>`.
2. Protect Keycloak `admin` / bootstrap administrator in `master` realm with strong unique credentials, MFA/OTP (`CONFIGURE_TOTP`), and IP-restricted console access if feasible.
3. Import `/secure/path/agentforge-realm.prod.json`, open Client `agentforge-web` -> Credentials, regenerate the client secret, and place it into `/etc/agentforge/secrets/oidc_web_secret` (never Git/chat).
4. Verify discovery & JWKS reachability from the AgentForge host:
   `curl -fsS https://<KEYCLOAK_DOMAIN>/realms/agentforge/.well-known/openid-configuration`
5. **Backups & Upgrades:** Take coordinated logical `pg_dump` backups of the Keycloak PostgreSQL database alongside AgentForge SQLite backups, export realm config (minus secrets), test upgrades in staging first (Keycloak minor/major version pinning via digest), and verify `/health/ready` on Keycloak after any upgrade.
