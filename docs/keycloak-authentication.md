# AgentForge Keycloak OIDC Authentication & Identity Governance

## 1. Status Matrix (Honest Verification Scope)

| Component | Status | Verification Scope |
| --- | --- | --- |
| `ProductionIdentityProvider` JWT + JWKS verification | **Implemented & Tested Locally** | Unit + API integration tests with deterministic RSA keys & mocked OIDC discovery/JWKS |
| `(issuer, subject)` SQLite identity mapping & migrations | **Implemented & Tested Locally** | Unit tests for forward/rollback migrations, account linking, disablement, legacy preservation |
| Least-privilege role mapping & invariant enforcement | **Implemented & Tested Locally** | Unit & API tests verifying no privilege escalation, no admin release bypass, separation of duties |
| FastAPI BFF OIDC endpoints (`/api/v1/auth/*`) | **Implemented & Tested Locally** | PKCE S256, Login CSRF state cookie binding, HttpOnly cookies, CSRF header/origin checks, open-redirect blocking |
| Keycloak realm config (`deploy/keycloak/agentforge-realm.json`) | **Verified Locally (Keycloak 26.1.4)** | Realm import verified against live Keycloak `26.1.4`; ID & access tokens emit `sub`, `aud=agentforge-api`, and explicit `realm_access.roles` (`basic` scope + `scopeMappings`, `fullScopeAllowed=false`, `sslRequired="external"`). Production realm provisioning remains outstanding |
| Live local Keycloak `26.1.4` runtime (`docker-compose.keycloak.yml` + local HTTPS test harness) | **Verified Locally (Isolated Test Scope)** | Live HTTPS integration verified PKCE `S256` login/callback, BFF session lifecycle (creation, persistence, logout, external-identity unlink revocation), negative JWT/auth rejections, repository ACL boundaries, and JWKS cache outage/recovery. Limitation: enabling TLS directly on Keycloak switches management port `9000` to HTTPS, so the plain-HTTP `/dev/tcp/127.0.0.1/9000` Compose healthcheck requires reverse-proxy TLS termination or an HTTPS probe |
| React / Vite frontend (`agentforge-web` UI) | **Implemented & Verified Against Contract** | Full React 19 + TypeScript BFF SPA in `frontend/` (`credentials: 'include'`, `X-CSRF-Token`, zero web-storage tokens). TypeScript, ESLint, Vitest+MSW, Vite build, and Playwright Chromium verified against backend contracts; live Keycloak browser login requires running Keycloak + HTTPS/localhost dev stack |
| Keycloak SMTP / Live Password Reset / Live MFA | **Not Tested Live** | Configured in realm JSON policy only; requires live Keycloak + SMTP configuration before claiming operational delivery |

---

## 2. Selected Authentication Architecture

AgentForge uses a **Backend-for-Frontend (BFF) OIDC session pattern** combined with **OIDC Bearer JWT resource-server verification**:

1. **Keycloak authenticates users; AgentForge authorizes every action.**
   - Keycloak issues short-lived signed OIDC ID tokens and JWT access tokens (`aud: agentforge-api`).
   - AgentForge independently validates every token/session and enforces `AuthorizationEngine`, repository-level ACLs (`user_repository_permissions`), separation of duties, patch-hash approval bindings, vault digest checks, and broker controls.
2. **Backend-for-Frontend (BFF) for browser sessions (`/api/v1/auth/*`):**
   - Browser clients never receive or persist access tokens or refresh tokens in `localStorage` or `sessionStorage`.
   - Server-side OIDC Authorization Code Flow with **PKCE `S256`**, `state`, `nonce`, and an `HttpOnly` state-binding cookie prevents authorization-code interception and Login CSRF.
   - Authenticated sessions are stored server-side in SQLite (`bff_sessions`, hashed session cookie identifier) and bound to `HttpOnly`, `SameSite=Lax`, `Secure` (production) cookies plus double-submit `X-CSRF-Token` + strict `Origin` checks on unsafe HTTP methods.
3. **API Bearer JWT path for service/CLI callers (`Authorization: Bearer <jwt>`):**
   - `ProductionIdentityProvider` verifies RS256/PS256/ES256 JWT access tokens via `PyJWT` + cached Keycloak JWKS.
   - ID tokens (`typ: ID`, `id+jwt`, `nonce`, `at_hash`) are explicitly rejected when presented as API access tokens.

*(Note: The React + Vite BFF frontend in `frontend/` authenticates via `/api/v1/auth/login` -> `/api/v1/auth/callback` on a single origin via Vite dev proxy in development or Nginx reverse proxy `deploy/nginx/agentforge.conf` in deployment, using `credentials: "include"` and `X-CSRF-Token`, with zero browser token storage.)*

---

## 3. OIDC Flow & JWT Validation

### PKCE Authorization Code Flow
1. `GET /api/v1/auth/login?next=/approvals` validates `next` strictly as a safe relative path (rejecting external URLs, `//`, `\`, `@`, and `..` traversal).
2. Backend generates cryptographic `state`, `nonce`, PKCE `code_verifier`, `S256` `code_challenge`, and a `client_binding_secret` stored as an `HttpOnly` cookie and SHA-256 hash in `oidc_auth_states`.
3. `GET /api/v1/auth/callback` validates `client_binding_secret`, consumes `oidc_auth_states` atomically (single-use, TTL-bounded), exchanges `code` + `code_verifier` (+ `OIDC_WEB_CLIENT_SECRET` server-side) at Keycloak's `token_endpoint`, validates both ID token (`nonce`, `aud == agentforge-web`) and access token (`aud == agentforge-api`), creates a hashed server-side `bff_sessions` row, and sets `agentforge_session` (`HttpOnly`) + `agentforge_csrf`.
4. `POST /api/v1/auth/logout` enforces `X-CSRF-Token` + `Origin`, deletes the server-side session, clears cookies, records an immutable `logout` audit event, and returns a validated `end_session_endpoint` URL when available.

### Access Token Verification (`KeycloakOidcClient`)
Every access token undergoes strict validation via `PyJWT`:
- **Algorithm allowlist:** Only asymmetric `RS256`, `PS256`, `ES256` (configurable via `OIDC_ALLOWED_ALGORITHMS`). Rejects `alg=none` and symmetric `HS*` algorithms.
- **JWKS lookup & rotation:** Requires header `kid`, looks up signing key from bounded in-memory JWKS cache (`OIDC_JWKS_CACHE_TTL_SECONDS`, default `300s`). Unknown `kid` triggers single-flight refresh subject to `OIDC_JWKS_REFRESH_MIN_INTERVAL_SECONDS` (default `15s`) to prevent refresh-flood DoS.
- **Claims:** Verifies cryptographic signature, exact `iss`, API `aud` (`agentforge-api`), `exp`, `nbf`, `iat` (rejecting far-future timestamps), non-empty `sub`, authorized party (`azp` / `client_id` in `OIDC_ALLOWED_AZP`), `email_verified=true` (when `OIDC_REQUIRE_EMAIL_VERIFIED=true`), and rejects ID tokens (`typ: ID`, `nonce`, `at_hash`).
- **Fail closed:** Discovery/JWKS outages emit an `idp_outage` audit event and raise `IdentityVerificationError` (mapped to HTTP `401` on protected endpoints without leaking token-validation details).

---

## 4. Identity Mapping & Database Migrations

`SqliteIdentityStore` (`backend/app/approval/identity_store.py`) manages versioned migrations in `identity_schema_migrations`:
- **v1 (`identity_mapping_core_v1`):** `users`, `external_identities`, `user_repository_permissions`.
- **v2 (`identity_sessions_and_audit_v2`):** account disablement columns on `users`, append-only `identity_audit_events` (with SQLite `BEFORE UPDATE`/`BEFORE DELETE` immutability triggers), `oidc_auth_states`, `bff_sessions`.

### Identity Rules
- **Unique external key:** Partial unique index `uq_active_external_identity` on `(issuer, subject)` where `is_active = 1`.
- **Cross-issuer isolation:** `(issuer_A, sub_1)` and `(issuer_B, sub_1)` resolve to distinct internal `actor_id`s.
- **Email never merges accounts:** `email` is non-unique mutable profile metadata; matching emails across issuers or legacy accounts never merge identities.
- **Legacy preservation:** Existing internal IDs (`actor_id` text values referenced in `approval_requests`, `approval_audit_events`, `artifact_vault`, `release_executions`, and `workflows`) remain unchanged.
- **Authorized linking:** `POST /api/v1/auth/identities/link` requires an authenticated `ADMIN` actor, `email_verified=true`, an active (non-disabled) target user, and rejects duplicate active `(issuer, subject)` bindings.

---

## 5. Role & Authorization Mapping

Keycloak `realm_access.roles` are mapped conservatively:

| Keycloak Role | AgentForge `ApprovalRole` | Automatic Repo ACLs? | Automatic Release Authority? |
| --- | --- | --- | --- |
| `user`, `requester` | `REQUESTER` | None | No |
| `reviewer` | `REVIEWER` | None | No |
| `approver` | `APPROVER` | None | No |
| `operator`, `release_operator` | `RELEASE_OPERATOR` | None | No (must also hold explicit repo `release` ACL) |
| `administrator`, `admin` | `ADMIN` | **None** (`keycloak` identities cannot bypass repo ACLs) | **No** (no automatic administrator release authority) |
| Any unknown role or `groups` claim | Ignored | None | No |

### Preserved Non-Negotiable Security Invariants
- `AUTO_MERGE_ALLOWED=false` and `HOST_EXECUTION_FALLBACK_ALLOWED=false`
- Mandatory execution broker bearer authentication
- Mandatory human approval before release and strict separation of duties
- Exact UTF-8 SHA-256 patch binding and vault digest verification
- Repository isolation (`SqliteArtifactVault` + `AuthorizationEngine`) and durable release leases
- Missing/invalid OIDC configuration in production fails closed (`ProductionIdentityProvider` refuses every request)

---

## 6. Realm & Client Configuration (`deploy/keycloak/agentforge-realm.json`)

- **Realm:** `agentforge`
- **Clients:**
  - `agentforge-web`: Confidential client, Authorization Code Flow enabled, **PKCE `S256` enforced**, Implicit Flow disabled, Direct Access Grants (password grant) disabled, `defaultClientScopes` includes `basic` (providing Keycloak 26's required `sub` mapper), `profile`, `email`, and `roles`, `fullScopeAllowed=false` with explicit least-privilege `scopeMappings` restricted to `user`, `requester`, `reviewer`, `approver`, `operator`, and `administrator`, plus `oidc-audience-mapper` adding `agentforge-api` to access tokens only.
  - `agentforge-api`: Bearer-only resource server target (`standardFlowEnabled=false`, `implicitFlowEnabled=false`, `directAccessGrantsEnabled=false`).

### Local HTTP vs. Production TLS Cookie Policy (`sslRequired`)
- `deploy/keycloak/agentforge-realm.json` keeps `"sslRequired": "external"` so imported production realms enforce HTTPS strictly.
- Under local HTTP (`start-dev --http-enabled=true`), Keycloak 26.1.4 marks its auth-session cookies (`AUTH_SESSION_ID`, `KC_AUTH_SESSION_HASH`, `KC_RESTART`) as `Secure` and `SameSite=None` (even if `sslRequired=NONE` is toggled at runtime). Modern Chromium/Firefox browsers allow `http://localhost` as a trustworthy origin, whereas strict HTTP clients (e.g., `httpx`, `curl`) drop `Secure` cookies over `http://` (`cookie_not_found`).
- **Required approach for full non-browser / strict HTTP TLS parity:** Terminate local HTTPS in front of Keycloak (or enable Keycloak HTTPS with a locally trusted development certificate) so `https://localhost` preserves `Secure` cookies without weakening `sslRequired: "external"` or `BFF_COOKIE_SECURE=true`. Never enable `OIDC_ALLOW_INSECURE_HTTP=true` or `BFF_COOKIE_SECURE=false` in production.
- **Account Lifecycle Policies Configured in Realm JSON:**
  - Mandatory email verification (`verifyEmail=true`)
  - Brute-force protection (`failureFactor=5`, progressive wait)
  - Strong password policy (`length(12)`, complexity, history)
  - TOTP MFA required action (`HmacSHA256`, 6 digits, 30s)
  - Short access token lifespan (`300s`), rotating single-use refresh tokens (`refreshTokenMaxReuse=0`), idle/max SSO session timeouts (`1800s` / `28800s`)

---

## 7. Local Development Setup

`docker-compose.keycloak.yml` is strictly for **local development** (`start-dev --import-realm`, HTTP enabled on `127.0.0.1:8080`).

Required local `.env` variables (never commit real secrets):
```text
KC_DB_USER=keycloak
KC_DB_PASSWORD=<local-dev-db-password>
KEYCLOAK_ADMIN=<local-dev-admin>
KEYCLOAK_ADMIN_PASSWORD=<local-dev-admin-password>
OIDC_WEB_CLIENT_SECRET=<copied-from-local-keycloak-web-client-credentials>
```

Start locally (when Docker daemon is running):
```powershell
docker compose -f docker-compose.yml -f docker-compose.keycloak.yml up -d
```

- **Healthcheck limitation with direct Keycloak TLS:** `docker-compose.keycloak.yml` runs Keycloak on HTTP (`--http-enabled=true`) and probes `http://127.0.0.1:9000/health/ready` via `/dev/tcp`. If direct Keycloak TLS (`KC_HTTPS_CERTIFICATE_FILE`) is enabled for strict non-browser testing, management port `9000` also speaks HTTPS and reports `unhealthy` under the plain-HTTP probe unless TLS is terminated by a reverse proxy or the healthcheck is updated for HTTPS.

Create local dev users through Keycloak Admin Console or `kcadm.sh` after startup — no hardcoded user passwords exist in `deploy/keycloak/agentforge-realm.json`.

---

## 8. Production Deployment Requirements

**NEVER run Keycloak `start-dev` or `OIDC_ALLOW_INSECURE_HTTP=true` in production.**

Production deployments MUST provide:
1. **TLS/HTTPS everywhere & trusted public URL:** Reverse proxy or ingress terminating TLS with valid certificates; `APP_PUBLIC_BASE_URL=https://app.example.com`, `OIDC_ISSUER_URL=https://...`, `OIDC_ALLOW_INSECURE_HTTP=false`, `BFF_COOKIE_SECURE=true`. AgentForge rejects `http://` OIDC issuers/URLs, missing `APP_PUBLIC_BASE_URL`, and insecure cookies when `ENVIRONMENT=production`, and never derives production callback/logout/origin URLs from incoming `Host` headers. Configure exact `redirectUris` and `post.logout.redirect.uris` (no wildcards) in the production Keycloak client.
2. **Fixed hostname:** Canonical external Keycloak hostname configured via `KC_HOSTNAME`.
3. **Production build & optimized start:** Custom/optimized Keycloak build with `kc.sh start --optimized`, external managed PostgreSQL with automated backups and point-in-time recovery.
4. **SMTP & MFA:** Configure verified SMTP credentials in Keycloak realm settings (never in Git) before enabling live password-reset or email-verification emails.
5. **Client Secret:** Generate and rotate a strong confidential client secret for `agentforge-web` stored in a secret manager and injected via `OIDC_WEB_CLIENT_SECRET`.
6. **Health Monitoring:** Monitor `/api/v1/health`, `/api/v1/ready`, and Keycloak `/health/ready`, plus `idp_outage` and `token_rejected` audit events in `identity_audit_events`.

---

## 9. Environment Variables Reference

| Variable | Default | Production Requirement |
| --- | --- | --- |
| `OIDC_ENABLED` | `false` | Set `true` to enable Keycloak OIDC authentication |
| `OIDC_ISSUER_URL` | `None` | Mandatory `https://.../realms/agentforge` |
| `OIDC_DISCOVERY_URL` | `None` | Optional internal discovery URL (issuer in JSON must still match `OIDC_ISSUER_URL`) |
| `OIDC_JWKS_URI` | `None` | Optional explicit JWKS URI override |
| `OIDC_AUDIENCE` | `agentforge-api` | Must match `agentforge-api` audience mapper |
| `OIDC_WEB_CLIENT_ID` | `agentforge-web` | BFF OIDC client ID |
| `OIDC_WEB_CLIENT_SECRET` | `None` | Confidential client secret (`SecretStr`) |
| `OIDC_WEB_CLIENT_SECRET_FILE` | `None` | Preferred read-only secret file path (`/run/secrets/oidc_web_secret`) |
| `OIDC_ALLOWED_ALGORITHMS` | `["RS256","PS256","ES256"]` | Asymmetric algorithms only |
| `OIDC_ALLOWED_AZP` | `["agentforge-web","agentforge-api"]` | Authorized client IDs |
| `OIDC_JWKS_CACHE_TTL_SECONDS` | `300` | `>= 30` seconds |
| `OIDC_JWKS_REFRESH_MIN_INTERVAL_SECONDS` | `15` | Rate-limits unknown-`kid` refreshes |
| `OIDC_HTTP_TIMEOUT_SECONDS` | `5.0` | Bounded timeout (`> 0`) |
| `OIDC_CLOCK_SKEW_SECONDS` | `30` | Allowed JWT timestamp skew |
| `OIDC_REQUIRE_EMAIL_VERIFIED` | `true` | Keep `true` |
| `OIDC_ALLOW_INSECURE_HTTP` | `false` | Must remain `false` in production |
| `OIDC_AUTO_PROVISION_USERS` | `true` | Creates isolated zero-privilege user; set `false` for strict pre-enrollment |
| `APP_PUBLIC_BASE_URL` | `None` | Mandatory canonical `https://...` base URL in production (no trailing path/credentials) |
| `OIDC_REDIRECT_URI` | `None` | Optional explicit `https://.../api/v1/auth/callback` override |
| `BFF_SESSION_ENABLED` | `true` | Server-side SQLite BFF session lifecycle |
| `BFF_COOKIE_SECURE` | `true` | Must remain `true` in production |
| `BFF_COOKIE_NAME` | `agentforge_session` | `HttpOnly` session cookie |
| `BFF_CSRF_COOKIE_NAME` | `agentforge_csrf` | Double-submit CSRF cookie |
| `BFF_STATE_COOKIE_NAME` | `agentforge_oidc_state` | PKCE login-CSRF binding cookie |
| `BFF_SESSION_TTL_SECONDS` | `28800` | Server session lifetime (8h default) |
| `BFF_DEFAULT_REDIRECT_PATH` | `/` | Post-login fallback relative path |

---

## 10. Threat Model, Troubleshooting & Rollback

### Threat Model Highlights
- **Token substitution / ID-token replay:** Blocked by requiring API `aud=agentforge-api`, checking `typ`, and rejecting `nonce`/`at_hash`/`c_hash` in API access tokens.
- **Algorithm confusion (`alg=none` / `HS256`):** Rejected prior to signature verification via strict asymmetric allowlist.
- **Account takeover via email change or matching email:** Blocked by keying strictly on `(issuer, subject)` and requiring explicit ADMIN authorization + verified email + non-duplicate checks on `link_external_identity`.
- **Login CSRF / Open Redirect / CSRF:** Blocked via state-binding `HttpOnly` cookie, relative path allowlist validation, `SameSite=Lax`, and `X-CSRF-Token` + `Origin` checks.
- **Privilege escalation via Keycloak roles/groups:** Ignored unknown roles and `groups`; Keycloak `administrator` has zero implicit repository ACLs and zero automatic release authority.

### Troubleshooting
- **HTTP 401 on protected routes:** Verify `OIDC_ENABLED=true`, exact `iss` match, `aud` includes `agentforge-api` (via audience mapper on `agentforge-web`), `email_verified=true`, and account is not disabled in SQLite `users`.
- **OIDC discovery issuer mismatch:** When calling Keycloak over an internal Docker hostname (`http://keycloak:8080/...`) while frontend users hit `http://localhost:8080/...`, ensure Keycloak `KC_HOSTNAME` matches `OIDC_ISSUER_URL`.

### Rollback Strategy
- Set `OIDC_ENABLED=false` to return `ProductionIdentityProvider` to explicit fail-closed stub mode (existing `users`, `external_identities`, and `approval_requests` rows remain intact).
- Schema rollback (non-production maintenance only): `SqliteIdentityStore.migrate_to(1)` or `migrate_to(0)` cleanly reverses identity schema migrations (`identity_schema_migrations`) without touching `approval_requests`, `artifact_vault`, or `approval_audit_events`.

---

## 11. Outstanding Production Prerequisites
1. Provision production Keycloak 26.x cluster behind HTTPS with external PostgreSQL and backups.
2. Configure production SMTP relay in Keycloak for email verification and password reset, then run live tests.
3. Configure production TLS reverse proxy (`deploy/nginx/agentforge-tls.conf.template` via `docker-compose.prod.yml`) with `APP_PUBLIC_BASE_URL=https://<your-domain>`, `OIDC_ALLOW_INSECURE_HTTP=false`, `BFF_COOKIE_SECURE=true`, and `RATE_LIMIT_TRUSTED_PROXIES=["172.30.10.250/32"]`.
4. Provision and verify the production Keycloak/PostgreSQL cluster, production SMTP delivery, bootstrap admin + recovery procedure ([production_deployment_runbook.md](production_deployment_runbook.md) Section D), and end-to-end browser SSO login against production Keycloak.
