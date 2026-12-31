# AgentForge — Production Backup & Disaster Recovery Blueprint

**Audited Baseline:** `3ab9fafbf6f6cbe6561ce6a9751c62e953afb80d` (`main`)  
**Companion Operational Runbook:** [database_operations_runbook.md](database_operations_runbook.md) *(CLI backup/restore syntax & Migration v5 mechanics live there).*

---

> [!CAUTION]
> **A database-only backup (`agentforge.db`) is NEVER a complete AgentForge recovery solution.** `workflows`, `generation_history`, and `debugging_repairs` reference external plaintext `.patch` files inside `agentforge-artifacts/`. Restoring SQLite without synchronized `agentforge-artifacts` triggers `INTEGRITY_VIOLATION` on missing/mismatched patches, and `scripts/db_backup.py` manifests do not cover external `.patch` files, workspaces, or Keycloak PostgreSQL.

---

## 1. Current Backup Coverage Audit (Actual Implementation vs. Gaps)

| Asset Class | Storage Location | Currently Covered by Built-In Scripts? | Consistency & Special Requirements | Recovery Status in Repo |
|---|---|---|---|---|
| **`agentforge.db` (Core App DB)** | Volume `agentforge-storage` (`/app/agentforge-storage/agentforge.db`) | **Yes (`scripts/db_backup.py`)** + auto `.pre-v5.*.bak` before Migration v5 | WAL + `-shm` online backup via `src_conn.backup()`; atomic `.pre-v5` + `_cross_process_migration_lock` + `source_state_digest`; POSIX `0600`. Restores via `os.replace` while writers stopped, unlinking stale `-wal`/`-shm` sidecars. | **IMPLEMENTED** (manual CLI; no scheduled automation) |
| **Artifact Vault (`artifact_vault` table)** | Inside `agentforge.db` BLOB column | **Yes** (backed up inside `agentforge.db`) | Immutable triggers protect content; UTF-8 `patch_bytes` + `patch_sha256` + `evidence_digest` preserved inside SQLite `.backup()`. | **IMPLEMENTED** (within SQLite DB) |
| **External `.patch` Artifacts** | Volume `agentforge-artifacts` (`generation/*.patch`, `repair/*.patch`) | **Yes (`scripts/dr_backup.py` / `scripts/dr_restore.py`)**; standalone `scripts/db_backup.py` covers DB only | Encrypted AES-256-GCM bundle (`backend/app/core/dr_backup.py`) captures online SQLite snapshot + `ARTIFACT_DIR` `.patch` files + optional workspaces + optional Keycloak dump + non-secret config with SHA-256 manifest; off-host bucket upload still external | **IMPLEMENTED (Local DR Tooling & Drill Verified; Off-Host Upload External)** |
| **Workspaces (`ws-*`, `agentforge-ws-*`)** | Volume `agentforge-workspaces` + broker `/app/agentforge-broker-workspaces` | **NO** (intentional) | Ephemeral execution copies; active/paused/failed-debugging workspaces preserved automatically by `LifecycleReconciler`; expired completed runs purged per `WORKSPACE_RETENTION_SECONDS=3600`. Do **not** restore stale temp `.tmp` files blindly. | **IMPLEMENTED (`LifecycleReconciler` logic)** |
| **Keycloak PostgreSQL (`keycloak` DB)** | External PostgreSQL `16.8+` | **NO** (external system) | Mandatory coordinated logical `pg_dump -Fc` + continuous WAL PITR + non-secret realm export; required because `bff_sessions` and `external_identities` store Keycloak `(issuer, subject)` links. | **EXTERNAL_DEPENDENCY** |
| **Future App PostgreSQL (Planned)** | External PostgreSQL `16+` (if adopted) | **Not yet implemented** | Will require `pg_dump -Fc`, continuous PITR, and coordinated `agentforge-artifacts` archival before multi-replica cutover. | **NOT_IMPLEMENTED** |
| **Configuration & Secrets** | Git (`docker-compose.prod.yml`) + host `/etc/agentforge/secrets/` + external env | **NO** (never store secrets inside DB backups!) | Reconstruct non-secret config from pinned Git commit SHA; restore secrets solely from external KMS/Vault or sealed root backup (`>=32`-byte tokens, regenerated OIDC/PAT credentials if compromised). | **EXTERNAL_DEPENDENCY** |
| **TLS Certificates & ACME State** | Host `/etc/agentforge/tls/` + `/etc/letsencrypt/` | **NO** | Back up `/etc/letsencrypt/` encrypted off-host to preserve ACME account keys and avoid rate-limit lockouts during cold rebuilds, or re-issue cleanly via DNS-01/HTTP-01. | **EXTERNAL_DEPENDENCY** |

---

## 2. Coordinated Backup & Disaster Recovery Sequence

```mermaid
flowchart TD
    T0["Scheduled 6h Window / Pre-Upgrade Trigger"]
    T0 --> B1["1. Online SQLite Backup (scripts/db_backup.py -> .db + .sha256.json)"]
    T0 --> B2["2. Synchronized Artifact Snapshot (agentforge-artifacts -> tar + sha256sum)"]
    T0 --> B3["3. Coordinated Keycloak Postgres Dump (pg_dump -Fc + pg_restore --list)"]
    B1 --> ENC["4. Client-Side Encryption (age / gpg / KMS)"]
    B2 --> ENC
    B3 --> ENC
    ENC --> OFF["5. Off-Host Immutable Object Storage (S3/R2/GCS Object Lock)"]
    OFF --> MON["6. Emit Backup Age, Size & Integrity Metric / Alert"]

    subgraph RestoreOrder["Cold Disaster Recovery Order (Coordinated Restore)"]
        R1["R1. Restore Infra, Secrets (/etc/agentforge/secrets) & TLS Certs"] --> R2["R2. Restore Keycloak PostgreSQL (pg_restore) & Verify IdP Discovery"]
        R2 --> R3["R3. Restore agentforge-artifacts Before App Startup"]
        R3 --> R4["R4. Restore agentforge.db (scripts/db_restore.py -> integrity_check=ok)"]
        R4 --> R5["R5. Start Broker, App, Frontend & TLS Proxy -> Verify Ready + Dry-Run Audit + Audit Chain"]
    end
```

---

## 3. Backup Policy, Retention & Proposed Recovery Targets

### 1. Proposed RPO & RTO Targets (*Design Targets — Not Proven Guarantees*)
Because automated backup cron/systemd timers, off-host object storage, and cold DR drills have not yet been executed on live infrastructure, the figures below are **proposed operational targets**, not SLA guarantees:

| Scenario | Proposed Target RPO | Proposed Target RTO | Rationale |
|---|---|---|---|
| **Single-Host Corruption / Bad App Release** | `<= 6 hours` *(0 loss within pre-upgrade `.pre-v5` snapshot)* | **`<= 30 minutes`** | Fast atomic restore from local/host verified snapshot via `scripts/db_restore.py`, matched `agentforge-artifacts` sync, and pinned previous container digest. |
| **Full Host Loss / Cold VM Rebuild** | `<= 6 hours` (DB + artifacts); `<= 5–15 minutes` if external Postgres WAL PITR enabled | **`<= 2 hours`** | Provision fresh LTS Linux host (`4 vCPU / 8–16 GB`), pull pinned digests, rehydrate external secrets/KMS, restore Postgres + `agentforge-artifacts` + `agentforge.db`, validate DNS/TLS + smoke tests. |

### 2. Recommended Backup Schedule, Encryption & Off-Host Storage
- **Frequency:** Every **6 hours** (`00:00, 06:00, 12:00, 18:00 UTC`) PLUS mandatory pre-upgrade / pre-cutover manual snapshots before any container/schema/realm change.
- **Retention Policy:**
  - *Hourly / 6-hourly backups:* 14 days
  - *Daily backups:* 30 days (aligned with `agentforge-artifacts` patch evidence window)
  - *Weekly immutable snapshots:* 90 days (compliance/audit history)
  - *In-container `.pre-v5.*.bak` / `.pre-restore.*.bak` snapshots:* Retain off-host encrypted copies first, then prune obsolete local `.bak` files on disk periodically to prevent disk exhaustion (never auto-deleted by code).
- **Mandatory Encryption & Off-Host Isolation:** Encrypt every `.db`, `.sha256.json`, `.tar`, and `.dump` client-side (`age` / `gpg` / KMS envelope encryption) **before** transferring off-host to object storage in a distinct cloud/account region with Object Lock / write-once retention and separate IAM write-only credentials (compromising VM root must not permit deleting off-host backups). Never store plaintext secrets alongside DB backups.

---

## 4. Restore Dependency Map & Mandatory Verification Drills

1. **Strict Restore Ordering:** Secret files & TLS certificates -> External Keycloak PostgreSQL (`pg_restore` + OIDC health check) -> `agentforge-artifacts` volume (BEFORE starting `agentforge`) -> `agentforge.db` via `scripts/db_restore.py` with writers stopped -> Stack startup (`broker` -> `app` -> `frontend` -> `tls-proxy`).
2. **Post-Restore Verification Checklist:**
   - Confirm `PRAGMA integrity_check == "ok"` and manifest `table_counts` match (`scripts/db_restore.py`).
   - Run `LifecycleReconciler.reconcile(dry_run=True)` and verify **zero unexpected `INTEGRITY_VIOLATION`** events between `generation_history` and restored `.patch` files.
   - Verify `/api/v1/ready` (`200`), real OIDC login (`(issuer, subject)` resolution intact), and `GET /api/v1/approval/requests/{id}/audit/verify` (`is_valid == true`, `violations == []`).
3. **Monthly Automated/Scheduled Recovery Drill (Non-Production):** Pull latest off-host encrypted `.db` + `.sha256.json` + `.tar` artifact bundle + Keycloak `.dump`, decrypt in isolated `/tmp/dr-drill/`, execute `scripts/db_restore.py`, run `LifecycleReconciler(dry_run=True)`, record elapsed restore time vs `30m`/`2h` RTO targets, and destroy `/tmp/dr-drill/` afterward cleanly.
