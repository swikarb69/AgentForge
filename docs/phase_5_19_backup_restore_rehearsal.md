# Phase 5.19 — Backup Integrity & Isolated Restore Rehearsal Report (Stage 3)

- **Repository:** `D:\00. GITHUB\AgentForge`
- **Target Backup Destination Documented:** `F:\AgentForgeBackups\` (verified absent prior to mission; never polluted with test artifacts; pre-existing scratch backup `agentforge.db.pre-4f.bak` untouched)
- **Live DB Preservation Verified:** `D:\00. GITHUB\AgentForge\agentforge.db` (`245,760` bytes, SHA-256 `8DBDBD04BF28BD33C7B8AA6B9BC885AF051BFE913D5A30944F5D1053A75F0554`) protected by `AGENTFORGE_FORBIDDEN_DB_PATH` throughout all rehearsals.

---

## 1. Automated Backup & Error-Handling Test Matrix (`tests/unit/test_phase5_19_backup_automation.py`)

| Scenario Tested | Mechanism Verified | Expected Result | Status |
|---|---|---|---|
| **Additive Unique Bundles** | Two consecutive calls to `run_automated_backup()` | Both `.afbak` bundles retained cleanly; first bundle never overwritten or pruned | **PASS** |
| **Duplicate Path Collision** | Explicit `output_bundle` pointing at existing `.afbak` | Raises `BackupAutomationError` (`exit_code=2`), existing bundle byte-identical | **PASS** |
| **Secret Non-Leakage** | Inspected stdout JSON, `backup-history.jsonl`, & `.meta.json` | Keyfile passphrase never appears in CLI args, logs, sidecars, or history | **PASS** |
| **Missing Source DB / Missing Key** | Invoked via `run_automated_backup()` & CLI `scripts/backup_automation.py` | Clean failure with exit code `2` (`EXIT_VALIDATION_ERROR`) | **PASS** |
| **Overlapping Backup Lock** | Held `_exclusive_backup_lock` while launching second run | Raises `BackupAutomationError` (`exit_code=3`, `EXIT_LOCK_CONFLICT`); stale dead-PID lock recovered safely | **PASS** |
| **Insufficient Disk Space** | Simulated low free bytes below threshold | Raises `BackupAutomationError` (`exit_code=4`, `EXIT_DISK_SPACE_ERROR`) | **PASS** |
| **Truncated Archive** | Truncated `.afbak` to 20 bytes before `verify_encrypted_backup_bundle()` | Fails closed (`Invalid encrypted backup bundle header`) | **PASS** |
| **Wrong Passphrase / Tampered Ciphertext** | Verified with wrong key file & flipped ciphertext byte | Fails closed (`invalid key or tampered ciphertext` / `InvalidTag`) | **PASS** |
| **Post-Backup Self-Verify Failure** | Simulated `verified=False` post-backup | Raises `BackupAutomationError` (`exit_code=5`, `EXIT_VERIFICATION_ERROR`) | **PASS** |
| **Archive Traversal Rejection & Secret Exclusion** | `../`, `./../`, `sub/../`, `\`, `/abs`, `.env` (`test_dr_backup_recovery.py`) | Unsafe archive members and `.env`/private keys rejected fail-closed | **PASS** |

---

## 2. Isolated End-to-End Restore Rehearsal Procedure & Evidence

1. **Isolation Guarantee:** Created unique pytest temporary sandbox directory (`tmp_path / isolated_live` and `tmp_path / isolated_restore_<ts>`), completely isolated from `D:\00. GITHUB\AgentForge\agentforge.db`, active Docker volumes (`agentforge-storage`), and `F:\AgentForgeBackups\`.
2. **Seeded Synthetic State:** Initialized `SqliteGovernanceStore`, `SqliteArtifactVault`, `SqliteIdentityStore`, granted explicit `org/repo` `write` ACL, stored `rehearsal.patch`, created approval request (`req`), and recorded `APPROVED` decision with SHA-256 `patch_hash` binding.
3. **Encrypted Backup Executed via CLI (`scripts/backup_automation.py`):** Output redacted JSON verifying `"verified": true`, `AES-256-GCM+PBKDF2-SHA256`, and `.meta.json` creation.
4. **Isolated Cold Restore Executed (`restore_encrypted_backup_bundle()`):**
   - Verified **`PRAGMA integrity_check == "ok"`** on restored SQLite database.
   - Verified populated `approval_requests >= 1` and `schema_migrations >= 1`.
   - Verified restored `artifacts/rehearsal.patch` matched original patch byte-for-byte.
   - Verified restored `ApprovalService.verify_audit_integrity(req.approval_id)` returned `(True, [])`.
5. **Cleanup Rule:** Pytest automatically sweeps `tmp_path` test artifacts inside `%TEMP%\pytest-of-swika\...`; zero pre-existing user files or real backups touched.
