# AgentForge — Phase 4 Final Acceptance & OIDC Integration Reference

**Repository:** `swikarb69/AgentForge` (`main` at commit `186f07cbc6b84b5e3bab5550e17d1923b9a8405f`)
**Phase Scope:** Phase 4F (Runtime Keycloak OIDC Cutover), Phase 4G (Authenticated Gemini HTTP & Live Browser E2E Acceptance), and Phase 4H (Security, Governance, Reliability & Quality Gate Acceptance)

---

## 1. Executive Summary

AgentForge's production OIDC/BFF runtime integration, repository-scoped ACL governance, and real Gemini code-generation pipeline have been verified end to end across live Docker containers using an isolated Keycloak 26.1.4 identity provider over TLS (`https://localhost:18445`) and an HTTPS BFF edge proxy (`https://localhost:3443`):

- **Runtime OIDC/BFF Cutover (Phase 4F):** `agentforge-app` runs with `ENVIRONMENT=production`, `OIDC_ENABLED=true`, `BFF_COOKIE_SECURE=true`, `OIDC_ALLOW_INSECURE_HTTP=false`, `AUTO_MERGE_ALLOWED=false`, and `HOST_EXECUTION_FALLBACK_ALLOWED=false`. `ProductionIdentityProvider` discovers OIDC metadata and RS256 JWKS strictly over TLS against `agentforge-keycloak-iso` via a dedicated CA bundle (`SSL_CERT_FILE`).
- **Authenticated HTTP & Real Gemini Generation (Phase 4G):** Least-privilege Keycloak user `iso_requester` (`requester` role only) failed closed with HTTP `403` before ACL provisioning and across unrelated repositories, and succeeded only after `iso_admin` (`administrator` role) explicitly granted repository `write` permission on synthetic workspace `/app/agentforge-workspaces/iso-synth-repo`. Both direct HTTPS API calls (`GEN-EE45262E`, `1242` tokens) and live Chromium Playwright browser sessions (`GEN-FE606EA5`, `802` tokens) completed validated Gemini (`gemini-2.5-flash`) code generation without applying patches or executing untrusted code.
- **Preservation Guarantees:** Persistent volumes (`agentforge-storage`, `agentforge-artifacts`, `agentforge-workspaces`, `keycloak-postgres-data`, `keycloak-postgres-iso-data`), sibling runtime services (`agentforge-frontend`, `agentforge-execution-broker`, `agentforge-docker-proxy`), pre-existing stopped Keycloak development containers, and local Git history remained intact. An online SQLite backup (`172,032` bytes, SHA-256 `ff1bbb992685bb76ac3eb9ee2f5cf5bf124b4c28860ce820b99fee86a7764457`, `PRAGMA integrity_check == "ok"`) was captured prior to cutover.

---

## 2. Runtime Architecture Overview

```text
Browser / API Client
  │ HTTPS (127.0.0.1:3443, X-Forwarded-Proto: https)
  ▼
agentforge-tls-proxy (nginx:1.27-alpine, read_only=true)
  │ HTTP (agentforge-internal network)
  ▼
agentforge-frontend (agentforge-frontend:0.11.0, Nginx non-root SPA + /api/ proxy)
  │ HTTP (agentforge-internal network)
  ▼
agentforge-app (agentforge:0.11.0, FastAPI UID 10001)
  ├──► agentforge-keycloak-iso (https://keycloak-iso:8443 via kc-iso-net + SSL_CERT_FILE)
  ├──► Google Gemini API (gemini-2.5-flash via provider-owned httpx.AsyncClient)
  ├──► SQLite Governance Store (/app/agentforge-storage/agentforge.db)
  └──► agentforge-execution-broker ──► agentforge-docker-proxy (isolated execution plane)
```

---

## 3. Phase 4F–4H Verification Results

### Phase 4F — Main Backend OIDC Cutover
- Recreated only `agentforge-app` (`b0b7b937cde7`, image `agentforge:0.11.0`) using an additive Docker Compose override (`docker-compose.4f-cutover.yml`) wired into the isolated `kc-iso-net` network with read-only CA bundle mount `/etc/ssl/certs/agentforge-kc-ca.pem:ro`.
- Started additive `agentforge-tls-proxy` (`nginx:1.27-alpine`, `read_only=true`, `127.0.0.1:3443->443`) forwarding HTTPS traffic with `X-Forwarded-Proto https` to `agentforge-frontend`.
- Verified `ProductionIdentityProvider` initialization (`idp_configured=true`), strict issuer equality (`https://localhost:18445/realms/agentforge`), internal token/JWKS endpoints (`https://keycloak-iso:8443/...`), and active RS256 JWKS (`2` keys).
- Verified HTTPS endpoints over `127.0.0.1:3443`: `GET /` -> `200`, `GET /api/v1/health` -> `200`, `GET /api/v1/auth/login?next=/approvals` -> `302` with PKCE `S256` challenge, `redirect_uri=https://localhost:3443/api/v1/auth/callback`, and `HttpOnly; Secure; SameSite=lax` state cookie.

### Phase 4G — Authenticated Gemini & Browser E2E Acceptance
- **Identity & Role Mapping:** Provisioned `iso_admin` (`usr_1d184503666992e1e6c861f1`, Keycloak role `administrator` -> AgentForge `admin` + `requester`) and `iso_requester` (`usr_3e543900e7e3956023888575`, Keycloak role `requester` -> AgentForge `requester` only) with `roles_json="[]"` default least privilege and explicit `(issuer, subject)` identity binding.
- **Negative & ACL Boundary Checks:** Verified `401` on unauthenticated calls, `403` when `iso_admin` attempted generation or read access without explicit repo ACL, `403` when `iso_requester` attempted generation before ACL grant or against unrelated repositories, `403` when `iso_requester` attempted admin permission assignment, `403` on mismatched CSRF token, and `403` on untrusted `Origin: https://evil.example`.
- **Authenticated HTTP Generation:** After `iso_admin` granted `write` on `/app/agentforge-workspaces/iso-synth-repo` (`POST /api/v1/auth/users/{actor_id}/permissions`), `iso_requester` executed `POST /api/v1/generation/create` -> HTTP `200` (`GEN-EE45262E`, `provider_type="gemini"`, `status="validated"`, `validation.valid=true`, `2` proposed file changes, `1242` tokens, `1.628s`, `1019`-byte patch). Retrieval via `GET /api/v1/generation/{id}` and `/patch` returned `200`; logout revoked the BFF session (`401`).
- **Live Chromium Playwright Acceptance:** Executed full browser flow against `https://localhost:3443`:
  - Interactive click on `Continue with Keycloak SSO`, PKCE login on `https://localhost:18445`, and redirect to `/dashboard`.
  - Confirmed `document.cookie` exposed `agentforge_csrf` (`true`) while hiding `agentforge_session` (`false`, `HttpOnly`), zero tokens in `localStorage` or `sessionStorage`, zero `pageerror` events, and zero leaked credential/token patterns in `/api/` responses.
  - Analyzed authorized repository `/app/agentforge-workspaces/iso-synth-repo` and confirmed UI denial (`Analysis rejected`) on `/app/agentforge-workspaces/iso-unrelated-repo`.
  - Executed browser-originated HTTPS `POST /api/v1/generation/create` with cookie + `X-CSRF-Token` -> HTTP `200` (`GEN-FE606EA5`, `gemini`, `validated`, `802` tokens).
  - Rendered `/workflows` and `/settings`, completed interactive `Sign out` -> Keycloak RP-initiated logout -> `/login`, and confirmed post-logout `/api/v1/auth/session` returned `401`.

### Phase 4H — Security, Governance & Integrity Audit
- Verified SQLite state inside `agentforge-app`: exactly `2` users (`iso_admin`, `iso_requester`), `1` explicit permission row (`iso_requester` -> `write` on `/app/agentforge-workspaces/iso-synth-repo`), `32` `identity_audit_events` (`11` `auth_succeeded`, `9` `logout`, `12` `permission_denied`), `0` `approval_requests`, `0` `release_executions`, and `0` `workflows`.
- Verified synthetic workspace `/app/agentforge-workspaces/iso-synth-repo` remained untouched (`iso_prime.py`, `tests/test_iso_prime.py` only — no patches applied, no generated code executed).
- Audited container environments and recent `agentforge-app` logs: `GEMINI_API_KEY` and `OIDC_WEB_CLIENT_SECRET` exist solely in `agentforge-app` (`0` occurrences in `agentforge-frontend`, `agentforge-execution-broker`, `agentforge-docker-proxy`, `agentforge-tls-proxy`, and `0` secret/token matches in backend logs).

---

## 4. Authentication, BFF Session Lifecycle & ACL Model

1. **PKCE Authorization Code Flow:** `/api/v1/auth/login` generates cryptographic state, nonce, and PKCE S256 verifier persisted server-side in `oidc_auth_states` plus an `HttpOnly; Secure` state binding cookie.
2. **Callback & Identity Resolution:** `/api/v1/auth/callback` validates single-use state, nonce, authorization code exchange, ID token and access token RS256 signatures/issuer/audience via Keycloak JWKS, maps Keycloak roles through `KEYCLOAK_ROLE_MAPPING`, and resolves users strictly by `(issuer, subject)` (no email auto-linking).
3. **BFF Sessions & CSRF:** Sessions are stored hashed (`session_id_hash`) in `bff_sessions`. Cookies enforce `HttpOnly=true`, `Secure=true`, `SameSite=lax`. State-changing cookie routes enforce both CSRF double-submit header validation (`X-CSRF-Token`) and trusted `Origin`/`Referer` verification.
4. **Least-Privilege Repository ACLs:** Keycloak administrative or operator roles do **not** bypass repository-level authorization. Repository analysis, generation, review, approval, and release each require explicit grants in `user_repository_permissions`.

---

## 5. Active Docker Infrastructure & Preserved State

Active runtime containers validated during Phase 4 acceptance:
- `agentforge-tls-proxy` (`nginx:1.27-alpine`, `127.0.0.1:3443->443`, `read_only=true`)
- `agentforge-app` (`agentforge:0.11.0`, `healthy`)
- `agentforge-frontend` (`agentforge-frontend:0.11.0`, `127.0.0.1:3000->8080`, `healthy`)
- `agentforge-keycloak-iso` (`quay.io/keycloak/keycloak:26.1.4`, `127.0.0.1:18445->8443`, `healthy`)
- `agentforge-kc-postgres-iso` (`postgres:16.8-alpine`, `healthy`)
- `agentforge-execution-broker` (`healthy`, internal only)
- `agentforge-docker-proxy` (`tecnativa/docker-socket-proxy:latest`, internal only)

Preserved untouched resources:
- Persistent volumes: `agentforge-storage`, `agentforge-artifacts`, `agentforge-workspaces`, `keycloak-postgres-data`, `keycloak-postgres-iso-data`, `agentforge-kc-tls_keycloak-postgres-tls-data`, `agentforge-kc-retest_keycloak-postgres-retest-data`.
- Stopped historical test containers left untouched: `agentforge-keycloak-dev`, `agentforge-keycloak-postgres`, `agentforge-kc-tls`, `agentforge-kc-postgres-tls`, `agentforge-kc-retest`, `agentforge-kc-postgres-retest`.

---

## 6. Known Findings, Limitations & Production Blockers

> [!NOTE]
> **Historical Record Banner (Phase 5 Update):** Section 6 documents the exact state observed at Phase 4 close (`186f07c` pre-Phase-5). Items `1` (`post.logout.redirect.uris` `##` delimiter in `deploy/keycloak/agentforge-realm.json`), `3` (eliminating direct `0.0.0.0:8000` port exposure via `127.0.0.1:8000` in `docker-compose.yml` and internal-only routing in `docker-compose.prod.yml`), and `4` (`API_KEY_AUTH_ENABLED=false` default under OIDC) were subsequently remediated in Phase 5 — see [phase-5-production-hardening.md](phase-5-production-hardening.md).

1. **Keycloak `post.logout.redirect.uris` Delimiter & `/login` Path in Template (`deploy/keycloak/agentforge-realm.json`):**
   Live browser E2E caught that `deploy/keycloak/agentforge-realm.json` defines `"post.logout.redirect.uris": "http://localhost:8000/ http://localhost:3000/"` using spaces without `/login`. Keycloak 26 parses `post.logout.redirect.uris` with `##` delimiters and exact path matching, causing RP-initiated logout to `/login` to fail with `Invalid redirect uri` until updated. Fixed at runtime in `agentforge-keycloak-iso` using `##`-delimited exact URIs (`https://localhost:3443/##https://localhost:3443/login`); the checked-in realm template should be updated cleanly in a follow-up configuration commit.
2. **Ephemeral Self-Signed TLS Proxy vs. Production PKI:**
   Phase 4F/4G used a temporary local Nginx TLS terminator (`127.0.0.1:3443`) and private CA (`SSL_CERT_FILE`). While `agentforge-app` strictly verified the CA bundle without disabling TLS, the Playwright Chromium harness used `ignoreHTTPSErrors: true` solely for the localhost self-signed certificate. Production deployment requires CA-signed certificates at ingress and Keycloak.
3. **Backend Direct Host Port Binding (`0.0.0.0:8000`):**
   Base `docker-compose.yml` publishes `agentforge-app` port `8000` directly on `0.0.0.0`. In production, remove direct host publication or bind strictly behind the TLS reverse proxy so clients cannot bypass HTTPS (`Secure` cookies depend on HTTPS ingress).
4. **Coexistence of `API_KEY_AUTH_ENABLED=true`:**
   API key authentication remains active alongside OIDC for service/health compatibility. Disable or scope it per deployment policy once human operators use SSO exclusively.

---

## 7. Rollback Procedure

To revert the backend to its pre-4F runtime configuration without data loss:
1. Recreate `agentforge-app` from base Compose configuration only (`docker compose -f docker-compose.yml -f docker-compose.frontend.yml up -d --no-deps agentforge`) and stop the additive `agentforge-tls-proxy` container.
2. If database state restoration is needed, verify checksum `ff1bbb992685bb76ac3eb9ee2f5cf5bf124b4c28860ce820b99fee86a7764457` on the pre-4F SQLite backup and restore into `agentforge-storage` while `agentforge-app` is stopped.

---

## 8. Reproducible Verification Commands

```powershell
# Backend quality and mock regression suite
$env:AI_PROVIDER='mock'
$env:GENERATION_PROVIDER='mock'
$env:AGENTFORGE_LIVE_INTEGRATION_TESTS='false'
ruff check .
ruff format --check .
mypy backend/app
bandit -r backend/app -q
pytest -p no:langsmith_plugin -q -rs

# Frontend quality, unit tests, build, and Playwright suite
Set-Location frontend
npm run format:check
npm run typecheck
npm run lint
npm test
npm run build
npx playwright test
npm audit --omit=dev
```
