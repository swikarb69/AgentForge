# Phase 5.17A.1 — Test Environment Isolation & Full-Suite Verification Report

- **Repository:** `D:\00. GITHUB\AgentForge`
- **Branch / Commit Before Phase 5.17A.1:** `main` at `f603d547c3bc7e4168ae5f9ebe7d0bbe92a0f139`

---

## 1. Isolation Architecture & Fail-Closed Guards Implemented

Scoped isolation controls were implemented without altering `.env`, weakening security defaults, or changing normal production behavior:

1. **Deterministic `.env` Opt-Out (`AGENTFORGE_DISABLE_DOTENV=1`):**
   - [`Settings.__init__`](../backend/app/core/config.py) skips reading `.env` when `AGENTFORGE_DISABLE_DOTENV` is truthy (`1`/`true`/`yes`) and `_env_file` was not passed explicitly. Child subprocesses inherit `os.environ` automatically, preventing `.env` leakage in multi-process tests while leaving normal dev/prod `.env` loading intact when unset.
2. **Fail-Closed Protected Database Guard (`AGENTFORGE_FORBIDDEN_DB_PATH`):**
   - Added [`is_forbidden_db_path()`](../backend/app/core/config.py) and enforced it inside [`resolve_vault_db_path()`](../backend/app/approval/artifact_vault.py) (protecting `SqliteArtifactVault`, `SqliteGovernanceStore`, `SqliteIdentityStore`, and `SqliteRateLimitStore`) and [`SqliteWorkflowStore.__init__()`](../backend/app/orchestration/storage.py), raising an exception before `sqlite3.connect()` if any path resolves to `D:\00. GITHUB\AgentForge\agentforge.db`.
   - [`tests/conftest.py`](../tests/conftest.py) enforces pre-test and post-test checks verifying `settings.DATABASE_URL` and `get_rate_limit_store().db_target` never resolve to `AGENTFORGE_FORBIDDEN_DB_PATH`.
3. **Configurable Repair & Generation Artifact Paths:**
   - Added `Settings.REPAIR_ARTIFACT_DIR` (`"agentforge-artifacts/repair"` default), wired [`LifecycleReconciler`](../backend/app/core/lifecycle_reconciler.py) and [`backend/app/orchestration/adapters.py`](../backend/app/orchestration/adapters.py) to honor `REPAIR_ARTIFACT_DIR` & `GENERATION_ARTIFACT_DIR`, and updated [`test_active_patch_fallback_resolution`](../tests/integration/test_subsystem_contracts.py) to write solely inside `tmp_path`.
   - Added regression tests [`test_dotenv_disable_and_forbidden_db_guard`](../tests/unit/test_config.py) proving both controls fail closed as intended.

---

## 2. Explicit Isolated Environment Configuration

During all Phase 5.17A.1 isolated test runs, the runner stripped real keys (`GEMINI_API_KEY`, `OPENAI_API_KEY`, `GITHUB_TOKEN`, `API_KEY`, `SECRET_KEY`, `EXECUTION_BROKER_AUTH_TOKEN`, `EXECUTION_BROKER_URL`, `OIDC_WEB_CLIENT_SECRET`, `OIDC_ISSUER_URL`, `AGENTFORGE_LIVE_INTEGRATION_TESTS`) and bound all writable paths inside `%TEMP%\af-517a1-suite-*`:

| Variable | Isolated Value |
|---|---|
| `AGENTFORGE_DISABLE_DOTENV` | `1` |
| `AGENTFORGE_FORBIDDEN_DB_PATH` | `D:\00. GITHUB\AgentForge\agentforge.db` |
| `ENVIRONMENT` | `development` |
| `AI_PROVIDER` / `GENERATION_PROVIDER` | `mock` |
| `STORAGE_BACKEND` / `API_KEY_AUTH_ENABLED` / `OIDC_ENABLED` | `memory` / `false` / `false` |
| `DATABASE_URL` | `sqlite:///<TMP>/isolated_app.db` |
| `RATE_LIMIT_DB_PATH` | `<TMP>/isolated_ratelimit.db` |
| `STORAGE_DIR` / `WORKSPACE_ROOT` / `TEMP` / `TMP` | `<TMP>/storage`, `<TMP>/workspaces`, `<TMP>/tmp` |
| `GENERATION_ARTIFACT_DIR` / `REPAIR_ARTIFACT_DIR` | `<TMP>/artifacts/generation`, `<TMP>/artifacts/repair` |

---

## 3. Reproducible Backend, Static, Frontend & Playwright Results

| Check | Exact Command / Scope | Outcome & Exact Counts |
|---|---|---|
| **Static Analysis & Lint** | `ruff check .`; `ruff format --check .`; `mypy backend/app`; `bandit -r backend/app -q` | Exit `0` across all `4` checks (`241` files formatted, `133` mypy files, `0` Bandit issues) |
| **Isolated Full Backend Run 1** | `python -m pytest -ra --tb=short` (via `run_isolated_suite.py`) | Exit `0` — **`1183 passed, 18 skipped`** in `179.01s` *(includes `8/8` live Docker sandbox isolation tests)* |
| **Isolated Full Backend Run 2** | `python -m pytest -ra --tb=short` (identical repeat) | Exit `0` — **`1183 passed, 18 skipped`** in `185.12s` *(deterministic 1:1 repeatability)* |
| **Accounted `18` Skips (Both Runs)** | Explicit skip breakdown | `13` `test_compose_broker_runtime.py` (`EXECUTION_BROKER_URL` unset), `4` live Gemini/OpenAI tests (`AGENTFORGE_LIVE_INTEGRATION_TESTS` unset), `1` Windows symlink privilege skip (`test_workspace_security.py:162`) |
| **Frontend Quality, Build & Unit Tests** | `Set-Location frontend; npm run typecheck; npm run lint; npm run format:check; npm run build; npm test` | Exit `0` — TypeScript, ESLint, Prettier, Vite prod build (`1,782` modules), & **`5 files / 18 tests`** passed (`6.86s`) |
| **Playwright Chromium E2E** | `AGENTFORGE_DISABLE_DOTENV=1` + `AGENTFORGE_FORBIDDEN_DB_PATH` + `npx playwright test` | Exit `0` — **`4 passed`** in `23.7s` (`governance.spec.ts` `1–18` + `real-backend.spec.ts` `1–12`) |
| **Frontend Dependency Audits** | `npm audit --omit=dev --json` vs `npm audit --json` | `--omit=dev`: **`0` prod vulnerabilities** (`14` deps); full `npm audit`: **`5` dev-tool advisories** (`@vitest/mocker` mod, `jsdom`/`parse5` high, `vitest`/`tinypool` critical) |
| **Before/After Preservation Digest** | `snapshot_state()` across both backend runs & post-Playwright check | **`preserved_identical: true`** (`agentforge.db` `245,760` B / `8dbdbd04...`, `.env` `289` B / `4443e634...`, `agentforge-artifacts/` `1,279` files / `52e3c970...`, `agentforge-workspaces/` `[]`, `7` running + `6` exited containers, `17` images, `10` networks, `11` volumes all unchanged) |
