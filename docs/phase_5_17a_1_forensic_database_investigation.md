# Phase 5.17A.1 — Forensic Database Investigation (`agentforge.db`)

- **Repository:** `D:\00. GITHUB\AgentForge`
- **Audited Baseline:** `main` at `f603d547c3bc7e4168ae5f9ebe7d0bbe92a0f139`
- **Target File Investigated:** `D:\00. GITHUB\AgentForge\agentforge.db`

---

## 1. Observed File Metadata & Read-Only SQLite Inspection

All inspection of `agentforge.db` in Phase 5.17A.1 was strictly **read-only** (`sqlite3.connect("file:.../agentforge.db?mode=ro", uri=True)` and PowerShell `Get-FileHash`). Zero writes, migrations, checkpoints, or repairs were performed on the original file.

| Attribute | Observed Value |
|---|---|
| **Path** | `D:\00. GITHUB\AgentForge\agentforge.db` |
| **File Size** | `245,760` bytes (`60` SQLite pages) |
| **SHA-256 (Phase 5.17A.1 Baseline & Post-Tests)** | `8dbdbd04bf28bd33c7b8aa6b9bc885af051bfe913d5a30944f5d1053a75f0554` *(unchanged across all runs)* |
| **CreationTime** | `12/26/2026 8:29:53 PM` |
| **LastWriteTime** | `12/30/2026 12:55:11 PM` |
| **SQLite `PRAGMA integrity_check`** | `ok` |
| **SQLite `PRAGMA foreign_key_check`** | `[]` (`0` violations) |
| **SQLite `PRAGMA journal_mode`** | `wal` *(sidecars `.db-shm` `32,768` B / `.db-wal` `0` B appeared when read-only WAL inspection opened `-shm` header at `21:50:36` without changing `.db` SHA-256 or mtime)* |
| **Schema Fingerprint SHA-256** | `112e18991f0f0156abcdbf1a381f5965418917f4bb94d983c759e94574ec2e37` |
| **`schema_migrations` (`5` rows)** | `v1..v3` (`2026-12-26T14:59:53Z`), `v4` (`2026-12-28T06:06:50Z`), `v5` (`2026-12-30T05:43:57.023920+00:00` = `11:13:57 AM IST`, predating Phase 5.17A) |
| **`identity_schema_migrations` (`3` rows)** | `v1..v2` (`2026-12-26T18:22:42Z`), `v3` (`2026-12-27T08:05:36.443619+00:00`) |
| **All `17` Application & Governance Tables** | **`0` rows** (`approval_audit_events`, `approval_requests`, `artifact_vault`, `bff_sessions`, `debugging_repair_attempts`, `debugging_repairs`, `execution_reports`, `external_identities`, `generation_history`, `identity_audit_events`, `oidc_auth_states`, `rate_limit_counters`, `release_executions`, `resource_ownership`, `review_reports`, `user_repository_permissions`, `users`) |

---

## 2. Root-Cause Execution Chain (`12:55:11 PM` Write Event)

Cross-referencing the Phase 5.17A full `pytest` log (`task-19922`: `12:49:07 PM` – `12:55:13 PM`), `backend/app/core/config.py`, `backend/app/core/rate_limit.py`, `tests/conftest.py`, `tests/unit/test_security_hardening.py`, and `tests/unit/test_telemetry.py` establishes the exact sequence:

1. **Default Configuration Resolution:** `Settings.DATABASE_URL` defaults to `"sqlite:///./agentforge.db"`, and developer `.env` contains `AI_PROVIDER`, `GEMINI_API_KEY`, `GEMINI_MODEL`, `API_KEY`, and `EXECUTION_BROKER_AUTH_TOKEN` — **without** overriding `DATABASE_URL` or `RATE_LIMIT_DB_PATH`.
2. **Test Mutation Without DB Path Override:** Tests near the tail of the suite — specifically `tests/unit/test_security_hardening.py` (lines `294`, `441`) and `tests/unit/test_telemetry.py::test_production_metrics_requires_auth_unless_opted_in` (line `225`, which ran at **`12:55:11 PM`**, two seconds before `task-19922` completed at `12:55:13 PM`) — temporarily set `settings.ENVIRONMENT = "production"` without overriding `settings.DATABASE_URL` or `settings.RATE_LIMIT_DB_PATH`.
3. **Middleware SQLite Store Initialization & Counter Write:** When `TestClient(app)` handled authenticated requests (`GET /api/v1/workflows`, `GET /api/v1/metrics` returning HTTP `200`), `ActorRateLimitMiddleware` invoked `get_rate_limit_store()` -> `_resolve_rate_limit_db_target(None)`. Because `settings.is_production` was temporarily `True`, `resolve_vault_db_path(None)` resolved to **`./agentforge.db`**. `SqliteRateLimitStore` opened `D:\00. GITHUB\AgentForge\agentforge.db` **read-write**, executed `CREATE TABLE IF NOT EXISTS rate_limit_counters`, and ran `INSERT INTO rate_limit_counters ... ON CONFLICT DO UPDATE` — updating the OS `LastWriteTime` to `12:55:11 PM`.
4. **Teardown Deletion:** Immediately on test exit, `tests/conftest.py::_isolate_rate_limit_counters()` ran `reset_rate_limit_store()` -> `SqliteRateLimitStore.reset()`, executing `DELETE FROM rate_limit_counters`, leaving `rate_limit_counters` at **`0` rows** when the test suite finished.
5. **Secondary Unisolated Artifact Leakage Identified:** During Phase 5.16–5.17A, unisolated test runs without `GENERATION_ARTIFACT_DIR` / `REPAIR_ARTIFACT_DIR` overrides also wrote synthetic `.patch` files into `D:\00. GITHUB\AgentForge\agentforge-artifacts\` (`1,253` -> `1,279` files).

**Classification:** **(B) + (D)** — Read-write SQLite rate-limiter initialization & transient `rate_limit_counters` insert/delete caused by unit tests toggling `settings.ENVIRONMENT = "production"` without isolating `DATABASE_URL` / `RATE_LIMIT_DB_PATH` or blocking default DB resolution. **NOT** a schema migration (`v5` timestamp was already `05:43:57 UTC` = `11:13:57 AM IST`).

---

## 3. Epistemic Distinction: What Is Proven vs. What Cannot Be Proven

| Claim Category | Statement |
|---|---|
| **Proven (Post-5.17A State & Cause)** | Current `agentforge.db` passes `PRAGMA integrity_check == "ok"`, has `0` FK violations, holds `0` rows in all `17` data tables, has `schema_migrations` up to `v5` (`05:43:57 UTC` before 5.17A), and remained bit-identical (`8dbdbd04...`, `12:55:11 PM`) throughout all Phase 5.17A.1 runs. Exact middleware code paths (`rate_limit.py` + `conftest.py` + `test_telemetry.py`) explain the `12:55:11 PM` timestamp change. |
| **Evidence Strongly Indicates** | The Phase 5.17A `pytest` run only opened `agentforge.db` for ephemeral `rate_limit_counters` creation/deletion and did not alter governance, approval, vault, workflow, or identity tables (`0` rows and older migration timestamps). |
| **Cannot Retrospectively Verify (`G-07: PARTIAL`)** | Because Phase 5.17A did not record a pre-execution SHA-256 hash or consistent snapshot of `agentforge.db` prior to `12:55:11 PM`, **strict byte-for-byte identity against the pre-5.17A historical binary state cannot be mathematically proven retrospectively**. |
