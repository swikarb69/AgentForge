# Phase 5.17A.2 — Verification & Regression Gate Matrix

- **Audited Head Before Fix:** `50dc586ee3f43a3e8eb9b03e970c7dff5a2b88e7` (`main`)
- **Statuses Used:** `PASS`, `PARTIAL`, `FAIL`, `NOT_VERIFIED`, `NOT_APPLICABLE`
- **Gate Totals:** **`25 PASS`**, **`0 PARTIAL`**, **`0 FAIL`**, **`0 NOT_VERIFIED`**, **`0 NOT_APPLICABLE`** (**`25` gates**)

---

| Gate ID | Requirement | Status | Observed Evidence |
|---|---|---|---|
| **G-01** | Correct baseline | `PASS` | Confirmed `D:\00. GITHUB\AgentForge`, `main`, HEAD `50dc586ee3f43a3e8eb9b03e970c7dff5a2b88e7`, parent `f603d547c3bc7e4168ae5f9ebe7d0bbe92a0f139` |
| **G-02** | Existing Git state preserved | `PASS` | Only intended Phase 5.17A.2 files changed; untracked `phase_5_14_persistence_audit.md` and `production_readiness_assessment.md` preserved |
| **G-03** | Existing `.env` preserved | `PASS` | `289` B, `12/29/2026 12:06:20 AM`, SHA-256 `4443e63481daaaf7d48cbad24d57dde4285bbb49f69dca77133e3057cb6250a0` unchanged before/after |
| **G-04** | Existing database preserved | `PASS` | `agentforge.db` (`245,760` B, `12/30/2026 12:55:11 PM`, SHA-256 `8DBDBD04BF28BD33C7B8AA6B9BC885AF051BFE913D5A30944F5D1053A75F0554`) unchanged across all runs |
| **G-05** | Dotenv default compatibility | `PASS` | Verified `.env` loads identically when `AGENTFORGE_DISABLE_DOTENV` is absent or `""`/`0`/`false`/`False`/`no`/`off` |
| **G-06** | Dotenv opt-out correctness | `PASS` | Verified `1`/`true`/`TRUE`/`yes`/`on` skip `.env`, preserve explicit env vars, and invalid values raise `ValueError` fail-closed |
| **G-07** | Subprocess environment correctness | `PASS` | Verified child Python subprocesses inherit `AGENTFORGE_DISABLE_DOTENV` & `AGENTFORGE_FORBIDDEN_DB_PATH` cleanly without reading `.env` |
| **G-08** | Database connection map complete | `PASS` | Documented all `10` SQLite connection sites/callers across approval, orchestration, rate limiting, service history, and `db_maintenance` |
| **G-09** | Forbidden DB path guard complete | `PASS` | Enforced across `resolve_vault_db_path`, `SqliteWorkflowStore`, `SqliteRateLimitStore`, `SqliteArtifactVault`, `SqliteGovernanceStore`, `SqliteIdentityStore`, `backup_sqlite_database`, and `restore_sqlite_database` |
| **G-10** | Path alias and bypass resistance | `PASS` | Fixed URI/percent-encoding/query-param gap (`canonicalize_sqlite_target`); verified relative, `..`, slashes, case, `file:` URI, `%20`, `?mode=rw`, `sqlite:////`, and non-existent sentinel checks |
| **G-11** | Artifact directory compatibility | `PASS` | Legacy defaults intact; fixed `PatchBuilder` import-time freeze & removed cross-env fallback in `adapters.py`; verified `49/49` focused tests |
| **G-12** | Artifact path traversal resistance | `PASS` | Added ID traversal (`..`, `/`, `\`, `:`, `\x00`) & symlink containment checks in `PatchBuilder.save_artifact`, `_safe_artifact_file_path`, and `_write_patch_atomically` |
| **G-13** | Lifecycle cleanup scope | `PASS` | Verified `LifecycleReconciler` skips symlinks, quarantines only inside `quarantine_dir`, respects `WORKSPACE_ROOT` (`20/20` chaos tests passed) |
| **G-14** | Patch integrity preserved | `PASS` | Vault immutability & exact UTF-8 SHA-256 verification preserved end-to-end |
| **G-15** | Configuration compatibility | `PASS` | Pydantic Settings, `*_FILE` loading, env precedence, and production Compose vars preserved cleanly |
| **G-16** | Production security configuration preserved | `PASS` | Production OIDC enforced, zero browser tokens, zero static API key fallback in OIDC prod, zero dev fallback |
| **G-17** | Test quality adequate | `PASS` | Adversarial alias/URI, invalid-boolean dotenv, subprocess, dynamic `PatchBuilder`, cross-dir isolation, and traversal tests added; no assertions weakened |
| **G-18** | Security invariants preserved | `PASS` | `AUTO_MERGE_ALLOWED=false`, `HOST_EXECUTION_FALLBACK_ALLOWED=false`, SoD, broker auth, ACLs, Keycloak OIDC/PKCE/BFF/CSRF all verified intact |
| **G-19** | Backend full suite passes | `PASS` | Isolated Run 1: `1183 passed, 18 skipped`, `0` failed in `183.38s` (`preserved_identical: true`); earlier concurrent run had `1` `10s` Docker startup timeout during `pip-audit` documented honestly |
| **G-20** | Backend repeat suite passes | `PASS` | Isolated Run 2: `1183 passed, 18 skipped`, `0` failed in `185.07s` (`preserved_identical: true`) |
| **G-21** | Frontend checks pass | `PASS` | `typecheck`, `lint`, `format:check`, Vite build (`1,782` modules), & Vitest (`18/18`) passed; `npm audit --omit=dev` `0` prod vulns (`5` dev-tool advisories in Vitest/jsdom documented separately) |
| **G-22** | Playwright passes | `PASS` | `4/4` Chromium E2E tests passed (`19.3s`) under `AGENTFORGE_DISABLE_DOTENV=1` + `AGENTFORGE_FORBIDDEN_DB_PATH` |
| **G-23** | Static checks pass | `PASS` | `ruff check`, `ruff format --check` (`241` files), `mypy backend/app` (`133` files), `bandit -r backend/app -q`, `git diff --check`, & prod container `pip-audit` (`41` pkgs, `0` vulns) exited `0` |
| **G-24** | Docker and existing infrastructure preserved | `PASS` | `7` running + `6` exited containers, `17` images, `10` networks, `11` volumes, `agentforge-artifacts` (`1,279` files), `agentforge-workspaces` (`[]`) unchanged |
| **G-25** | Documentation complete | `PASS` | All five Phase 5.17A.2 audit documents created and linked cleanly in `README.md` |
