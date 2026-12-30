# Phase 5.17B.0 — Controlled 18-Step Production Deployment Sequence

- **Audited Baseline:** `main` at `37903b48a46f02511ce07149ba1a95cc98dd394d`
- **Execution Policy:** **NO STEP MAY BE EXECUTED WITHOUT EXPLICIT AUTHORIZATION.** Execute strictly sequentially with operator verification gates before public exposure.

---

```mermaid
flowchart TD
    P1["Steps 1-2: Host Provisioning + Firewall & Network Isolation"] --> P2["Steps 3-7: External Postgres, Keycloak 26.x, PG Backup, Realm & SMTP"]
    P2 --> P3["Steps 8-9: Host Secret Files (0440 root:10001) + Public DNS & CA TLS"]
    P3 --> GatePre{"Pre-Launch Gate: config -q == 0, nginx -t ok, DB baseline verified?"}
    GatePre -- No --> Hold["HOLD — Fix Prerequisites (Zero Exposure)"]
    GatePre -- Yes --> P4["Steps 10-14: Deploy Prod Stack, Init/Verify SQLite, Verify Auth, Broker & Governance"]
    P4 --> P5["Steps 15-17: Coordinated Backup/Restore Drill, External Monitoring & Security Acceptance"]
    P5 --> GateGo{"All 18 Security & Recovery Acceptance Criteria PASS?"}
    GateGo -- No --> Stop["ABORT CUTOVER — Keep Public Ingress Closed & Rollback Safely"]
    GateGo -- Yes --> Cut["Step 18: Formal Cutover Sign-Off & Live Public Exposure"]
```

---

## Ordered Deployment Plan (`18` Steps)

| Step | Stage Name | Prerequisites | Controlled Action (Operator) | Blocking Gate Before Next Step |
|---|---|---|---|---|
| **1** | **Host preparation** | Approved cloud/VM account (`BLK-CRIT-01`) | Provision LTS Linux (`Ubuntu 24.04` / `Debian 12`, `>=4 vCPU / 8–16 GB RAM / 80+ GB NVMe`, disk encryption), enable NTP, `unattended-upgrades`, Ed25519 SSH, install Docker CE `24+` with `/etc/docker/daemon.json` log limits (`20m` × `5`, `live-restore: true`). | `docker info`, `timedatectl`, `sshd -T` verified cleanly. |
| **2** | **Firewall & network isolation** | Step 1 (`BLK-CRIT-02`, `BLK-HIGH-05`) | Configure `ufw` / Cloud SG allowing `443/tcp` globally, restricted `22/tcp` from `<ADMIN_TRUSTED_CIDR>`, optional temporary `80/tcp` if HTTP-01 ACME needed; deny `8000`, `8001`, `2375`, `5432`, `9000` publicly. Resolve direct vs upstream LB `real_ip` config. | External port probe confirms internal ports unreachable. |
| **3** | **External PostgreSQL preparation** | Steps 1–2 (`BLK-CRIT-04`) | Provision private/managed PostgreSQL `16.8+` (`sslmode=verify-full`, `scram-sha-256`), create least-privilege `keycloak` DB role, enable encrypted WAL PITR + pre-change `pg_dump -Fc`. | `pg_isready` + TLS verified; initial dump checksummed. |
| **4** | **Keycloak installation** | Steps 2–3 (`BLK-CRIT-04`) | Deploy external Keycloak `26.1.4+` in `start` / `--optimized` production mode over HTTPS (`https://<KEYCLOAK_DOMAIN>`), keeping port `9000` private-only; enable TOTP MFA on bootstrap admin account. | `/health/ready` `200` on private mgmt port + HTTPS discovery reachable. |
| **5** | **Keycloak database configuration** | Steps 3–4 | Confirm Keycloak schema tables populated cleanly in `kc_db` (`sslmode=verify-full`), capture clean post-init `pg_dump -Fc`. | `pg_restore --list` clean. |
| **6** | **Realm & OIDC client configuration** | Steps 4–5 | Render production realm via `scripts/render_keycloak_realm.py --public-base-url https://<AGENTFORGE_DOMAIN> --ssl-required all`, import into Keycloak, confirm `publicClient=false`, PKCE `S256`, `fullScopeAllowed=false`, and issue confidential client secret out-of-band. | `/.well-known/openid-configuration` & redacted client check pass. |
| **7** | **SMTP verification** | Steps 4, 6 (`BLK-HIGH-04`) | Configure authenticated SMTP relay inside Keycloak `agentforge` realm (required by `verifyEmail=true`). | Test verification email delivered cleanly. |
| **8** | **Secret provisioning** | Steps 1, 6 (`BLK-CRIT-05`) | Create `/etc/agentforge/secrets/` (`0750 root:10001`), install `0440 root:10001` files (`broker_auth_token`, `oidc_web_secret`, `gemini_api_key`, optional `github_token`), stage `/etc/agentforge/docker-compose.secrets.yml`. | Regular non-empty `0440 root:10001` files confirmed; zero secrets in `.env` or Git. |
| **9** | **TLS & DNS** | Steps 1, 2 (`BLK-CRIT-03`) | Publish `A`/`AAAA`/`CAA` DNS for `<AGENTFORGE_DOMAIN>` & `<KEYCLOAK_DOMAIN>`; obtain trusted CA cert (`tls.crt` `0644 root:101`, `tls.key` `0640 root:101`); install certbot deploy hook (`up -d --force-recreate --no-deps tls-proxy`); run UID `101` `nginx -t` with tmpfs mounts. | `dig` global match; UID `101` `nginx -t` exits `0`. |
| **10** | **Application deployment** | Steps 1–9 (`BLK-CRIT-02`, authorized CI SHA `BLK-HIGH-03`) | Set production env (`ENVIRONMENT=production`, `OIDC_ENABLED=true`, `API_KEY_AUTH_ENABLED=false`, `AUTO_MERGE_ALLOWED=false`, `HOST_EXECUTION_FALLBACK_ALLOWED=false`, `AGENTFORGE_HTTPS_BIND=0.0.0.0`, `AGENTFORGE_HTTPS_PORT=443`), validate `config -q` and `validate_configuration() == []`, build pinned `agentforge*` + `sandbox` images, record digests, start Compose (`up -d`). | All `5` containers `Up (healthy)`, external `/healthz` & `/api/v1/ready` `200`, unauth `/api/v1/metrics` `401`. |
| **11** | **Database initialization** | Step 10 (`BLK-MED-04`) | Verify `schema_migrations` (`v1..v5`) and `identity_schema_migrations` (`v1..v3`), file mode `0600`, foreign keys `ON`, `integrity_check == "ok"`, and create baseline snapshot (`scripts/db_backup.py`). | `integrity_check == "ok"` + initial `.sha256.json` manifest saved. |
| **12** | **Authentication verification** | Steps 6, 9, 10, 11 | Verify real browser HTTPS without cert warnings, PKCE `S256` SSO login, `HttpOnly`/`Secure`/`SameSite=Lax` cookies, zero WebStorage tokens, CSRF/`Origin` rejections, and logout revocation (`401`). | All OIDC + CSRF checks pass cleanly. |
| **13** | **Broker verification** | Step 10 | Confirm `/api/v1/ready` reports `docker_sandbox` (`mode="broker"`, `fallback_allowed=false`), unauth broker requests fail `401`/`403`, and benign sandbox run executes with `--network none --read-only --cap-drop ALL`. | Broker isolation & fail-closed checks pass. |
| **14** | **Artifact & approval verification** | Steps 12–13 | Verify negative ACLs (`ADMIN` w/o repo ACL -> `403`, `requester` write -> `403`), Gemini smoke (`GEN-*`), requester self-approval SoD (`403`), peer approval (`200`), positive `dry_run=true` release (`201`, `is_merged=false`), and `audit/verify` (`is_valid=true`). | All governance & integrity gates pass cleanly. |
| **15** | **Backup & restore rehearsal** | Steps 3, 11, 14 (`BLK-CRIT-06`, `BLK-HIGH-01`) | Verify automated 6-hourly encrypted off-host backup job (`agentforge.db` + `agentforge-artifacts` + Keycloak `pg_dump`) writes off-host cleanly; execute isolated `/tmp/dr-drill` coordinated restore + `LifecycleReconciler(dry_run=True)`. | Drill passes with `0` `INTEGRITY_VIOLATION` & `integrity_check == "ok"`. |
| **16** | **Monitoring & alerting** | Steps 9, 10, 15 (`BLK-HIGH-02`) | Enable external blackbox HTTP/TLS expiry probes (`<14d`), disk capacity alerts (`75%/85%`), backup age alerts (`>8h`), `503`/`INTEGRITY_VIOLATION` log alerts, off-host JSON log shipping (scrubbed), and on-call paging. | Synthetic test alerts trigger & logs show `[REDACTED]`. |
| **17** | **Security acceptance** | Steps 1–16 | Execute full Section 4 Security Acceptance Suite ([phase_5_17b_0_security_acceptance_plan.md](phase_5_17b_0_security_acceptance_plan.md)). | `18/18` acceptance tests `PASS`. |
| **18** | **Controlled production cutover** | Step 17 signed off + user authorization | Engineering, Security, and Release Owners sign cutover package; lift any temporary staging access restriction and open `443/tcp` to authorized users cleanly. | Formal signed cutover record archived. |
