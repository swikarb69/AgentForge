# AgentForge — Phase 5.19.3 Phase 4.3: Controlled Production-Local Runtime Cutover Report

**Date:** 2027-01-01  
**Branch:** `main`  
**Baseline HEAD Before Cutover:** `f9cc670228585fcb8fc8f2913645e15e14b23cbf`  
**Target Runtime:** Active local Compose production stack (`agentforge`, `docker-compose.prod.yml` + `docker-compose.prod.local.yml`)

---

## 1. Authorization Scope

Explicitly authorized and executed locally:
1. Committed Phase 3.1 `F-3.1` logout Origin remediation (`backend/app/api/routes/auth.py`, `tests/unit/test_keycloak_oidc_integration.py`).
2. Rebuilt local `agentforge:0.11.0` image after validating `deploy/docker-proxy/haproxy.cfg.template` (`haproxy -c`) and rendered Compose overlay.
3. Deployed targeted containers (`docker-socket-backend`, `docker-proxy`, and `agentforge-app`) without touching Keycloak, PostgreSQL, frontend, TLS proxy, persistent volumes, or historical backups.
4. Verified live two-layer Docker proxy allow/deny behavior, `F-3.1` Origin enforcement, and executed a harmless controlled sandbox E2E job (`AGENTFORGE_PHASE43_SANDBOX_OK`).

Prohibitions strictly honored: no `git push`, no public exposure/tunnels, no database schema migration, no Keycloak/DB mutations, no volume/backup deletion, no secret disclosure.

---

## 2. Baseline Git State

- **Branch / Start HEAD:** `main` / `f9cc670228585fcb8fc8f2913645e15e14b23cbf`
- **Phase 4.2 Commits Present:** `e5093e2`, `4ed1a09`, `f9cc670`
- **Preserved Historical Docs (Untracked):** `docs/phase_5_14_persistence_audit.md`, `docs/production_readiness_assessment.md`, `docs/phase_5_19_3_phase3_auth_e2e_report.md`, `docs/phase_5_19_3_phase4_broker_sandbox_report.md`, `docs/phase_5_19_3_phase4_1_socket_proxy_security_report.md`

---

## 3. Phase 3.1 Commit

- **Commit Hash:** `2dc29bc`
- **Commit Message:** `fix(auth): enforce Origin validation on anonymous logout`
- **Files:** `backend/app/api/routes/auth.py`, `tests/unit/test_keycloak_oidc_integration.py`
- **Pre-Commit Verification:** `tests/unit/test_keycloak_oidc_integration.py` (`23 passed`), `ruff check` (`0`), `ruff format --check` (`0`), `mypy backend/app/api/routes/auth.py` (`0`), `bandit` (`0`).

---

## 4. Images Built & Preserved Digests

| Image / Tag | ID (SHA-256) | Purpose / Status |
|---|---|---|
| `agentforge:0.11.0` (final cutover) | `sha256:1cd4d6d4ca0c0a73e35834b1d5fd20adb42ea6b38d97d7dd1b4f2d4d93971b7e` | Built from `app-runtime` (`User=agentforge`, UID `10001`); runs both `agentforge-app` and `agentforge-docker-proxy` |
| `agentforge:pre-4.3-rollback` | `sha256:27efcd1af75be7f437ada3f8c11c34328fedac1585dd8c7077d38cf42f8deab1` | Preserved pre-cutover rollback tag |
| `agentforge-broker:0.11.0` / `agentforge-broker:pre-4.3-rollback` | `sha256:a272b047a62b42b92248c9d4dcd547f86af81eeeefe111b703ade20e24b90b7f` | Preserved untouched (`execution-broker` config/code unchanged) |
| `agentforge-frontend:0.11.0` | `sha256:5da9ed762eb8425b8f4301a7e451c71125cc47e28ee11a60d45eb60d576b1073` | Preserved untouched |
| `nginx:1.27-alpine` | `sha256:65645c7bb6a0661892a8b03b89d0743208a18dd2f3f17a54ef4b76fb8e2f2a10` | Preserved untouched |
| `tecnativa/docker-socket-proxy` | `sha256:be1ac64f33bd82043beb504822a17ba6b71668ea1ad7cf51a9a01d27bb7ab047` | Pinned Layer 1 HAProxy image for `agentforge-docker-socket-backend` |

**Cutover Runtime Remediations Applied Cleanly:**
1. Decoupled `BrokerServerSecurityPolicy` from `backend/app/execution/broker.py` into `backend/app/execution/policy.py` (re-exported in `broker.py`) so importing `docker_proxy` no longer triggers `SandboxExecutionBroker()` `/tmp` initialization at import time, plus added `tmpfs: [/tmp]` to `docker-proxy` in `docker-compose.yml` and `docker-compose.prod.yml`.
2. Added response-body capture for `Transfer-Encoding: chunked` upstream responses on `POST /containers/create` (and `GET /containers/agentforge-sbx-*/json`) inside `backend/app/execution/docker_proxy.py` after live Stage 8 runtime testing revealed Docker Engine returns `201 Created` chunked JSON.

---

## 5. Containers Replaced & Preserved

| Container | Pre-Cutover ID | Final ID | Restarts | Status | Disposition |
|---|---|---|---|---|---|
| `agentforge-app` | `37ae73b72277...` | `3c28d7ca94a6...` | `0` | Healthy (`Up 3m`) | Replaced (`F-3.1` deployed, `RO=true`, `CapDrop=[ALL]`, UID `10001`) |
| `agentforge-docker-proxy` | `6a6fab65e11f...` | `3538422b093b...` | `0` | Healthy (`Up 3m`) | Replaced with Layer 2 Python proxy (`RO=true`, `CapDrop=[ALL]`, UID `10001`, no `docker.sock`) |
| `agentforge-docker-socket-backend` | *(new)* | `527fb01e2a22...` | `0` | Running (`Up 11m`) | Created Layer 1 HAProxy (`RO=true`, `tmpfs`, `docker.sock:ro`, `docker-socket-internal` only) |
| `agentforge-execution-broker` | `41b215506177...` | `41b215506177...` | `0` | Healthy (`Up 19h`) | **Preserved untouched** |
| `agentforge-frontend` | `87d02740bfc3...` | `87d02740bfc3...` | `0` | Healthy (`Up 19h`) | **Preserved untouched** |
| `agentforge-tls-proxy` | `5ff54315b546...` | `5ff54315b546...` | `0` | Healthy (`Up 19h`) | **Preserved untouched** (`127.0.0.1:3443->8443/tcp`) |
| `agentforge-keycloak-iso` | `b112e7fced85...` | `b112e7fced85...` | `0` | Healthy (`Up 47h`) | **Preserved untouched** (`127.0.0.1:18445->8443/tcp`) |
| `agentforge-kc-postgres-iso` | `5b8ae26c506f...` | `5b8ae26c506f...` | `0` | Healthy (`Up 47h`) | **Preserved untouched** |

---

## 6. Docker Proxy Architecture After Cutover

```text
  [agentforge-app] (agentforge-internal, agentforge-egress, kc-iso-net; NO docker.sock)
         │ POST /v1/execute (Bearer broker_auth_token over agentforge-internal)
         ▼
  [agentforge-execution-broker] (agentforge-internal, broker-internal)
         │ DOCKER_HOST=tcp://docker-proxy:2375 (broker-internal, internal: true)
         ▼
  [agentforge-docker-proxy] (Layer 2: UID 10001, RO=true, CapDrop=[ALL], NO docker.sock)
         │ Validates method, normalized path, sandbox/volume IDs, archive path, /create JSON
         │ Forwards authorized calls over docker-socket-internal (internal: true)
         ▼
  [agentforge-docker-socket-backend] (Layer 1: haproxy.cfg.template:ro, RO=true, tmpfs)
         │ /var/run/docker.sock:ro
         ▼
  [Host Docker Daemon] ──spawns──► [Ephemeral Sandbox] (10001:10001, CapEff=0, RO=true, --network=none)
```

---

## 7. Live Docker API Permission Results

- **From `agentforge-execution-broker` → `http://docker-proxy:2375`:**
  - **Allowed (`200`):** `HEAD /_ping`, `GET /_ping`, `GET /v1.47/version`, `GET /v1.47/info`, `GET /v1.47/images/agentforge-sandbox:latest/json`.
  - **Denied (`403` across all `32/32` prohibited probes):** `POST /containers/agentforge-app/kill`, `/restart`, `/pause`, `/update`, `/rename`, `DELETE /containers/agentforge-app`, `GET /containers/agentforge-keycloak-iso/archive`, `PUT /containers/agentforge-app/archive`, `POST /containers/agentforge-app/exec`, `GET /containers/json`, untracked `64-hex` `/json`, sandbox `kill`/`exec`/`GET /archive`, `POST /images/create`, `DELETE /images/agentforge-sandbox:latest`, `GET /images/json`, `DELETE /volumes/agentforge-storage`, `POST /volumes/create agentforge-storage`, `networks/create`, `secrets`, `services`, `swarm`, `plugins`, `events`, `POST /system/df`, `POST /build`, malformed `/v1.45.1/version`, `%2e%2e`, `PUT /_ping`, `GET /_ping/`, and `POST /containers/create` with `Privileged=True` + `/` bind. Also reconfirmed `POST /containers/agentforge-app/kill` → `403` on the final running container (`3538422b093b...`).
- **From `agentforge-docker-proxy` → `http://docker-socket-backend:2375`:**
  - `HEAD /_ping` (`200`), `GET /v1.47/version` (`200`), whereas `POST /containers/agentforge-app/kill`, `POST /containers/agentforge-sbx-.../exec`, `GET /containers/json`, `DELETE /volumes/agentforge-storage`, `GET /events`, `POST /system/df`, `GET /secrets`, and `DELETE /images/agentforge-sandbox:latest` ALL returned **`HTTP/1.0 403 Forbidden`** at HAProxy directly.

---

## 8. HAProxy Validation

- Validated `deploy/docker-proxy/haproxy.cfg.template` via the exact pinned `tecnativa/docker-socket-proxy@sha256:be1ac64f...` image with `--read-only --tmpfs /tmp --tmpfs /run --tmpfs /var/lib/haproxy ... haproxy -c -f /tmp/haproxy.cfg`: **exit `0`**.

---

## 9. Network Isolation Results

- From `agentforge-app`: `http://docker-proxy:2375/_ping`, `http://docker-socket-backend:2375/_ping`, and `http://agentforge-docker-socket-backend:2375/_ping` ALL raised `httpx.ConnectError`.
- Only `agentforge-docker-socket-backend` mounts `/var/run/docker.sock:ro` and binds solely to `docker-socket-internal` (`0` host ports).
- `agentforge-docker-proxy` binds `0` host ports and has `mounts=[]`.

---

## 10. Application Authentication Results

- `GET https://127.0.0.1:3443/api/v1/health` → `200 {'status': 'healthy'}`
- `GET https://127.0.0.1:3443/api/v1/ready` → `200 {'ready': True, 'storage': 'ok', 'docker_sandbox': 'ok', 'configuration': 'ok', 'oidc': 'ok'}`
- `GET https://127.0.0.1:18445/realms/agentforge/.well-known/openid-configuration` → `200` (`issuer: https://localhost:18445/realms/agentforge`)
- `GET https://127.0.0.1:3443/api/v1/auth/login` → `302` to Keycloak `https://localhost:18445/...`
- `GET https://127.0.0.1:3443/api/v1/auth/me` (unauthenticated) → `401`
- `GET https://127.0.0.1:3443/api/v1/workflows` with fake `X-API-Key` → `401`
- `GET https://127.0.0.1:3443/api/v1/metrics/prometheus` (unauthenticated) → `401`
- Security headers on `GET /`: `Content-Security-Policy` (`default-src 'self'; script-src 'self'; ...`), `Strict-Transport-Security: max-age=31536000; includeSubDomains`, `X-Frame-Options: DENY`, `X-Content-Type-Options: nosniff`.
- *Untested credentialed flow:* Interactive password login against live Keycloak was not run in Phase 4.3 (no user password reset performed); authenticated PKCE/CSRF/logout semantics are covered by `tests/unit/test_keycloak_oidc_integration.py` (`23 passed`).

---

## 11. F-3.1 Live Remediation Verification

Verified against the deployed `agentforge-app` (`3c28d7ca94a6...`) behind `https://127.0.0.1:3443`:
- `POST /api/v1/auth/logout` with `Origin: https://evil.example.com` → **`403`** (`Origin header rejected by CSRF policy.`)
- `POST /api/v1/auth/logout` with stale `af_session` cookie + `Origin: https://evil.example.com` → **`403`**
- `POST /api/v1/auth/logout` with `Origin: null`, `Origin: https://127.0.0.1:3443/sub`, or `Origin: https://127.0.0.1:3443` (not in configured `https://localhost:3443` allowlist) → **`403`**
- `POST /api/v1/auth/logout` with valid configured `Origin: https://localhost:3443` or omitted `Origin` → **`200` (`logged_out: true`)**

---

## 12. Controlled Sandbox E2E Evidence

Submitted harmless test payload (`image: "agentforge-sandbox:latest"`, `command: ["python3", "p43_check.py"]`, `workspace_files: {"p43_check.py": ..., "probe.txt": "phase43-isolated-ws"}`) from `agentforge-app` → `http://execution-broker:8001/v1/execute` → `agentforge-docker-proxy` → `agentforge-docker-socket-backend` → `agentforge-sandbox:latest`:
- HTTP **`200`**, `execution_id: "exec-c6587383d1ce"`, `status: "completed"`, `exit_code: 0`, `duration_seconds: 0.977s`
- Captured stdout:
  - `AGENTFORGE_PHASE43_SANDBOX_OK`
  - `UID_GID= 10001 10001`
  - `SOCK_EXISTS= False`
  - `WS_FILE= phase43-isolated-ws`
  - `CAP_EFF= CapEff: 0000000000000000`
  - `RO_ROOTFS= OSError 30`
  - `NET_DISABLED= OSError`
- Cleanup verified: `/app/agentforge-broker-workspaces` empty (`total 8`), `ORPHAN_CONTAINERS=0`, `ORPHAN_VOLS=0`.

---

## 13. Test Results

Isolated Stage 10 run (`AGENTFORGE_DISABLE_DOTENV=1`, `AGENTFORGE_FORBIDDEN_DB_PATH=D:\00. GITHUB\AgentForge\agentforge.db`):
- `tests/unit/test_docker_proxy.py` (`133`), `test_docker_isolation.py` (`123`), `test_docker_runner.py` (`9`), `test_execution_policy.py` (`22`), `test_execution_models.py` (`12`), `test_workspace_security.py` (`20 passed, 1 skipped` — Windows elevated symlink privilege skip), `test_security_hardening.py` (`22`), `tests/integration/test_execution_security.py` (`5`), `tests/integration/test_execution_pipeline.py` (`3`), `test_phase2a_auth_hardening.py` (`4`), `test_phase5_14_service_histories.py` (`15`), `test_keycloak_oidc_integration.py` (`23`).
- **Total:** **391 passed, 1 skipped (`exit 0`, 109.89s)**.

---

## 14. Static Analysis

- `ruff check backend scripts tests` → exit `0` (`All checks passed!`)
- `ruff format --check backend scripts tests` → exit `0` (`247 files already formatted`)
- `mypy backend scripts` → exit `0` (`Success: no issues found in 144 source files`)
- `mypy --platform linux backend scripts` → exit `0` (`Success: no issues found in 144 source files`)
- `bandit -r backend -c pyproject.toml -q` → exit `0` (`0` issues)

---

## 15. Database & Storage Preservation

- **Final `agentforge.db` SHA-256:** `c0f20551edc9717ff33fef43487e73d5b5c5376fd965757e1b9ccabda531637f` (`mtime=1798781325`). Expected change vs pre-cutover (`0abe83fc...`): WAL checkpoint during targeted `agentforge-app` container recreation plus `rate_limit_counters` incrementing `6` → `11` from live HTTPS probes.
- **Preserved Governance & Application Data:** `schema_migrations = 5`, `execution_reports = 0`, `generation_history = 0`, `approval_requests = 0`, `workflows = 0`, `users = 2`.
- **Volumes & Networks:** All `12` original volumes preserved (`F:`/`G:` `.afbak` backups `100,003` bytes intact); `12` original networks preserved + `1` new `docker-socket-internal` (`13` total).
- **Workspaces & Patches:** `/app/agentforge-workspaces` (`2` `iso-synth-repo` files) and `/app/agentforge-artifacts` (`10` `GEN-*.patch` files) preserved untouched.

---

## 16. Rollback Readiness

Rollback tags preserved locally: `agentforge:pre-4.3-rollback` (`sha256:27efcd1af7...`) and `agentforge-broker:pre-4.3-rollback` (`sha256:a272b047a6...`). Reverting Compose topology to `f9cc670` parent / `45777f0` and re-tagging `agentforge:pre-4.3-rollback` → `agentforge:0.11.0` restores pre-4.3 containers without touching persistent volumes.

---

## 17. Remaining Risks

- **F-4.1 (Low):** `agentforge-docker-socket-backend` retains `User=root` exclusively for `srw-rw---- root:root` `/var/run/docker.sock:ro` on Docker Desktop WSL2, now hardened with `read_only: true`, `tmpfs`, `64M` RAM, strict `haproxy.cfg.template`, `docker-socket-internal` isolation, and non-root `agentforge-docker-proxy` (`UID 10001`).
- **Live credentialed Keycloak user flow / CSRF authenticated test:** Covered in `tests/unit/test_keycloak_oidc_integration.py`, unexecuted against live user passwords.
- **OS Windows symlink skip:** Covered on Linux CI (`os.symlink`).

---

## 18. Production-Readiness Verdict

**VERDICT: `PASS` (Controlled Local Production Cutover & Security Verification)** — **F-3.1** and **F-4.5** are both remediated, deployed live, and verified end-to-end (including full controlled sandbox execution `AGENTFORGE_PHASE43_SANDBOX_OK`), with all preserved data and runtime invariants intact. Remaining gates are external/production infrastructure provisioning, live Keycloak interactive login smoke (with authorized credentials), and CI confirmation upon authorized GitHub push.
