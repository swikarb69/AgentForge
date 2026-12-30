# AgentForge — Production Backup, Recovery & Rollback Plan

**Status Legend:** SQLite Backup/Verify/Restore Tools = **Implemented & Unit-Tested** (`db_maintenance.py`, `scripts/db_backup.py`, `scripts/db_restore.py`) | Production Backup Automation & Off-Server Storage = **Pending Operator Provisioning**

---

## 1. Recovery Objectives *(Proposed Operational Targets — Not Proven SLAs)*
- **Proposed Target RPO (Recovery Point Objective):** `<= 6 hours` (via scheduled 6-hourly database snapshots + pre-change manual backups) — `0` transaction loss within active SQLite WAL during online backups; not yet automated in production.
- **Proposed Target RTO (Recovery Time Objective):** `<= 30 minutes` for single-host database + container image rollback using verified backups; `<= 2 hours` for full cold server rebuild from off-server encrypted backups + pinned container images. *(Unproven until automated backups and live recovery drills run in production.)*

> [!IMPORTANT]
> **Backup Manifest Boundary:** `scripts/db_backup.py` manifests (`.sha256.json`) cover ONLY `agentforge.db`. External `.patch` files under `agentforge-artifacts/` (`generation/`, `repair/`) and external Keycloak PostgreSQL dumps must be backed up and restored alongside `agentforge.db`; see [database_operations_runbook.md](database_operations_runbook.md).

---

## 2. Backup Scope, Schedule & Retention

*Never back up plaintext API keys, client secrets, or TLS private keys inside unencrypted backup archives; manage secret restoration from your external KMS/secrets manager.*

| Asset | Backup Method | Recommended Schedule | Minimum Retention | Storage Encryption & Off-Server Target |
|---|---|---|---|---|
| **AgentForge SQLite DB (`agentforge.db`)** | Online WAL-consistent [`scripts/db_backup.py`](../scripts/db_backup.py) (emits `.db` + `.sha256.json` manifest) | Every **6 hours** + mandatory pre-upgrade snapshot | 14 days hourly/daily, 90 days weekly | Encrypt archive (`age` / `gpg --symmetric` / KMS SSE) before upload to off-server S3/B2/GCS bucket |
| **External Keycloak PostgreSQL DB** | Logical consistent `pg_dump -Fc` (`keycloak` DB) synchronized cleanly alongside AgentForge backup window | Every **6 hours** + pre-realm/upgrade change | 14 days daily, 90 days weekly | Encrypted at rest + uploaded off-server; verify dump list (`pg_restore --list`) |
| **Artifact Storage (`agentforge-artifacts`)** | Incremental `rsync` / `tar` snapshot of immutable patch/generation artifacts | Daily + pre-upgrade | 30 days (aligned with audit retention) | Encrypted off-server object storage |
| **Workspace Data (`agentforge-workspaces`)** | Policy-governed: ephemeral/sandbox workspaces do **not** require long-term backup; only back up persistent cloned source workspaces if configured with local uncommitted work (none in normal approval flow) | Daily (if holding state) or excluded (`retention=3600s`) | 7 days max (avoid stale repo drift) | Exclude `.env` / secrets patterns automatically |
| **Non-Secret Stack Config** | Git commit tag/SHA + sanitized rendered config metadata (Docker image digests, redacted `.env` variable names only) | Per release change | Forever (Git + encrypted release archive) | **Zero plaintext secrets** in Git or config backups |

---

## 3. Online Backup & Integrity Verification Commands

1. **Create Verified AgentForge SQLite Backup:**
   *(Runs safely while `agentforge` is online using SQLite's online `.backup()` API over WAL; copy from Docker volume or run via transient container mounting `agentforge-storage:ro` and backup volume RW):*
   ```bash
   python scripts/db_backup.py \
     --source /path/to/agentforge.db \
     --output "/secure/backups/agentforge-$(date -u +%Y%m%dT%H%M%SZ).db"
   ```
   Verify JSON output contains `"integrity_check": "ok"`, valid `"sha256"`, non-zero `"size_bytes"`, and `"table_counts"`, and ensure `.sha256.json` stays alongside `.db`.

2. **Pre-Restore Verification (`verify_sqlite_backup`, fail-closed on missing/tampered manifest):**
   `scripts/db_restore.py` automatically verifies `.sha256.json` via `hmac.compare_digest`, exact file size, `integrity_check == "ok"`, and creates a `.pre-restore.<timestamp>.bak` safety snapshot before swapping the target database. Never pass `--allow-unverified-legacy` for modern backups.

---

## 4. Restore Drill & Production Rollback Procedures (`Pending Automation`)

- **Monthly Restore Test (Mandatory in Isolated Test Directory):**
  1. Pull latest encrypted off-server backup + `.sha256.json` to an isolated non-production test path.
  2. Decrypt backup and restore into a **temporary test path** using `scripts/db_restore.py --backup ... --target /tmp/drill/agentforge.db`.
  3. Run read-only SQLite `PRAGMA integrity_check` and row-count comparison against manifest `table_counts`, then shred `/tmp/drill/`.
- **Production Emergency Rollback Procedure:**
  1. Stop ingress (`agentforge-tls-proxy`) and backend (`agentforge`) while keeping volumes intact (never run `docker compose down -v`).
  2. Capture a post-incident diagnostic copy of `agentforge.db` via `scripts/db_backup.py`.
  3. Restore verified pre-cutover `.db` + `.sha256.json` with `scripts/db_restore.py`.
  4. Revert `docker-compose.prod.yml` image references to recorded prior immutable digest IDs (`sha256:...`).
  5. Restart services and verify `/api/v1/health`, `/api/v1/ready`, login flow, and `/api/v1/approval/requests/{id}/audit/verify`.
