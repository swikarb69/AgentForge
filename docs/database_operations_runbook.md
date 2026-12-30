# AgentForge — Database, Migration & Backup Operations Runbook

**Scope:** SQLite WAL Persistence (`STORAGE_BACKEND=sqlite`), Schema Migrations (`v1`–`v5`), Migration v5 Safety, and Checksummed Online Backup & Restore (`scripts/db_backup.py`, `scripts/db_restore.py`)  
**Verification Basis:** Directly inspected in `backend/app/approval/governance_store.py`, `artifact_vault.py`, `identity_store.py`, `backend/app/core/service_history.py`, `db_maintenance.py`, `rate_limit.py`, and `backend/app/orchestration/storage.py`. No live production DB exists or was touched.

---

## 1. Current Database Architecture & Persistent SQLite Stores

Production (`docker-compose.prod.yml`) configures a **single-instance** unified SQLite database at `DATABASE_URL=sqlite:////app/agentforge-storage/agentforge.db` stored on Docker volume `agentforge-storage` (POSIX permissions `0600` enforced on backups/manifests).

| Store Class | Source File | Managed Tables | Key Integrity & Concurrency Controls |
|---|---|---|---|
| `SqliteArtifactVault` | [`backend/app/approval/artifact_vault.py`](../backend/app/approval/artifact_vault.py) | `schema_migrations`, `artifact_vault` | WAL, `busy_timeout=30000`, `foreign_keys=ON`, `BEGIN IMMEDIATE`, immutable `BEFORE UPDATE/DELETE` triggers |
| `SqliteGovernanceStore` | [`backend/app/approval/governance_store.py`](../backend/app/approval/governance_store.py) | `schema_migrations`, `approval_requests`, `approval_audit_events`, `release_executions`, `resource_ownership`, plus v5 service history tables | WAL, `busy_timeout=30000`, `foreign_keys=ON`, `BEGIN IMMEDIATE`, pre-v5 backup hook, immutability triggers, release lease TTL `300s`, unique live-release partial index |
| *Migration v5 Service Histories* | [`backend/app/core/service_history.py`](../backend/app/core/service_history.py) | `generation_history`, `execution_reports`, `debugging_repairs`, `debugging_repair_attempts` (`FK -> debugging_repairs ON DELETE CASCADE`), `review_reports` | `BEGIN IMMEDIATE`, optimistic `version` locking, secret sanitization (`_redact_string`), repository ownership check |
| `SqliteIdentityStore` | [`backend/app/approval/identity_store.py`](../backend/app/approval/identity_store.py) | `identity_schema_migrations`, `users`, `external_identities`, `user_repository_permissions`, `identity_audit_events`, `oidc_auth_states`, `bff_sessions` | WAL, `busy_timeout=30000`, `foreign_keys=ON`, 3 declared foreign keys (`-> users`), unique `(issuer, subject)` partial index, immutable `identity_audit_events` triggers |
| `SqliteWorkflowStore` | [`backend/app/orchestration/storage.py`](../backend/app/orchestration/storage.py) | `workflows`, `stages`, `idempotency_keys`, `workflow_locks`, `audit_events` | Single persistent `sqlite3.Connection` (`_thread_lock` + `anyio.Lock`), `PRAGMA journal_mode=WAL`, `BEGIN IMMEDIATE` on writes & lock acquisition |
| `SqliteRateLimitStore` | [`backend/app/core/rate_limit.py`](../backend/app/core/rate_limit.py) | `rate_limit_counters` | Uses `RATE_LIMIT_DB_PATH` if set, otherwise shares `resolve_vault_db_path()` (`agentforge.db`); `BEGIN IMMEDIATE`, atomic `ON CONFLICT DO UPDATE`, fail-closed by default |

**Single-Writer Constraint:** Horizontal multi-replica scaling (`workers > 1` or multiple `agentforge` containers against SQLite) is **not supported**; SQLite write locks serialize across one single host node.

---

## 2. Migration Discovery & Ordering

AgentForge does **not** use Alembic; schema migrations execute idempotently during store initialization in each Python store class:

1. **`schema_migrations` Table (`version`, `name`, `applied_at`):**
   - **v1 (`SqliteArtifactVault`):** `artifact_vault` + immutability triggers (`version=1`).
   - **v2 (`SqliteGovernanceStore`):** `approval_requests`, `approval_audit_events`, `release_executions`, immutable audit triggers (`version=2`, `'governance_store_v2'`).
   - **v3 (`SqliteGovernanceStore`):** `release_branch` column check/alter, approval binding immutability triggers (`version=3`, `'governance_store_v3_immutability_and_recovery'`).
   - **v4 (`SqliteGovernanceStore`):** `resource_ownership` table (`version=4`, `'governance_store_v4_resource_ownership'`).
   - **v5 (`init_service_history_schema`):** `generation_history`, `execution_reports`, `debugging_repairs`, `debugging_repair_attempts`, `review_reports` (`version=5`, `'governance_store_v5_service_histories'`).
2. **`identity_schema_migrations` Table (`SqliteIdentityStore`):**
   - **v1 (`identity_mapping_core_v1`):** `users`, `external_identities`, `user_repository_permissions`.
   - **v2 (`identity_sessions_and_audit_v2`):** account disablement columns on `users`, `identity_audit_events`, `oidc_auth_states`, `bff_sessions`. Supports explicit `migrate_to(target_version)` up/down inside `SqliteIdentityStore`.
3. **`SqliteWorkflowStore` & `SqliteRateLimitStore`:** Create tables and indexes idempotently on `__init__` (`CREATE TABLE/INDEX IF NOT EXISTS`).

---

## 3. Migration v5 Behavior & Automatic Startup Invocation

- **Automatic Invocation:** Importing and starting [`backend/app/main.py`](../backend/app/main.py) initializes `generation_service`, `debugging_service`, and `approval_routes.approval_service`, and `lifespan()` calls `.ensure_open()` on generation and debugging stores when `STORAGE_BACKEND=sqlite` (or `ENVIRONMENT=production`). Constructing `SqliteGovernanceStore` automatically executes `_init_schema(conn)` -> `_apply_schema_ddl(conn)` and `init_service_history_schema(conn)`.
- **Cross-Process Migration Lock (`_cross_process_migration_lock`):** Before switching journal mode (`PRAGMA journal_mode=WAL`) or reading migration tables on a disk SQLite DB, `SqliteGovernanceStore.__init__()` acquires an exclusive OS-level `<db_path>.migration.lock` (`O_CREAT | O_EXCL` with `pid` + TTL crash recovery). Concurrent startup processes serialize on this lock and then inspect schema state inside `BEGIN IMMEDIATE`, preventing backup or DDL races across worker processes.
- **Pre-v5 Fresh Backup & Manifest Binding (`_ensure_v5_pre_upgrade_backup`):** Inside `BEGIN IMMEDIATE`, when `schema_migrations` exists and `0 < MAX(version) < 5`, the store computes `compute_sqlite_state_digest(conn)` over schema DDL, `schema_migrations`, and sorted table contents:
  - **Freshness Check:** Existing `.pre-v5.*.bak` backups satisfy the pre-upgrade gate *only* if their `.sha256.json` manifest records matching `(source_db, source_schema_version, source_state_digest)` AND `verify_sqlite_backup()` passes byte-size, SHA-256 checksum, live SQLite `PRAGMA integrity_check == "ok"`, and live content-digest comparison.
  - **Stale Backup Handling & Retention:** Old backups with mismatched `source_state_digest`, wrong source/version, or missing/invalid manifests are **never overwritten or deleted**; instead, a new unique collision-safe backup (`<db>.pre-v5.<UTC_TS>_<pid>_<uuid8>.bak`) is created and verified before v5 DDL executes.
  - **Atomic Backup & Manifest Creation (`backup_sqlite_database`):** Writes backup snapshot to `.tmp`, inspects integrity & state digest, writes manifest to a temp file with `os.fsync()`, swaps backup (`os.replace`), swaps `.sha256.json` (`os.replace`), and cleans up temp files cleanly on any permission/ENOSPC/interruption failure without leaving partial `.bak` targets.
  - **Fail-Closed Verification:** Any checksum mismatch, integrity failure, permission error, or disk-space failure during pre-migration backup verification aborts Migration v5 with an exception and leaves `schema_migrations` unchanged (`max_ver < 5`, zero partial v5 tables).

---

## 4. Migration Interruption, Rollback & Version Compatibility

- **Atomic Transaction (`BEGIN IMMEDIATE`):** `_init_schema()` issues `BEGIN IMMEDIATE` prior to `_apply_schema_ddl(conn)` and calls `conn.rollback()` on any raised exception before closing the connection. Because SQLite DDL is transactional, a mid-migration crash or simulated failure leaves **zero partial v5 tables** and preserves all existing v1–v4 rows untouched.
- **Compatibility Matrix:**
  - *Forward Upgrade (`v1–v4` -> `v5`):* Automatic and additive; existing approvals, audit hash chains, vault rows, and workflows remain intact.
  - *Software Downgrade (`v5` -> `pre-v5`):* Pre-v5 application releases will not read `generation_history`/`execution_reports`/`debugging_repairs`/`review_reports` tables (v1–v4 governance tables remain readable if schemas weren't altered destructively), so downgrading after production v5 writes requires restoring the verified pre-upgrade backup + artifacts if full data symmetry is needed.

---

## 5. Mandatory Operational Assessments

| Assessment Question | Verified Answer & Technical Rationale |
|---|---|
| **Is a backup guaranteed before every applicable v5 upgrade?** | **Yes for disk-backed upgrades (`0 < MAX(version) < 5`).** Inside `_cross_process_migration_lock` + `BEGIN IMMEDIATE`, `_ensure_v5_pre_upgrade_backup()` either validates an existing backup whose `.sha256.json` + SQLite bytes match exact `(source_db, source_schema_version, source_state_digest)` or creates and verifies a brand-new unique `.pre-v5.<ts>_<pid>_<uuid8>.bak` before DDL runs. Fresh DBs (no `schema_migrations`) and `:memory:` DBs do not create `.bak` files. |
| **Can concurrent application startup race during backup creation?** | **Serialized cleanly (`Verified` in 2-process tests).** Multiple OS processes initializing `SqliteGovernanceStore` on disk serialize on `<db>.migration.lock` (`O_CREAT \| O_EXCL` with dead-PID + TTL crash recovery) before `BEGIN IMMEDIATE`, producing at most one fresh pre-v5 backup and waiting cleanly until migration commits (assuming processes respect SQLite / store locking). |
| **Is migration retry safe after interruption or failure?** | **Yes (`Verified` under DDL rollback & process kill tests).** Both backup/manifest failures and mid-DDL rollbacks (`BEGIN IMMEDIATE ... ROLLBACK` or OS fd close on hard kill) leave `max_ver < 5` and zero partial v5 DDL. Retry validates or creates an exact-state backup cleanly. Because old backups are never auto-deleted for retention safety, operators should prune obsolete `.pre-v5.*.bak` files periodically per retention policy once verified post-upgrade. |
| **Can restoring only SQLite without associated artifact files lose data?** | **Yes.** `workflows` (`patch_path`), `generation_history` (`patch_file_path`), and `debugging_repairs` reference plaintext `.patch` files under `agentforge-artifacts/generation/` and `agentforge-artifacts/repair/`. Although `SqliteArtifactVault` stores immutable UTF-8 `patch_bytes` inside `agentforge.db` for workflow-bound candidates, standalone `/generation/create` disk files and external `.patch` copies are **not** stored inside the SQLite backup. Restoring `.db` without matching `agentforge-artifacts` triggers `INTEGRITY_VIOLATION` on missing/checksum-mismatched patch files. |
| **Do backup manifests cover all required external artifact data?** | **No.** `backup_sqlite_database()` writes `<backup>.sha256.json` covering strictly `backup_file`, `size_bytes`, `sha256`, `integrity_check`, `table_counts`, and `created_at` of the single SQLite `.db` file. Files under `agentforge-artifacts/` (`generation/`, `repair/`), `agentforge-workspaces/`, and external Keycloak Postgres dumps are **outside** SQLite backup manifests and must be backed up and checksummed separately. |
| **Can a backup be restored by the documented procedure?** | **Yes (Verified in unit & chaos tests), provided writes are stopped and artifacts stay synchronized.** Stopping `agentforge` prevents concurrent writes during atomic `os.replace` by `scripts/db_restore.py`, and paired restoration of `agentforge-artifacts` preserves external patch integrity. Production host automated cron + off-site restore drills remain unprovisioned (`Pending Operator Action`). |

---

## 6. Safe Backup & Restore Procedures

### 1. Online Verified SQLite Backup (`scripts/db_backup.py`)
`backup_sqlite_database()` uses SQLite's read-only URI connection + `.backup()` API over WAL, runs `PRAGMA integrity_check`, captures per-table row counts, atomically moves the temp snapshot via `os.replace`, restricts POSIX mode to `0600`, and writes `<output>.sha256.json`.

**Host execution against Docker volume `agentforge-storage` (non-destructive `:ro` volume mount):**
```bash
TS=$(date -u +%Y%m%dT%H%M%SZ)
mkdir -p /secure/backups
docker run --rm --user 10001:10001 \
  -v agentforge-storage:/storage:ro \
  -v /secure/backups:/backups \
  agentforge:0.11.0 \
  python /app/scripts/db_backup.py \
    --source /storage/agentforge.db \
    --output "/backups/agentforge-${TS}.db"
```
Verify Wait/Exit: Wait for exit `0`? Wait — **Note on Image Contents:** Inspecting [`Dockerfile`](../Dockerfile) lines 41–44 shows `Dockerfile` copies `backend/`, `pyproject.toml`, and `README.md` into `/app`, **not** `scripts/`! Therefore, bind-mount `scripts/db_backup.py` read-only from the checked-out repository OR invoke `backup_sqlite_database` directly via `python -c`:
```bash
docker run --rm --user 10001:10001 \
  -v agentforge-storage:/storage:ro \
  -v /secure/backups:/backups \
  -v "$(pwd)/scripts:/scripts:ro" \
  agentforge:0.11.0 \
  python /scripts/db_backup.py \
    --source /storage/agentforge.db \
    --output "/backups/agentforge-${TS}.db"
```
Always confirm `"integrity_check": "ok"` and matching `table_counts` in the printed JSON and accompanying `.sha256.json`. Synchronize a snapshot of `agentforge-artifacts` and Keycloak PostgreSQL (`pg_dump -Fc`) in the same backup window.

### 2. Off-Host & Encrypted Backup Recommendations
- Encrypt every `.db`, `.sha256.json`, `agentforge-artifacts` archive, and Keycloak `.dump` client-side (e.g., `age`, `gpg`, or KMS envelope encryption) before uploading to off-server object storage (S3/R2/B2/GCS with separate IAM credentials). Never rely solely on local VM disks.

### 3. Safe Restore Procedure (`scripts/db_restore.py`)
1. **Stop backend write traffic** while preserving Docker volumes (never pass `-v`):
   ```bash
   docker compose -f docker-compose.prod.yml stop tls-proxy agentforge
   ```
2. **Capture an emergency pre-restore diagnostic copy** of the current DB if still readable.
3. **Verify & restore in one atomic step (`verify_sqlite_backup` + `.pre-restore.<ts>.bak`):**
   ```bash
   docker run --rm --user 10001:10001 \
     -v agentforge-storage:/storage \
     -v /secure/backups:/backups:ro \
     -v "$(pwd)/scripts:/scripts:ro" \
     agentforge:0.11.0 \
     python /scripts/db_restore.py \
       --backup /backups/agentforge-<TS>.db \
       --target /storage/agentforge.db
   ```
   Never pass `--allow-unverified-legacy` on valid manifest-backed backups. Notice `restore_sqlite_database()` verifies manifest schema, exact byte length, constant-time `hmac.compare_digest` SHA-256 match, pre-restore `integrity_check == "ok"`, creates `.pre-restore.<ts>.bak`, cleans stale `-wal`/`-shm` sidecars, writes via `os.replace`, enforces `0600` POSIX permissions, and re-runs `PRAGMA integrity_check`.
4. **Restore synchronized `agentforge-artifacts`** volume contents matching the same backup point-in-time.
5. **Start services and verify:** Run `docker compose -f docker-compose.prod.yml -f /etc/agentforge/docker-compose.secrets.yml up -d agentforge frontend tls-proxy` and check `/api/v1/ready`, `/api/v1/approval/requests/{id}/audit/verify`, and non-prod restore drills cleanly.

---

## 7. Recovery Objectives (*Proposed Targets — Not Proven SLAs*)
- **Proposed Target RPO:** `<= 6 hours` (6-hourly encrypted off-host snapshots + mandatory pre-upgrade snapshot).
- **Proposed Target RTO:** `<= 30 minutes` single-host backup/image rollback; `<= 2 hours` cold rebuild from off-host encrypted backups + pinned container images.
*(These targets have not been validated under automated production backup timers or live disaster-recovery failover exercises.)*
