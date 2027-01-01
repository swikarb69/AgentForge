# AgentForge — SBX-5.2 Remediation & Live Stage G Acceptance Report

**Date:** 2027-01-01  
**Repository:** `D:\00. GITHUB\AgentForge`  
**Branch:** `main` (Baseline HEAD: `eeaaab91bd5bd892f51a9b00dbb05f23e55dcc21`)  
**Scope:** Authorized `SBX-5.2` sandbox image remediation and controlled live Stage G verification (`0` pushes, `0` tags, `0` Docker/volume/backup pruning)

---

## 1. Executive Verdicts

| Acceptance Gate | Final Verdict | Basis |
|---|---|---|
| **`SBX-5.2` Sandbox Remediation** | **`PASS`** | Rebuilt `agentforge-sandbox:latest` with pinned `pytest==9.0.2` and `ruff==0.15.1` + read-only `/tmp` cache dirs & `PYTHONPATH=/sandbox/workspace` (`USER sandboxuser`, UID `10001`), verified isolated & live. |
| **Phase 5.2 Stage G Live Verification** | **`PASS`** | Authenticated Keycloak OIDC PKCE S256 login (`iso_requester`), CSRF/Origin `403`, repo ACL `403`, broker + two-layer proxy dispatch, real `pytest` execution (`1 passed in 0.02s`, `exit_code=0`), SQLite persistence (`exec-ca4a1ce52158`), API retrieval (`200`), anonymous/post-logout denial (`401`), and ephemeral workspace/container cleanup all demonstrated live. |

---

## 2. SBX-5.2 Root Cause & Exact Remediation

- **Root Cause:** `PROFILE_COMMAND_MAP` in [policy.py](../backend/app/execution/policy.py#L66-L69) dispatches `pytest -q` (`PYTHON_UNIT_TESTS`) and `ruff check .` (`PYTHON_QUALITY_CHECKS`), whereas [sandbox/Dockerfile](../sandbox/Dockerfile) previously installed only `git`, `build-essential`, and `curl`, omitting `pytest` and `ruff` (`exec: "pytest": executable file not found in $PATH`) and lacking `PYTHONPATH=/sandbox/workspace` + `/tmp` cache redirection inside `--read-only` containers.
- **Exact Remediation ([sandbox/Dockerfile](../sandbox/Dockerfile)):**
  - Base image preserved: `python:3.13-slim@sha256:8ecf205d1da0963036b80808e1d91b2a92c6eb305ecf9e663b5b4934e33d0f1f`.
  - Added pinned dependencies: `pytest==9.0.2`, `ruff==0.15.1` (`--no-cache-dir`, matching repository `pyproject.toml` constraints `pytest>=8.3.0`, `ruff>=0.7.0`).
  - Added non-root read-only compatibility environment variables: `HOME=/tmp`, `RUFF_CACHE_DIR=/tmp/.ruff_cache`, `PYTHONPATH=/sandbox/workspace`, and ensured `/sandbox/workspace` ownership (`sandboxuser:sandboxuser`, UID `10001`).
  - Security controls preserved unchanged: `USER sandboxuser` (`10001:10001`), `--cap-drop ALL`, `--read-only`, `--network none`, `no-new-privileges:true`, broker `HMAC` auth, and two-layer Docker socket proxy policy.
  - Added regression test [test_sbx52_sandbox_image.py](../tests/unit/test_sbx52_sandbox_image.py).

---

## 3. Sandbox Image IDs, Hardening & Isolated Evidence

| Image Reference | Immutable ID / Digest | Notes |
|---|---|---|
| **Previous Image (Rollback Preserved)** | `agentforge-sandbox:pre-sbx52-rollback` (`sha256:f9db5a25bfef48617a212ef6d4ac5603603efa21e78648a790a6394792431af1`) | Retained untouched on host (`0` deletions) |
| **Remediated Image** | `agentforge-sandbox:latest` (`sha256:9edb581a0f02aa14a51176bd7ab8329794bdc68d5e584379093cb8ff499f3549`) | `USER=sandboxuser`, `Python 3.13.18`, `pytest 9.0.2`, `ruff 0.15.1` |

- **In-Container Security & Smoke Validation (`--user 10001:10001 --cap-drop ALL --read-only --tmpfs /tmp:rw,noexec,nosuid,size=64m --network none`):**
  - `id`: `uid=10001(sandboxuser) gid=10001(sandboxuser)`
  - `CapEff`: `0000000000000000`
  - Read-only rootfs check: `RO_ENFORCED=OK` (`touch /ro_check` failed)
  - Smoke `pytest`: `0 . [100%] 1 passed in 0.02s`
  - Smoke `ruff check`: `0 All checks passed!`
- **Isolated Static & Backend Regression Validation:**
  - `ruff format --check`: `138 files already formatted` (`FMT_EC=0`)
  - `ruff check`: `All checks passed!` (`RUFF_EC=0`)
  - `mypy`: `Success: no issues found in 138 source files` (`MYPY_EC=0`)
  - `bandit`: `0` findings (`BANDIT_EC=0`)
  - Isolated execution/broker/proxy/isolation/history suite (`9` files, `AGENTFORGE_DISABLE_DOTENV=1` + temp DB): **`320 passed in 12.83s`** (`SBX_PYTEST_EC=0`)

---

## 4. Controlled Live Stage G Verification Evidence

- **Authentication & Authorization Checks (`https://localhost:3443` / `https://localhost:18445`):**
  - Reset **only** isolated test identity `iso_requester` in Keycloak realm `agentforge` with a transient 24-character random password kept strictly in Python RAM and cleared immediately after login (`iso_admin` `created_date=1798486116237` and `kc_iso_admin` `created_date=1798485276201` untouched).
  - `/api/v1/ready`: `200` (`docker_sandbox: available=True, mode=broker, fallback_allowed=False`).
  - OIDC PKCE `S256` flow -> BFF `GET /api/v1/auth/session` `200` (`username=iso_requester`, `HttpOnly; Secure` session cookie).
  - `GET /api/v1/repositories`: `200` (`['/app/agentforge-workspaces/iso-synth-repo']`).
  - Security denials (`403`): missing CSRF `403`, untrusted `Origin: https://evil.example.com` `403`, unauthorized repository `/app/agentforge-workspaces/unauthorized-repo` `403`.
- **Live Sandboxed Execution & Retrieval (`POST /api/v1/execution/create`):**
  - **Execution ID:** **`exec-ca4a1ce52158`**
  - **Status / Exit Code:** `completed`, `exit_code = 0`, `patch_applied = True`, `tests_executed = True`, `verification_passed = True`, `ws_cleaned_up = True`
  - **Test Summary & Actual `pytest` Output:** `{'total': 1, 'passed': 1, 'failed': 0, 'skipped': 0, 'errors': 0}` (`'.                                                                        [100%]\n1 passed in 0.02s'`)
  - **API Retrieval:** `GET /api/v1/execution/reports/exec-ca4a1ce52158` -> **`200`**, `GET /api/v1/execution/summaries` -> **`200`**, anonymous & post-logout `GET` -> **`401`**, `POST /api/v1/auth/logout` -> **`200`**.
  - **Cleanup Verification:** Zero orphan `agentforge-sbx-*` containers, zero leftover `ws-*` workspaces, zero `agentforge-ws-*` orphan volumes.

---

## 5. Database Integrity, Table Diffs & Runtime Invariants

Live SQLite `/app/agentforge-storage/agentforge.db` (`PRAGMA integrity_check = ok` before & after Phase 3):

| Table | Before Phase 3 | After Phase 3 | Explanation |
|---|---:|---:|---|
| `execution_reports` | `4` | `5` | Added **`exec-ca4a1ce52158`** (`completed`, `verification_passed=1`) |
| `resource_ownership` | `13` | `14` | Added `'execution'` ownership for `usr_3e543900e7e3956023888575` on `/app/agentforge-workspaces/iso-synth-repo` |
| `oidc_auth_states` | `23` | `24` | Single-use PKCE login state consumed (`+1`) |
| `identity_audit_events` | `51` | `54` | `auth_succeeded`, `permission_denied` (`403` tests), `logout` events (`+3`) |
| `rate_limit_counters` | `19` | `5` | Automatic pruning of expired sliding-window rows + current rows |
| `bff_sessions`, `users`, `external_identities`, `user_repository_permissions`, `schema_migrations`, `approval_*`, `release_*`, `workflows` | Unchanged | Unchanged | `bff_sessions=8`, `users=2`, `external_identities=2`, `user_repository_permissions=1`, `schema_migrations=5`, governance tables `0` |

- **Workspace `/app/agentforge-workspaces/iso-synth-repo`:** Byte-for-bit untouched (`iso_prime.py` `47 B`, SHA-256 `2b72d759eee9960fe4db673c35371d8b837b2723b88bb592a8ecaf8ee3bd623f`; `tests/test_iso_prime.py` `85 B`, SHA-256 `20b045ccc55ba68ca18c4b111d953a962290e3f96c3bcc93e9d85187059f6e7c`).
- **Live Security Invariants:** `AUTO_MERGE_ALLOWED=false`, `HOST_EXECUTION_FALLBACK_ALLOWED=false`, `OIDC_ENABLED=true`, `API_KEY_AUTH_ENABLED=false`, `BROKER_TOKEN_SET=True`. All `8` runtime containers remain healthy/running (`RestartCount = 0`); `F:\AgentForgeBackups\` archives untouched. Zero credentials/tokens in logs, DB, artifacts, or Git.

---

## 6. Rollback Procedure & Remaining Production Findings

- **Sandbox Image Rollback (If Ever Required):**
  ```powershell
  docker tag agentforge-sandbox:pre-sbx52-rollback agentforge-sandbox:latest
  ```
- **Git Commits (`main`, unpushed):**
  - `2608b2bfff17893e8799d9cd4679054501891e56`: `fix(sandbox): install pinned pytest and ruff in sandbox image`
  - Plus this Phase 5.2 documentation commit (`docs(ops): record SBX-5.2 remediation and passing live Stage G acceptance`).
- **Remaining Operational / Internet-Facing Findings:** Local backup scheduler remains unregistered in Windows Task Scheduler (policy), `F:` backups have not yet been copied to detached `G:`, Prometheus/Alertmanager remain `CONFIGURED / NOT RUNNING`, `C:` free headroom is `~12%`, and external cloud/DNS/public-CA/HA-IdP/remote-CI provisioning remains required before public production exposure (**Internet-Facing Readiness = `NOT READY`**; **Local Production-Mode Runtime** Stage G & `SBX-5.2` now **`PASS`**).
