# Phase 5.17A.2 — Database Path & Forbidden-Guard Audit

- **Repository:** `D:\00. GITHUB\AgentForge`
- **Audited Symbols:** `canonicalize_sqlite_target()`, `is_forbidden_db_path()`, `resolve_vault_db_path()`, `SqliteWorkflowStore`, `backup_sqlite_database()`, `restore_sqlite_database()`, and all application SQLite connections.

---

## 1. Complete Application SQLite Connection Inventory

| # | Source Module & Symbol | Purpose | Configuration Source | Guard Applied | Read-Only Mode Supported | Fallback Path Behavior |
|---|---|---|---|---|---|---|
| **1** | `backend/app/approval/artifact_vault.py` (`SqliteArtifactVault`) | Immutable patch bytes & evidence BLOBs | Explicit `db_path` -> `settings.STORAGE_BACKEND`/`ENVIRONMENT` -> `settings.DATABASE_URL` | **Yes** (`resolve_vault_db_path`) | No (RW store) | `:memory:` only in non-prod memory mode |
| **2** | `backend/app/approval/governance_store.py` (`SqliteGovernanceStore`) | Approval requests, audit hash chains, releases, ownership, service history | Explicit `vault` / `db_path` -> `resolve_vault_db_path` | **Yes** (`resolve_vault_db_path`) | No (RW store) | `:memory:` only in non-prod memory mode |
| **3** | `backend/app/approval/identity_store.py` (`SqliteIdentityStore`) | Users, `(issuer, subject)` links, repo ACLs, BFF sessions, PKCE states | Explicit `vault` / `db_path` -> `resolve_vault_db_path` | **Yes** (`resolve_vault_db_path`) | No (RW store) | `:memory:` only in non-prod memory mode |
| **4** | `backend/app/core/rate_limit.py` (`SqliteRateLimitStore`) | HTTP ingress & actor sliding/fixed-window rate-limit counters | Explicit `db_path` -> `settings.RATE_LIMIT_DB_PATH` -> `resolve_vault_db_path(None)` | **Yes** (`resolve_vault_db_path`) | No (RW counters) | `:memory:` only when `STORAGE_BACKEND=memory` & non-prod |
| **5** | `backend/app/core/service_history.py` (`init_service_history_schema` & helpers) | Generation, execution, debugging, review durable histories | Delegates DB connection creation to `SqliteGovernanceStore` | **Yes** (via `SqliteGovernanceStore` / `resolve_vault_db_path`) | No | None (shares GovernanceStore target) |
| **6** | `backend/app/orchestration/storage.py` (`SqliteWorkflowStore`) | Workflow runs, contexts, stages, optimistic concurrency | Explicit `db_path` -> `database_url` -> `settings.DATABASE_URL` | **Yes** (`is_forbidden_db_path` before connect) | No (RW store) | None (explicit `:memory:` only if passed) |
| **7** | `backend/app/core/db_maintenance.py` (`_inspect_sqlite_file`) | Offline/snapshot `PRAGMA integrity_check` & state digest | Explicit `db_path: Path` | N/A *(strict read-only)* | **Yes** (`file:...?mode=ro`, `uri=True`) | None |
| **8** | `backend/app/core/db_maintenance.py` (`backup_sqlite_database`) & `scripts/db_backup.py` | Online SQLite WAL backup & `.sha256.json` manifest | Explicit `source_db` (RO), `dest_db` (RW) | **Yes (Remediated)** (`is_forbidden_db_path(dest_db)`) | Source is `mode=ro` URI | None |
| **9** | `backend/app/core/db_maintenance.py` (`verify_sqlite_backup`) | Pre-restore SHA-256 & integrity verification | Explicit `backup_db: Path` | N/A *(strict read-only)* | **Yes** (`_inspect_sqlite_file`) | None |
| **10** | `backend/app/core/db_maintenance.py` (`restore_sqlite_database`) & `scripts/db_restore.py` | Atomic WAL-safe restore to `target_db` | Explicit `backup_db` (RO), `target_db` (RW) | **Yes (Remediated)** (`is_forbidden_db_path(target_db)`) | Source is `mode=ro` URI | None |

---

## 2. Independent Audit Findings & Fixes Implemented

1. **HIGH — SQLite URI / Percent-Encoding / Query-Param Guard Bypass (`is_forbidden_db_path`):**
   - *Before Fix:* `Path(resolved_path).resolve()` failed to recognize SQLite URI strings (`file:./agentforge.db?mode=rw`, `file:///D:/.../%20...#frag`), `sqlite://` URLs with `?query` parameters, and 4-slash Windows `sqlite:////D:/...` strings.
   - *Fix in [`config.py`](../backend/app/core/config.py):* Added `canonicalize_sqlite_target()`, which unwraps `sqlite:///` / `sqlite://`, parses `file:` URIs with `urlsplit` + `unquote` (dropping query/fragment), normalizes Windows `/X:/` drive prefixes, calls `expanduser()`, resolves via `Path(...).resolve(strict=False)` + `os.path.realpath()` + `os.path.normcase()`, and **never creates or opens the file**. `is_forbidden_db_path()` canonicalizes both the candidate and `AGENTFORGE_FORBIDDEN_DB_PATH` before comparison.
2. **MEDIUM-HIGH — Backup/Restore Write Paths & Full-URL Prefix Order:**
   - Added `is_forbidden_db_path()` checks on `dest_db` in `backup_sqlite_database()` and `target_db` in `restore_sqlite_database()` ([`db_maintenance.py`](../backend/app/core/db_maintenance.py)).
   - Added `is_forbidden_db_path(db_url)` before scheme-prefix checks in [`resolve_vault_db_path()`](../backend/app/approval/artifact_vault.py) and checked raw + stripped targets in [`SqliteWorkflowStore.__init__()`](../backend/app/orchestration/storage.py).

## 3. Limitations
- Direct third-party `sqlite3.connect(...)` calls written manually outside Application stores/maintenance utilities cannot be intercepted unless routed through AgentForge classes.
- Regression tests in [`test_config.py`](../tests/unit/test_config.py) verified relative paths, `..` traversals, forward/back slashes, Windows uppercase/lowercase drive/filename casing, `file:` opaque & authoritative URIs, `%20` URL encoding, `?mode=rw#frag`, `sqlite:///` / `sqlite:////` URLs, non-existent sentinel files, and `:memory:` exemptions (`file::memory:?cache=shared`).
