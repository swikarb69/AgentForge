# Phase 5.17B.0 — Rollback & Disaster Recovery Plan

- **Audited Baseline:** `main` at `37903b48a46f02511ce07149ba1a95cc98dd394d`
- **Epistemic Boundary Notice:** Below distinguishes **Tested Locally (Offline/Disposable)** from **Proposed Operational Targets & Untested External Procedures** (`BLK-CRIT-06`, `BLK-HIGH-01`). Do **not** cite proposed targets (`RPO`/`RTO`) as proven SLA guarantees until live off-host drills pass in Phase 5.17B.

---

## 1. Recovery Dependency Order & Control Rule

```mermaid
flowchart LR
    S1["1. Halt Public Ingress (stop tls-proxy) & Writers (stop agentforge)"] --> S2["2. Restore Infrastructure, Host Secrets (/etc/agentforge/secrets) & TLS Certs"]
    S2 --> S3["3. Restore External Keycloak PostgreSQL (pg_restore) & Verify OIDC Discovery"]
    S3 --> S4["4. Restore agentforge-artifacts BEFORE Starting App Containers"]
    S4 --> S5["5. Restore agentforge.db via scripts/db_restore.py (integrity_check=ok)"]
    S5 --> S6["6. Start broker -> app (pinned image digest) -> frontend -> tls-proxy & Re-Verify Gates"]
```

**Cardinal Rules:** NEVER execute `docker compose down -v`. NEVER restore SQLite without first restoring synchronized `agentforge-artifacts`. ALWAYS capture an emergency snapshot before overwriting any stateful file.

---

## 2. Domain-by-Domain Rollback & Recovery Procedures

| Domain | Procedure Summary | Verification After Recovery | Tested vs. Proposed Classification |
|---|---|---|---|
| **1. Application Rollback** | Stop `tls-proxy` if active during fault; switch runtime Compose image tags/override back to prior recorded digest (`<=` compatible schema only) and recreate `up -d --no-deps agentforge frontend execution-broker tls-proxy`. | `/api/v1/ready` `200`, `audit/verify` `is_valid=true`, auth login works. | **Tested Locally** (`SIGTERM` clean stop + isolated Compose lifecycle). |
| **2. Container Image Rollback** | Keep prior verified image digests (`agentforge`, `agentforge-broker`, `agentforge-frontend`, `agentforge-sandbox`) locally cached or in private registry; revert image ref and recreate containers without pruning volumes. | `docker image inspect` matches known-good baseline digest. | **Tested Locally** (image digests recorded in Stage 0/5.17A; private registry pinning proposed `BLK-MED-02`). |
| **3. Database Rollback** | Capture emergency snapshot (`scripts/db_backup.py`), run `docker compose -f docker-compose.prod.yml stop tls-proxy agentforge` (releases `-wal`/`-shm`), extract matching `artifacts` archive, run `scripts/db_restore.py --backup ... --target ...`, revert incompatible app image digest if rolling back across migration boundary. | `restore_sqlite_database` outputs `post_restore_integrity=="ok"`, `manifest_verified==true`, `PRAGMA foreign_key_check==[]`. | **Tested Locally** on disposable DBs (`rehearsal_stage6_8.py` + `28` Phase 5.15.1 tests). |
| **4. Keycloak Recovery** | Stop `tls-proxy` to halt new logins; restore Keycloak PostgreSQL via `pg_restore` from coordinated pre-change `.dump` (or WAL PITR target time), re-import redacted realm JSON if config-only drift, verify `agentforge-web` client secret matches `/etc/agentforge/secrets/oidc_web_secret`. | `/.well-known/openid-configuration` reachable over HTTPS; test SSO login & `(issuer, subject)` lookup succeed. | **Proposed External Procedure** *(not yet exercised against external managed Postgres `BLK-CRIT-04`/`BLK-HIGH-01`).* |
| **5. Secret Recovery** | Reconstruct from KMS/Vault or sealed offline root backup into `/etc/agentforge/secrets/` (`0750 root:10001`, files `0440 root:10001`). If compromise suspected: **revoke upstream keys & invalidate `bff_sessions` FIRST**, generate `>=32B` `broker_auth_token` & new client/API secrets, recreate affected containers (`--no-deps`). | `settings.validate_configuration() == []`; `/api/v1/ready` `200`; old keys rejected upstream. | **Tested Loader Logic Locally** (`_FILE` fail-closed tests); KMS restore is **Proposed**. |
| **6. TLS Recovery** | Keep HSTS enforced (never downgrade to HTTP). Restore valid prior `tls.crt`/`tls.key` (`0644`/`0640 root:101`) or `/etc/letsencrypt/` archive, run UID `101` `nginx -t` with `--tmpfs`, then `docker compose ... up -d --force-recreate --no-deps tls-proxy`. | `curl -fsSI https://<DOMAIN>/healthz` & trusted CA handshake without `-k`. | **Tested UID `101` Reload & TLS Checks Locally**; ACME recovery hook is **Proposed** (`BLK-CRIT-03`). |
| **7. Artifact Recovery** | Decrypt and extract synchronized `agentforge-artifacts` bundle **BEFORE** restarting `agentforge` so disk `generation/*.patch` and `repair/*.patch` match restored `agentforge.db` `patch_file_path` and SHA-256 checksums. | `LifecycleReconciler.reconcile(dry_run=True)` returns **`0` `INTEGRITY_VIOLATION`**. | **Tested Locally** (`rehearsal_stage6_8.py` proved missing artifacts trigger `INTEGRITY_VIOLATION` while coordinated restore clears it). |
| **8. Workspace Recovery** | Ephemeral execution workspaces (`agentforge-workspaces`, `agentforge-broker-workspaces`) are non-authoritative scratch copies; rebuild directories with proper UID `10001` ownership if host lost, let `LifecycleReconciler` retain/reconcile active or debugging evidence cleanly. | `execution-broker` `/health` `200`; `LifecycleReconciler` runs without `SKIPPED_UNCERTAIN` spikes. | **Tested Locally** (`20/20` `LifecycleReconciler` chaos tests passed). |
| **9. Backup Verification** | Every backup must verify `.sha256.json` manifest (`size_bytes`, `sha256`, `integrity_check=="ok"`, `table_counts`), artifact tar SHA-256, and `pg_restore --list` before acceptance; fail closed on mismatch (proven to leave live target bit-identical). | Checksums match; off-host object age `<8h` monitored externally. | **Tested Locally** for SQLite + artifacts tar; automated off-host bucket verification is **Proposed** (`BLK-CRIT-06`). |
| **10. Recovery Targets** | *Proposed design targets only (not proven SLAs):* `RPO <= 6h` (snapshot DB+artifacts) / `<= 5–15m` (external Postgres WAL PITR); `RTO <= 30m` (single-host snapshot rollback) / `<= 2h` (cold VM rebuild). | Measured in monthly `/tmp/dr-drill` timed runs in Phase 5.17B+. | **Proposed Targets — Untested Live (`BLK-HIGH-01`)**. |
| **11. Failure Escalation** | If rollback fails, corruption spans multiple stores, or compromise is suspected: (1) Page **SEV-1** (`<15m` ACK), (2) keep `tls-proxy` stopped (zero public ingress), (3) preserve forensic copies of DB/logs/JSONL audit trails read-only, (4) escalate to Security + Infrastructure leads before re-opening traffic. | Containment active; incident timeline & forensic checksums archived per [`security_operations_runbook.md`](security_operations_runbook.md). | **Documented Operational Runbook**; external on-call routing is **Proposed** (`BLK-HIGH-02`). |
