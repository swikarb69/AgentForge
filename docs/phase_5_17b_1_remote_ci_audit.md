# Phase 5.17B.1 — Remote CI & Linux/Windows Parity Audit

- **Repository:** `D:\00. GITHUB\AgentForge` (`swikarb69/AgentForge`)
- **Branch:** `main`
- **Audited Commit Baseline:** `567f83746167c69085876ea0a496ea0f159322ad`
- **Remote Tracking Head (`origin/main`):** `93b3fdf9a6d8f134016cb2a5b68b3db290957a03` (`15` local commits ahead prior to committing Phase 5.17B.1 docs)
- **Verdict:** **READY FOR EXPLICIT REMOTE PUSH AUTHORIZATION** *(Remote CI has NOT executed on `567f8374` or any commit after `93b3fdf9`; pushing requires explicit user authorization.)*

---

## 1. Remote GitHub Actions Baseline (Read-Only Evidence)

Read-only inspection of `https://api.github.com/repos/swikarb69/AgentForge/actions/runs` confirms:

| Run ID | Commit SHA (Prefix) | Workflow | Status | Conclusion | Created (UTC) |
|---|---|---|---|---|---|
| `52506889375` | `93b3fdf9a6d8` | AgentForge CI/CD Pipeline | `completed` | `success` | `2026-12-29T11:04:10Z` |
| `52503355239` | `43723212fced` | AgentForge CI/CD Pipeline | `completed` | `failure` | `2026-12-29T10:42:15Z` |
| `52363342349` | `186f07cbc6b8` | AgentForge CI/CD Pipeline | `completed` | `success` | `2026-12-28T18:57:36Z` |
| `52358927411` | `3ffef0de5396` | AgentForge CI/CD Pipeline | `completed` | `success` | `2026-12-28T18:32:15Z` |
| `52148848788` | `f437788bdc5f` | AgentForge CI/CD Pipeline | `completed` | `success` | `2026-12-27T17:59:14Z` |
| `51968847968` | `b03b34b5968c` | AgentForge CI/CD Pipeline | `completed` | `success` | `2026-12-26T15:33:38Z` |

### Key Finding
- **Zero remote CI runs exist for local commits after `93b3fdf9a6d8`.**
- Local `main` contains **`15` unpushed commits** (`Phases 5.13` through `5.17B.0`, ending at `567f83746167c69085876ea0a496ea0f159322ad`). Remote CI proof cannot be claimed until an explicitly authorized push executes `.github/workflows/ci.yml` on GitHub-hosted `ubuntu-latest` runners.

---

## 2. `.github/workflows/ci.yml` Structure & Security Review

Audited `.github/workflows/ci.yml` (`432` lines) and `.github/scripts/publish_test_summary.py` (`51` lines):

- **Permissions & Triggers:** Top-level `permissions: contents: read`; triggers on `push` and `pull_request` for branches `[main, develop]`. No `pull_request_target`, no write tokens, and no external deployment credentials.
- **Jobs Executed (`9` Ubuntu `ubuntu-latest` jobs; Python `3.13`, Node.js `24`):**
  1. `lint-and-format` — `ruff check .` and `ruff format --check .`
  2. `type-check` — `mypy backend/app`
  3. `security-scan` — `bandit -r backend/app -q` and `pip-audit --desc`
  4. `test-suite` — `pytest --cov=backend/app --cov-fail-under=80` (ignores `tests/integration/test_docker_runtime_isolation.py` and `tests/integration/test_compose_broker_runtime.py`, which execute in dedicated jobs below)
  5. `runtime-isolation` — Runs `tests/integration/test_docker_runtime_isolation.py` against the built sandbox image on Ubuntu Docker
  6. `broker-compose-e2e` — Spins an ephemeral Compose stack (`docker-proxy`, `execution-broker`, `agentforge`) using ephemeral CI-generated secrets, exports `FAIL_IF_SKIPPED=true`, runs `tests/integration/test_compose_broker_runtime.py`, and tears down with `docker compose down -v`
  7. `frontend-quality` — Clean `npm ci` (implicitly via Node 24 in `frontend/`), `typecheck`, `lint`, `format:check`, `vitest run`, `vite build`, and Playwright Chromium E2E (`npx playwright test`) with Python 3.13 + backend test dependencies installed for `real-backend.spec.ts`
  8. `compose-and-config-validation` — Validates Compose configuration and runs `nginx -t` inside pinned `nginx:1.27-alpine@sha256:65645c7bb6a0661892a8b03b89d0743208a18dd2f3f17a54ef4b76fb8e2f2a10` using a disposable CI TLS certificate, `/run` + `/var/cache/nginx` tmpfs mounts, and read-only config/cert mounts
  9. `container-build` — Validates Docker builds for the platform images using `docker/setup-buildx-action`

### Skipped Tests & CI Conditional Behavior
- `tests/integration/test_docker_runtime_isolation.py` and `tests/integration/test_compose_broker_runtime.py` are intentionally excluded from `test-suite` and isolated into `runtime-isolation` and `broker-compose-e2e` (`FAIL_IF_SKIPPED=true` ensures broker E2E cannot silently skip in CI).
- Live Gemini / OpenAI API tests stay skipped unless `AGENTFORGE_LIVE_INTEGRATION_TESTS=true` with external API credentials, avoiding secret exposure or non-deterministic cloud quota dependencies in CI.
- **Gap Noted:** `compose-and-config-validation` tests `docker-compose.prod.yml` with dummy HTTPS/TLS variables, but does **not** currently execute an extra config validation pass combining `-f docker-compose.prod.yml -f deploy/secrets/docker-compose.secrets.example.yml config -q` (verified locally with exit code `0` during Phase 5.17B.1).

---

## 3. Environment & Secret-Input Expectations (`CI` vs `Production`)

| Control / Input | GitHub Actions CI Runner Behavior | Production Requirement (`docker-compose.prod.yml`) |
|---|---|---|
| `.env` presence | Not checked into Git; runner starts clean without local `.env` | External secret files or injected runtime env vars; local `AGENTFORGE_DISABLE_DOTENV=1` closes Windows `.env` parity gap |
| `OIDC_ISSUER_URL`, `APP_PUBLIC_BASE_URL`, `CORS_ORIGINS`, `TLS_CERT_PATH`, `TLS_KEY_PATH` | Supplied as dummy HTTPS values + disposable cert solely during `compose-and-config-validation` | Mandatory fail-closed (`:?` Compose error if unset, confirmed locally with exit code `1` when omitted) pointing to real HTTPS domain, Keycloak issuer, and trusted CA cert/key |
| `EXECUTION_BROKER_HMAC_SECRET`, `SECRET_KEY` | Ephemeral per-job random strings inside `broker-compose-e2e` | Managed secret files via `/run/secrets/*` overlay (`deploy/secrets/docker-compose.secrets.example.yml`) |
| `GEMINI_API_KEY` / LLM Keys | Absent (`AI_PROVIDER=mock` in CI tests) | External secret file or secret store on production host |

---

## 4. Windows Development Host vs Ubuntu Linux CI Parity

Phase 5.17B.1 executed isolated local verification checks on the Windows 11 host (`AGENTFORGE_DISABLE_DOTENV=1`, `AGENTFORGE_FORBIDDEN_DB_PATH=D:\00. GITHUB\AgentForge\agentforge.db`, `%TEMP%` DB/artifact/workspace dirs):

| Check Dimension | Windows 11 Local Result (Current) | Ubuntu Linux CI / Linux Host Behavior | Parity Assessment |
|---|---|---|---|
| **Backend Static Analysis (`ruff`, `mypy`, `bandit`)** | `ruff check .` (`0`), `ruff format --check .` (`241` files, `0`), `mypy backend/app` (`133` files, `0`), `bandit -r backend/app -q` (`0`) | Identical commands run in `lint-and-format`, `type-check`, `security-scan` | **Full parity** |
| **Isolated Security & Contract Pytest** | `83 passed` in `39.47s` (`test_config.py`, `test_subsystem_contracts.py`, `test_docker_runtime_isolation.py`, `test_rate_limiting.py`, `test_phase5_15_migration_backup_hardening.py`) | Executed across `test-suite` (`>=80%` coverage), `runtime-isolation`, and `broker-compose-e2e` | **High parity**; broker Compose E2E requires Linux/CI run |
| **Workspace Symlink Escape Test** | `tests/unit/test_workspace_security.py`: `20 passed, 1 skipped` (`0.26s`); `test_validate_workspace_path_detects_symlink_escape` skips when Windows lacks elevated symlink privilege | Executes symlink creation and escape rejection without privilege skip on `ubuntu-latest` | **Linux CI closes Windows skip** |
| **Frontend Quality & Unit Tests** | `npm ci --dry-run` (`0`), `typecheck` (`0`), `lint` (`0`), `format:check` (`0`), `vitest run` (`5` files / `18` tests passed, `6.25s`), `vite build` (`0`) | Executed natively in `frontend-quality` on Node `24` / `ubuntu-latest` | **Full parity** |
| **Playwright E2E (`real-backend.spec.ts` + `governance.spec.ts`)** | `4 passed` (`21.9s`) under `AGENTFORGE_DISABLE_DOTENV=1` | Executed in `frontend-quality` with Linux Python 3.13 + Playwright Chromium | **High parity** |
| **POSIX File Permissions & UID `101`/`10001` ACLs** | Not natively enforceable on Windows NTFS bind mounts | Real POSIX `0440`/`0600`/`0640` key/secret permissions, `nginx -t` file readability as UID `101`, backend UID `10001` | **Linux-only enforcement** (must verify on CI & target Linux host) |
| **Compose Prod + Secrets Config Validation** | `docker-compose.yml + frontend` (`0`); `docker-compose.prod.yml` fail-closed without vars (`1`), passes with HTTPS/TLS vars (`0`) and with `deploy/secrets/docker-compose.secrets.example.yml` (`0`) | CI currently tests `docker-compose.prod.yml`; adding the `secrets` overlay check is recommended in the CI Remediation Plan | **Verified locally; minor CI enhancement pending** |
