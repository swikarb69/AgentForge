# AgentForge — Production Deployment & Rollback Plan

**Audited Baseline:** `3ab9fafbf6f6cbe6561ce6a9751c62e953afb80d` (`main`)  
**Scope:** End-to-End 20-Stage Production Gate Plan, Mermaid Deployment/Rollback Flow, Reversible App Rollback vs. Stateful DB Restore, and Mandatory Security Invariants.  
**Execution Status:** **NOT EXECUTED** *(Blueprint for gated cutover; zero production provisioning performed.)*

---

```mermaid
flowchart TD
    S1["Stages 1-8: Host, DNS, TLS, Secrets, External PG/KC, Pre-Upgrade Migrations & Backup"] --> G1{"Pre-Flight Valid? (config -q, nginx -t, db backup ok)"}
    G1 -- No --> Abort["Hold Deployment — Zero Public Exposure"]
    G1 -- Yes --> S2["Stages 9-10: Pull/Build Pinned Digests & Start Stack (AGENTFORGE_HTTPS_BIND=0.0.0.0:443)"]
    S2 --> S3["Stages 11-18: OIDC, Repo ACL, SoD, Release dry_run, Broker/Sandbox, Rate Limit, Integrity & Monitoring Gates"]
    S3 --> G2{"All Security & Operational Gates Pass?"}
    G2 -- Yes --> Live["Stage 19-20: Restore Drill + Final Exposure Sign-Off"]
    G2 -- No --> AppOrDB{"Schema Changed or Data Written?"}
    AppOrDB -- No --> AppRB["Reversible App Rollback: Revert Image Digests + Recreate Containers (Keep Volumes)"]
    AppOrDB -- Yes --> FullRB["Stateful Rollback: Backup Current -> Stop Writers -> Restore Matching Artifacts + DB Backup + Keycloak PG -> Revert Images"]
```

---

## 1. Ordered 20-Stage Deployment & Acceptance Procedure

Execute strictly in sequence with operator sign-off between tiers (never use `docker compose down -v`):

1. **Host Preparation:** Harden LTS Linux (`Ubuntu 24.04` / `Debian 12`), NTP active, `unattended-upgrades`, Ed25519 SSH (`PermitRootLogin no`), `docker-ce` + `daemon.json` log limits (`20m` x `5`).
2. **Network & DNS Readiness:** Configure `ufw`/Cloud SG (`443/tcp` open, `8000`/`8001`/`2375`/`5432`/`9000` blocked), publish `<AGENTFORGE_DOMAIN>` `A`/`AAAA`/`CAA` and `<KEYCLOAK_DOMAIN>` DNS; confirm internal `agentforge-egress` DNS resolution.
3. **TLS Readiness:** Issue trusted CA cert (`tls.crt` `0644 root:101`, `tls.key` `0640 root:101` under `/etc/agentforge/tls/`), configure deploy hook recreating `tls-proxy`, run non-root UID `101` `nginx -t` with `--tmpfs /run:uid=101,gid=101 --tmpfs /var/cache/nginx:uid=101,gid=101`.
4. **Secret Provisioning:** Populate `/etc/agentforge/secrets/` (`0750` dir, `0440 root:10001` files): `broker_auth_token`, `oidc_web_secret`, `gemini_api_key`, optional `github_token`. Verify non-empty regular files (`*_FILE` mounts).
5. **PostgreSQL Readiness (Keycloak External DB Today):** Confirm external PostgreSQL `16.8+` (`sslmode=verify-full`, least-privilege role, automated backups/WAL PITR enabled, pre-change `pg_dump -Fc` snapshot).
6. **Keycloak Readiness:** Start hardened Keycloak `26.1.4+` (`start` prod mode, `sslRequired="all"`), render realm cleanly with `scripts/render_keycloak_realm.py` (`--ssl-required all`), import realm, secure bootstrap admin with TOTP MFA, verify `/.well-known/openid-configuration`.
7. **Database Migration Review:** Verify `schema_migrations` (`v1`–`v5`) and `identity_schema_migrations` (`v1`–`v2`). For upgrades from pre-v5 disk DBs, confirm `_cross_process_migration_lock` + `_ensure_v5_pre_upgrade_backup` succeed cleanly.
8. **Backup Verification:** Take explicit baseline online snapshot (`scripts/db_backup.py`), synchronized `agentforge-artifacts` snapshot, and Keycloak `pg_dump -Fc`, encrypt off-host, verify `integrity_check == "ok"`.
9. **Container Image Verification:** Build `agentforge-sandbox:latest`, `agentforge:0.11.0`, `agentforge-broker:0.11.0`, `agentforge-frontend:0.11.0`, confirm upstream digests (`docker-proxy`, `nginx`, `python`, `node`, `postgres`, `keycloak`), verify zero `docker` binary in `agentforge:0.11.0`, validate `docker compose -f docker-compose.prod.yml -f /etc/agentforge/docker-compose.secrets.yml config -q` and `settings.validate_configuration() == []`.
10. **Application Startup:** Start `docker-compose.prod.yml` + secrets overlay (`AGENTFORGE_HTTPS_BIND=0.0.0.0`, `AGENTFORGE_HTTPS_PORT=443`); confirm all 5 containers `Up (healthy)`, `/healthz` `200`, `/api/v1/ready` `200`, unauthenticated `/api/v1/metrics` `401`.
11. **OIDC Authentication Gate:** Verify trusted-CA browser login without `ignoreHTTPSErrors`, PKCE `S256` flow, `HttpOnly`/`Secure`/`SameSite=Lax` cookies, zero WebStorage tokens, CSRF + `Origin` enforcement, and logout revocation (`401`).
12. **Repository ACL Gate:** Verify cross-tenant isolation (`403`), non-ACL `requester` write block (`403`), and Keycloak `administrator` without repo ACL block (`403` on release/read/write).
13. **Approval & Release Governance Gate:** Verify SoD blocks requester self-approval (`403`), peer approval succeeds (`200`), positive authorized `dry_run=true` release returns `201` with `is_merged=false`, and `GET .../audit/verify` passes (`is_valid == true`).
14. **Broker Authentication Gate:** Confirm `/api/v1/ready` reports `docker_sandbox` (`"broker"`) `"ok"` and broker fails closed on invalid/missing bearer tokens (`401`/`403`).
15. **Sandbox Isolation Gate:** Verify verification run inside sandbox enforces `--network none`, `--read-only`, `--cap-drop ALL`, clean protected-path exclusion, and `HOST_EXECUTION_FALLBACK_ALLOWED=false`.
16. **Rate-Limit Verification Gate:** Confirm edge `limit_req_zone` and FastAPI actor/IP limiters return `429` with `Retry-After` on synthetic burst against test endpoint while honoring exact `172.30.10.250/32` forwarding.
17. **Artifact Integrity Gate:** Run `LifecycleReconciler.reconcile(dry_run=True)` and verify **zero unexpected `INTEGRITY_VIOLATION`** events.
18. **Monitoring Verification Gate:** Confirm structured JSON logs (`LOG_FORMAT=json`) redact keys/cookies, external uptime/TLS/disk/backup alerts trigger in test, and off-host log shipping is receiving events.
19. **Backup & Restoration Drill Gate:** Execute non-production isolated restore test in `/tmp/drill/` using `scripts/db_restore.py` + artifact sync without touching live DB.
20. **Final Exposure Authorization:** Engineering, Security, and Release Owners sign cutover log authorizing live traffic.

---

## 2. Rollback Procedures (App Rollback vs. Stateful DB Restore)

> [!CAUTION]
> **Reversible Application Rollback != Database Rollback:** Rolling back an application container image digest is fast and reversible **only** if no incompatible schema or state changes occurred. Rolling back stateful writes requires stopping writers cleanly and restoring **coordinated** snapshots across `agentforge.db` + `agentforge-artifacts` + (when identity changed) Keycloak PostgreSQL. Never run `docker compose down -v`.

1. **Application Release Rollback (No Incompatible Schema Drift):**
   - Pin `docker-compose.prod.yml` (or override) back to the previously recorded immutable image digests (`sha256:...`), verify `config -q`, recreate containers cleanly (`up -d --no-deps`), and verify `/api/v1/ready` (`200`), OIDC login, and `audit/verify`.
2. **Database Migration / Stateful Corruption Rollback:**
   - Capture emergency snapshot first (`scripts/db_backup.py`).
   - Stop `tls-proxy` and `agentforge` (`docker compose -f docker-compose.prod.yml stop tls-proxy agentforge`).
   - Restore synchronized `agentforge-artifacts` archive + verified `.pre-v5.*.bak` / pre-cutover DB via `scripts/db_restore.py`, revert `agentforge` image digest if rolling back application code across schema boundaries, restart stack, and verify `audit/verify` + `LifecycleReconciler(dry_run=True)`.
3. **Keycloak Configuration Rollback:**
   - Stop `tls-proxy` (halt logins), restore pre-change Keycloak PostgreSQL dump (`pg_restore`) + known-good rendered realm JSON / client secret file, verify discovery & test user SSO before resuming ingress.
4. **TLS Configuration Rollback:**
   - Keep HSTS enforced (never fall back to plain HTTP in production); restore prior valid `tls.crt`/`tls.key` pair and Nginx config, validate UID `101` `nginx -t` with tmpfs mounts, and run `up -d --force-recreate --no-deps tls-proxy`.
5. **Infrastructure Failure (Host Loss):**
   - Follow cold rebuild sequence in [production_backup_and_disaster_recovery.md](production_backup_and_disaster_recovery.md) Section 4: provision replacement LTS host -> restore secrets/TLS -> restore external Postgres -> restore `agentforge-artifacts` -> restore `agentforge.db` -> verify DNS & all smoke gates before opening public traffic.

---

## 3. Preserved Non-Negotiable Security Invariants

`AUTO_MERGE_ALLOWED=false` | `HOST_EXECUTION_FALLBACK_ALLOWED=false` | Mandatory human approval | Mandatory broker bearer auth | Server-side repo ACLs (`ADMIN` never bypasses) | Zero implicit vault/release bypass | Separation of duties | Zero Gemini creds in browser/broker/sandbox/prompts/logs/Git | Strict `(issuer, subject)` mapping (no email linking) | Authorization before protected resource access | `HttpOnly` + `Secure` + `SameSite=Lax` BFF cookies | CSRF + `Origin` checks | `tls-proxy` sole public application ingress.
