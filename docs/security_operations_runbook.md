# AgentForge — Security & Incident Response Runbook

**Security Baseline Commit:** `882575d82605b83c9505eab16d0a2f03ccad1526` (`main`)  
**Policy:** Zero emergency authentication bypasses, zero `AUTO_MERGE_ALLOWED` overrides, zero `HOST_EXECUTION_FALLBACK_ALLOWED` overrides, zero silent evidence deletion.

---

## Incident Severity & Escalation Matrix

| Severity | Examples | Escalation Path |
|---|---|---|
| **SEV-1 (Critical)** | Suspected secret/backup/DB compromise, Keycloak admin compromise, unapproved release, container escape/suspicious sandbox execution | Page Security Lead + Platform Owner immediately; isolate ingress (`tls-proxy`) while preserving forensic evidence |
| **SEV-2 (High)** | Artifact tampering (`INTEGRITY_VIOLATION`), unauthorized repo ACL grant, persistent broker auth failure, expired TLS cert | Notify Engineering + Security Leads within 30m; freeze affected repo releases |
| **SEV-3 (Medium)** | Rate-limit flood/abuse triggering 429s, brute-force auth spike without session issuance | Triage on-call operator within 4h; inspect IPs, BFF/Keycloak events, and Nginx logs |

---

## 1. Credential Compromise (`GEMINI_API_KEY`, `OPENAI_API_KEY`, `GITHUB_TOKEN`, `EXECUTION_BROKER_AUTH_TOKEN`, `OIDC_WEB_CLIENT_SECRET`, `SECRET_KEY`)
- **Detection Signals:** Unexpected billing/quota spikes in Google AI/OpenAI, unrecognized GitHub PR/branch activity, `401`/`403` provider errors in `agentforge-app` JSON logs, exposed secret alerts, or unauthorized broker `/v1/execute` rejections.
- **Immediate Containment:** Revoke/delete the compromised credential upstream first (Google AI Studio/GCP, OpenAI, GitHub PAT revocation, Keycloak `agentforge-web` client secret regeneration); stop `agentforge` if upstream revocation is delayed (`docker compose -f docker-compose.prod.yml stop agentforge execution-broker`).
- **Evidence Preservation:** Capture container logs (`docker logs agentforge-app`, `agentforge-execution-broker`, `agentforge-tls-proxy`), `X-Correlation-ID` traces, GitHub audit log, and Keycloak events; run `scripts/db_backup.py` before rotating DB sessions.
- **Recovery Steps:** Generate a fresh high-entropy credential or PAT, replace atomically in `/etc/agentforge/secrets/<file>` (`0440 root:10001`), recreate dependent containers (`execution-broker` + `agentforge` for `broker_auth_token`; `agentforge` for others), and invalidate active `bff_sessions` if `SECRET_KEY` or `OIDC_WEB_CLIENT_SECRET` leaked.
- **Verification:** Confirm `settings.validate_configuration() == []`, `/api/v1/ready` reports `"ready": true`, old key fails upstream (`401`), and `git log`/`docker logs` show zero secret values.
- **Escalation:** SEV-1 if leaked externally or used to mutate repos/DB; SEV-2 if contained prior to misuse.

## 2. Keycloak Administrator Compromise
- **Detection Signals:** Unexpected Keycloak realm changes (`fullScopeAllowed`, `redirectUris`, new `administrator` role grants, `sslRequired != "all"`), anomalous login IP/geolocation in Keycloak Admin events, or unauthorized calls to `POST /api/v1/auth/identities/link` or `/permissions` recorded in SQLite `identity_audit_events`.
- **Immediate Containment:** Stop `agentforge-tls-proxy` immediately to halt BFF callbacks/logins; disable the compromised admin account in Keycloak (`master` realm) and revoke all sessions in Keycloak Admin; deactivate the corresponding `actor_id` in SQLite (`SqliteIdentityStore.set_user_active(..., is_active=False)`) so existing `bff_sessions` fail closed. (Note: Keycloak roles alone cannot bypass AgentForge repository ACLs, reducing blast radius, unless the compromised account also holds `user_repository_permissions` grants.)
- **Evidence Preservation:** Export Keycloak PostgreSQL DB (`pg_dump -Fc`), inspect `identity_audit_events` and `approval_audit_events` in AgentForge SQLite (`scripts/db_backup.py`), preserve `tls-proxy` and Keycloak access logs.
- **Recovery Steps:** Audit `agentforge` realm JSON against [`scripts/render_keycloak_realm.py`](../scripts/render_keycloak_realm.py) output (`sslRequired="all"`, `fullScopeAllowed=false`, exact callbacks), rotate `agentforge-web` client secret, reset bootstrap Keycloak admin password + hardware/TOTP MFA, clear suspect `bff_sessions` and `user_repository_permissions` rows via `SqliteIdentityStore.revoke_repository_permission()`, then restore service.
- **Verification:** Confirm diff between active Keycloak realm and hardened template shows zero unauthorized clients, scopes, or redirect URIs; verify `identity_audit_events` triggers remain intact.
- **Escalation:** Always SEV-1.

## 3. Database Exposure (`agentforge.db` / `agentforge-storage` / Keycloak Postgres)
- **Detection Signals:** Unauthorized host login, `agentforge-storage` volume access outside UID `10001`, suspicious DB copy commands, or world-readable `.db`/`.bak` file permissions (`!= 0600`).
- **Immediate Containment:** Isolate host SSH/network access, stop `agentforge` and `tls-proxy`, revoke exposed `oidc_web_secret` and `GITHUB_TOKEN`, and purge `bff_sessions` / `oidc_auth_states` (exposed DB exposes hashed session lookup tokens and governance/workflow metadata).
- **Evidence Preservation:** Snapshot host disk / preserve OS auth logs (`journalctl -u ssh`), `agentforge-storage`, and `identity_audit_events`. Do **not** overwrite original DB before forensic capture.
- **Recovery Steps:** Remediate host access vector first, rotate all AgentForge and Keycloak credentials/session state, inspect `approval_audit_events` (`audit/verify`) and `artifact_vault` digests for tampering, rebuild clean host if host root integrity is in doubt.
- **Verification:** Audit hash chains valid (`is_valid == true`), `PRAGMA integrity_check == "ok"`, all `.db`/`.bak` permissions `0600`.
- **Escalation:** SEV-1.

## 4. Artifact Tampering (`INTEGRITY_VIOLATION` / Hash Mismatch)
- **Detection Signals:** `LifecycleReconciler` emits `ReconciliationDecision.INTEGRITY_VIOLATION` ("Patch checksum mismatch between DB and disk" or "Approval references missing or corrupted artifact in vault"), `ControlledReleaseService` raises `ArtifactMismatchError`, or `WorkflowRecoveryManager` raises `WorkflowArtifactIntegrityError`.
- **Immediate Containment:** Freeze releases on the affected `repository_id` (revoke pending approvals cleanly via UI/API if compromised); stop any automated cleanup/quarantine against the repository until investigated.
- **Evidence Preservation:** Preserve exact disk file under `agentforge-artifacts/`, `artifact_vault` row, `generation_history`, and `approval_audit_events` (do **not** delete disk file); record SHA-256 of disk bytes vs vault `patch_sha256` and `ArtifactBinding.patch_hash`.
- **Recovery Steps:** Determine whether disk corruption was caused by aborted storage write vs unauthorized filesystem modification. Never mutate `approval_requests` or override `patch_hash`. Fail/cancel tampered workflows and regenerate candidates from clean VCS state only after host/volume integrity is verified.
- **Verification:** Run `GET /api/v1/approval/requests/{id}/audit/verify` (`is_valid: true`) and re-run `LifecycleReconciler.reconcile(dry_run=True)` confirming zero remaining unexpected violations.
- **Escalation:** SEV-2 (escalate to SEV-1 if host intrusion or vault trigger tampering suspected).

## 5. Broker Authentication Failures
- **Detection Signals:** `/api/v1/ready` returns HTTP `503` with `docker_sandbox.mode="broker"` and `status="unavailable"`, `MetricsResponse.operations.broker_failures` increments, or `agentforge-execution-broker` logs `401` / `403` on `/v1/execute`.
- **Immediate Containment:** Verify `HOST_EXECUTION_FALLBACK_ALLOWED=false` holds cleanly (pipeline stops instead of running untrusted code on host — never change to `true`). Isolate unexpected callers if another container on `agentforge-internal` is probing broker `:8001`.
- **Evidence Preservation:** Capture `docker logs agentforge-execution-broker` and `agentforge-app` around failure timestamps.
- **Recovery Steps:** Compare `/etc/agentforge/secrets/broker_auth_token` mount alignment across both `agentforge` and `execution-broker` (never print secret value; compare `sha256sum` safely on host or confirm file paths match), rotate if mismatch/compromise occurred, and recreate both services cleanly.
- **Verification:** `/api/v1/ready` returns `200` (`docker_sandbox.status == "ok"`), controlled execution smoke test succeeds.
- **Escalation:** SEV-2 if sustained outage or brute-force probing detected inside `agentforge-internal`.

## 6. Suspicious Execution Activity (Sandbox Escape Attempts / Policy Violations)
- **Detection Signals:** `ContainerSecurityError` / `WorkspaceSecurityError` spikes, attempts to execute blocked binaries (`sudo`, `curl | bash`, protected paths `.env*`), sandbox timeouts (`60s`) or OOM kills (`512m`), unexpected outbound traffic blocked by `--network none`, or anomalous `docker-proxy` errors.
- **Immediate Containment:** Keep `agentforge-sandbox` isolated (`--network none`, `--read-only`, `cap_drop ALL`, `BUILD=0`, `EXEC=0`, `SECRETS=0` on `docker-proxy`); pause affected workflow (`POST /api/v1/workflows/{id}/pause`) or cancel it; suspend suspicious user/repo ACL cleanly.
- **Evidence Preservation:** Capture offending issue/prompt payload, `execution_reports`, `WorkspaceMetadata` (`SKIPPED_PROTECTED` keeps failed debugging workspaces intact), `agentforge-execution-broker` logs, and `agentforge-docker-proxy` logs.
- **Recovery Steps:** Inspect whether input came from untrusted external repository/issue (prompt injection) or malicious authenticated actor; clean orphaned `agentforge-ws-*` volumes only after evidence preservation (`clean_docker_volumes=True` on `LifecycleReconciler`), and tighten `BrokerServerSecurityPolicy` if needed.
- **Verification:** Confirm `agentforge-docker-proxy` remains socket `:ro` with `EXEC=0`/`SECRETS=0`, and no unauthorized host/container files were modified.
- **Escalation:** SEV-1 if any container escape or unexpected socket action occurs; otherwise SEV-2.

## 7. Repository Permission (`user_repository_permissions`) Mistakes
- **Detection Signals:** Unauthorized user sees repository workflows/approvals or receives unexpected ACL access; `identity_audit_events` logs unexpected `grant_repository_permission` call or `authz_denials` anomaly.
- **Immediate Containment:** Immediately revoke erroneous grant via authenticated `ADMIN` calling `DELETE /api/v1/auth/users/{actor_id}/permissions/{repository_id}` (or `SqliteIdentityStore.revoke_repository_permission()` under maintenance) and verify `auth_failures`/`authz_denials`.
- **Evidence Preservation:** Query `identity_audit_events`, `approval_audit_events`, and `approval_requests` / `release_executions` for actions executed by that `actor_id` during the exposure window.
- **Recovery Steps:** Review any approvals, decisions, workflows, or dry-run/PR releases initiated during the mistake window; revoke invalid approvals and close unapproved candidate PRs on GitHub if needed.
- **Verification:** Re-test access as the impacted actor (`403 Forbidden`); confirm `user_repository_permissions` matches approved matrix.
- **Escalation:** SEV-2 (SEV-1 if privileged `RELEASE` or `APPROVE` grant was misused on production repo).

## 8. Approval & Release Governance Incidents (SoD Violation / Unauthorized Candidate PR)
- **Detection Signals:** Unexpected `release_executions` row, GitHub candidate PR opened on wrong branch or without expected review, attempt to bypass `AUTO_MERGE_ALLOWED=false`, or `ApprovalPolicyViolationError` logs.
- **Immediate Containment:** Revoke active `GITHUB_TOKEN` PAT immediately if unexpected GitHub writes occurred; call `POST /api/v1/approval/requests/{id}/revoke` if approval shouldn't proceed; stop `agentforge` if code-level bug is suspected.
- **Evidence Preservation:** Back up `agentforge.db` (`scripts/db_backup.py`), capture `GET /api/v1/approval/requests/{id}/audit/verify` output, `release_executions`, and `approval_requests` (`binding_seal`, `patch_hash`). Never truncate or bypass SQLite immutability triggers.
- **Recovery Steps:** Close unwanted candidate PRs (`agentforge/*`) cleanly on GitHub, verify branch protections on GitHub require independent human review & block auto-merge, remediate ACL or policy issue, and rotate `GITHUB_TOKEN` before re-enabling live releases.
- **Verification:** Confirm `AUTO_MERGE_ALLOWED=false`, SoD blocks requester self-approval (`403`), and `audit/verify` returns `is_valid=true`.
- **Escalation:** SEV-1 if unapproved patch reached external repo; SEV-2 otherwise.

## 9. TLS Certificate Expiry
- **Detection Signals:** `curl` / browser TLS expiration warning/error, Certbot renewal timer failure, or edge probe check (`openssl x509 -checkend 1209600` returning non-zero).
- **Immediate Containment:** Keep HSTS valid; renew certificate immediately via ACME (`certbot renew` or manual CA issuance) — never switch production to `http://` or disable `BFF_COOKIE_SECURE`.
- **Evidence Preservation:** Save `/var/log/letsencrypt/letsencrypt.log` and `docker logs agentforge-tls-proxy`.
- **Recovery Steps:** Install updated `tls.crt` (`0644 root:101`) and `tls.key` (`0640 root:101`) atomically in `/etc/agentforge/tls/`, then run `docker compose -f docker-compose.prod.yml -f /etc/agentforge/docker-compose.secrets.yml up -d --force-recreate --no-deps tls-proxy` (recreation is mandatory because bind mounts cache old inodes).
- **Verification:** `openssl s_client -connect <AGENTFORGE_DOMAIN>:443 -servername <AGENTFORGE_DOMAIN> </dev/null 2>/dev/null | openssl x509 -noout -dates` shows renewed expiry, and `docker exec agentforge-tls-proxy nginx -t` passes.
- **Escalation:** SEV-2 (SEV-1 once expired in live production).

## 10. Rate-Limit Abuse (`429 Too Many Requests` / Fail-Closed `503`)
- **Detection Signals:** Sharp rise in `MetricsResponse.operations.rate_limit_rejections`, HTTP `429` logs from `agentforge-tls-proxy` (`agentforge_auth_edge` / `agentforge_api_edge`) or FastAPI `IngressRateLimitMiddleware`/`ActorRateLimitMiddleware`, or HTTP `503` if `SqliteRateLimitStore` hits storage error under `RATE_LIMIT_FAIL_CLOSED=true`.
- **Immediate Containment:** Block abusive source IPs/CIDRs at upstream cloud firewall/WAF or Nginx; never disable `RATE_LIMIT_ENABLED` or `RATE_LIMIT_FAIL_CLOSED` in production, and verify `tls-proxy` still strips client-supplied `X-Forwarded-For` (`proxy_set_header X-Forwarded-For $remote_addr`).
- **Evidence Preservation:** Retain `agentforge-tls-proxy` access logs (`$remote_addr`, paths, status `429`), `agentforge-app` correlation IDs, and Keycloak brute-force events.
- **Recovery Steps:** Confirm `agentforge-storage` disk space is healthy so `rate_limit_counters` (`SqliteRateLimitStore`) writes cleanly without `503`, adjust quotas strictly if legitimate burst limits were too tight (requires review), and confirm abusive actors remain blocked.
- **Verification:** Legitimate authenticated traffic succeeds (`200`), unauthenticated `/api/v1/auth/login` abuse continues receiving `429`, and `/api/v1/ready` stays `200`.
- **Escalation:** SEV-3 for normal blocked abuse; SEV-2 if sustained volumetric DDoS degrades availability or causes fail-closed `503` for legitimate users.

## 11. Backup Compromise
- **Detection Signals:** Unauthorized access to `/secure/backups` or off-server object storage bucket, missing/tampered `.sha256.json` manifest, or `verify_sqlite_backup` checksum mismatch.
- **Immediate Containment:** Revoke off-server object storage credentials immediately, quarantine affected backup files, and immediately rotate **all** live secrets and session keys (`OIDC_WEB_CLIENT_SECRET`, `GITHUB_TOKEN`, `GEMINI_API_KEY`, `EXECUTION_BROKER_AUTH_TOKEN`, `bff_sessions`, Keycloak admin passwords) because compromised SQLite backups expose session-hash lookup material, identity links, and source code patches!
- **Evidence Preservation:** Preserve object storage access audit logs, corrupted backup + manifest files for forensic inspection, and host file integrity records.
- **Recovery Steps:** Verify client-side encryption key (`age`/`gpg`/KMS) was not also compromised; regenerate encryption keys, fix bucket/host ACLs, take a fresh clean verified backup via `scripts/db_backup.py`, and re-upload encrypted with rotated keys.
- **Verification:** Clean restore test into isolated `/tmp/drill/` via `scripts/db_restore.py` passes manifest SHA-256 verification and `PRAGMA integrity_check == "ok"`.
- **Escalation:** Always SEV-1.
