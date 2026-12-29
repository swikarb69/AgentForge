# AgentForge — Phase 5.4.1 Independent Evidence Audit

**Repository:** `swikarb69/AgentForge` (`D:\00. GITHUB\AgentForge`)
**Branch / HEAD:** `main` at `186f07cbc6b84b5e3bab5550e17d1923b9a8405f` (`fix(ai): harden Gemini HTTP transport and lifecycle`)
**Audit Date:** 2026-12-29
**Role:** Independent Infrastructure Security & Docker Runtime Evidence Audit
**Overall Verdict:** **CONDITIONAL PASS** *(0 Critical, 0 High, 3 Medium evidence/coverage gaps, 2 Low documentation/artifact gaps, 1 Informational)*

---

## 1. Executive Summary

This read-only evidence audit independently examined whether the Phase 5.4 full-stack production rehearsal verdict (`PASS`) and closure of `HIGH-02` are substantiated by retained logs, inspection outputs, Compose configurations, and live Docker daemon state.

Key conclusions established from primary artifacts:
- **Port 8000 Attribution (`VERIFIED ISOLATED`):** `verify_p54_runtime.py` executed `docker exec agentforge-p54-rehearsal-agentforge-1 python -c ...`, connecting strictly to loopback `127.0.0.1:8000` *inside* the isolated rehearsal container namespace (no host port mapped; zero host requests sent to `127.0.0.1:8000`). Phase 4 `agentforge-app` (`b0b7b937cde7`) was never targeted or restarted.
- **13 Broker Integration Tests (`VERIFIED ISOLATED` with minor trace caveats):** Executed via ephemeral `agentforge:0.11.0` container `agentforge-p54-rehearsal-broker-test-runner` on isolated `internal: true` network `agentforge-p54-rehearsal_p54-agentforge-internal`, targeting `http://execution-broker:8001` (`agentforge-p54-rehearsal-execution-broker-1`, distinct from Phase 4 `agentforge-execution-broker` on port `8000`) with `FAIL_IF_SKIPPED=true` -> `13 passed in 13.69s`.
- **8 Sandbox Isolation Tests (`MIXED` ISOLATION BOUNDARY):** Executed cleanly (`8 passed in 11.59s`) against rebuilt `agentforge-sandbox:latest` (`sha256:f9db5a25bfef`), **but** ran from the Windows host via `CLIDockerClient` directly against the shared `desktop-linux` Docker daemon rather than through the rehearsal broker/proxy chain. Broker-mediated sandbox dispatch was covered instead by the 13 broker tests plus `sandbox_workloads.py`.
- **Inventory & Phase 4 Preservation (`VERIFIED`):** `7` containers, `5` volumes, and `6` networks under `agentforge-p54-rehearsal` were created and removed cleanly. All pre-existing Phase 4 containers (`agentforge-app`, `agentforge-frontend`, `agentforge-tls-proxy`, `agentforge-execution-broker`, `agentforge-docker-proxy`, `agentforge-keycloak-iso`, `agentforge-kc-postgres-iso`), historical stopped Keycloak containers, volumes, and networks remain intact with pre-Phase-5.4 creation timestamps and `RestartCount=0`.
- **Why Verdict is `CONDITIONAL PASS` (not `PASS`):** Three medium evidence/coverage qualifiers (`test_docker_runtime_isolation.py` running via host CLI daemon rather than Compose broker, `browser_rehearsal_check.mjs` setting `ignoreHTTPSErrors: true`, and `verify_p54_runtime.py` exercising only `403` fail-closed dry-run denial rather than a positive in-container `dry_run` release) plus minor artifact/timing gaps (`docker inspect` IDs/IPs not saved before `down -v`; backend/frontend test suites executed prior to final `.md` doc updates) require transparent qualification. None invalidate `HIGH-02` closure.

---

## 2. Audit Scope & Safety Confirmation

- Initial investigation executed strictly read-only inspections across Git state, workspace files, scratch evidence, `.system_generated/tasks/*.log`, `.system_generated/logs/transcript.jsonl`, and live read-only `docker ps -a`, `docker images`, `docker volume ls`, `docker network ls`, and `docker inspect` of existing containers/images.
- Zero containers were created, started, stopped, restarted, or removed; zero images were built, pulled, retagged, or deleted; zero networks, volumes, databases, certificates, environment files, or secrets were touched; zero source code or tests were modified; no commits, pushes, tags, or merges occurred.
- Only after establishing all findings were this audit document ([phase-5.4.1-independent-evidence-audit.md](phase-5.4.1-independent-evidence-audit.md)) and narrow factual clarifications in [phase-5.4-full-stack-runtime-rehearsal.md](phase-5.4-full-stack-runtime-rehearsal.md) authored.

---

## 3. Git Baseline & Final Git State

- **Workspace Path:** `D:\00. GITHUB\AgentForge`
- **Branch / HEAD (unchanged throughout):** `main` at `186f07cbc6b84b5e3bab5550e17d1923b9a8405f` (`fix(ai): harden Gemini HTTP transport and lifecycle`)
- **Staged changes:** `0` at audit start and `0` at audit close.
- **Working tree at audit start:** 24 modified tracked files (`+1101/-52`) and 16 untracked files (Phase 5–5.4 code, configs, tests, scripts, and docs); `git diff --check` exited `0`.
- **Changes made solely by Phase 5.4.1 audit:** Added [docs/phase-5.4.1-independent-evidence-audit.md](phase-5.4.1-independent-evidence-audit.md) and applied targeted factual clarifications to [docs/phase-5.4-full-stack-runtime-rehearsal.md](phase-5.4-full-stack-runtime-rehearsal.md); zero source/test/Compose edits.

---

## 4. Phase 5.4 Evidence Inventory

| Artifact / File | Tracking Status | Purpose | Supports Claims? |
|---|---|---|---|
| `D:\00. GITHUB\AgentForge\docs\phase-5.4-full-stack-runtime-rehearsal.md` | Untracked doc | Primary Phase 5.4 rehearsal report | **Partially** — core facts match logs; minor imprecision in Sections 4–6 & 8 corrected in Phase 5.4.1 |
| `D:\00. GITHUB\AgentForge\docker-compose.prod.yml` | Untracked Compose | Hardened prod Compose definition | **Yes** — matches hardened rehearsal security pattern |
| `D:\00. GITHUB\AgentForge\Dockerfile`, `frontend/Dockerfile`, `sandbox/Dockerfile` | Modified tracked | Pinned SHA-256 base images & multi-stage separation | **Yes** |
| `C:\Users\swika\.gemini\antigravity\brain\721c904d-db2a-42c9-8fac-c2f4e54d25a5\scratch\p54_rehearsal\docker-compose.p54.yml` | Scratch (untracked) | Isolated Compose stack (`agentforge-p54-rehearsal`) | **Yes** — proves 7 services, 5 volumes, 6 networks, ports `23443`/`28443`, no `:8000` host bind |
| `...\scratch\p54_rehearsal\prepare_p54.py` | Scratch | Synthetic CA/leaf X.509v3 certs, secret generation, Keycloak realm rendering | **Yes** |
| `...\scratch\p54_rehearsal\verify_p54_runtime.py` | Scratch | TLS, OIDC PKCE, BFF, ACL, SoD, middleware (`docker exec` `:8000`), concurrency, fault & log checks | **Yes** — proves exact isolated `docker exec` `:8000` loopback target & governance flows |
| `...\scratch\p54_rehearsal\sandbox_workloads.py` | Scratch | Adversarial syntax/runtime/egress sandbox checks via `DockerRunner` -> broker | **Yes** |
| `...\scratch\p54_rehearsal\browser_rehearsal_check.mjs` | Scratch | Headless Chromium OIDC login & WebStorage/cookie inspection | **Partially** — proves BFF cookie flags & 0 tokens in WebStorage, but sets `ignoreHTTPSErrors: true` |
| `...\scratch\p54_rehearsal\runtime_report.json` | Scratch | JSON output emitted by `verify_p54_runtime.py` (exit 0) | **Yes** — confirms exact timings & `dry_run_release_status: 403` |
| `...\.system_generated\tasks\task-17324.log`, `task-17329.log` | Transcript/task logs | Upstream digest pulls & 4 image build outputs (`BUILD_TIMES`) | **Yes** |
| `...\.system_generated\tasks\task-17345.log`, `17359.log`, `17371.log`, `17378.log` | Task logs | Compose up/retry sequence proving all 7 rehearsal containers reached `Healthy` | **Yes** |
| `...\.system_generated\tasks\task-17475.log`, `17481.log`, `17498.log`, `17521.log` | Task logs | Retained outputs of `verify_p54_runtime.py`, 8 sandbox tests, 13 broker tests, and `down -v` | **Yes** |
| `...\.system_generated\tasks\task-17536.log`, `17537.log`, `17553.log` | Task logs | Full backend pytest, frontend Vitest/Playwright/audit, and post-doc static/Compose logs | **Yes** |
| `...\.system_generated\logs\transcript.jsonl`, `steps/17614/output.txt` | Session transcript | Exact invoked CLI strings (`broker-test-runner`, `sandbox_workloads.py`, `browser_rehearsal_check.mjs`) | **Yes** |

---

## 5. Port 8000 Attribution Investigation

- **Classification:** **`VERIFIED ISOLATED`**
- **Evidence Examined:**
  1. `verify_p54_runtime.py` lines 413–432 constructs `direct_mw_py` opening raw TCP sockets to `('127.0.0.1', 8000)` and `httpx.AsyncClient().post('http://127.0.0.1:8000/api/v1/auth/logout', ...)` and executes it via:
     `subprocess.check_output(["docker", "exec", APP_C, "python", "-c", direct_mw_py], text=True)` where line 28 defines `APP_C = "agentforge-p54-rehearsal-agentforge-1"`.
  2. `docker-compose.p54.yml` lines 134–200 defines service `agentforge` (image `agentforge:0.11.0`, zero `ports:` mapping), running `Dockerfile`'s `CMD ["uvicorn", "backend.app.main:app", "--host", "0.0.0.0", "--port", "8000"]`. Because `docker exec` runs inside `agentforge-p54-rehearsal-agentforge-1`'s Linux network namespace, loopback `127.0.0.1:8000` resolves exclusively to that container's uvicorn listener and cannot cross onto Windows host `127.0.0.1:8000`.
  3. Retained transcript scan (`transcript.jsonl`, Steps `17315`–`17569`) confirms zero host-side HTTP requests targeted `127.0.0.1:8000` or `localhost:8000`; host-side rehearsal calls targeted `https://localhost:23443` and `https://localhost:28443` exclusively.
  4. Live `docker inspect agentforge-app` shows existing Phase 4 `agentforge-app` (`b0b7b937cde7`, bound `0.0.0.0:8000->8000/tcp`) was created `2026-12-28T19:25:34Z` (before Phase 5.4), has `RestartCount=0`, and runs pre-Phase-5.4 image `sha256:0b3517eea43b`.

---

## 6. Broker Test Attribution (13 Tests)

- **Repro Command Verified in Transcript (Step 17497):**
  ```powershell
  docker run --rm --name agentforge-p54-rehearsal-broker-test-runner \
    --network agentforge-p54-rehearsal_p54-agentforge-internal \
    -v "D:\00. GITHUB\AgentForge\tests:/app/tests:ro" \
    -v "D:\00. GITHUB\AgentForge\pyproject.toml:/app/pyproject.toml:ro" \
    -v "...\scratch\p54_rehearsal\pydeps:/pydeps:ro" \
    -v "...\scratch\p54_rehearsal\secrets\broker_auth_token:/run/secrets/broker_auth_token:ro" \
    -e EXECUTION_BROKER_URL=http://execution-broker:8001 \
    -e EXECUTION_BROKER_AUTH_TOKEN_FILE=/run/secrets/broker_auth_token \
    -e EXECUTION_MODE=broker -e HOST_EXECUTION_FALLBACK_ALLOWED=false -e AUTO_MERGE_ALLOWED=false \
    -e DOCKER_PROXY_URL=http://docker-proxy:2375 -e FAIL_IF_SKIPPED=true \
    -e AI_PROVIDER=mock -e ENVIRONMENT=testing -e WORKSPACE_ROOT=/tmp/ws \
    -e PYTHONPATH=/app:/pydeps -e PYTHONDONTWRITEBYTECODE=1 -e HOME=/tmp \
    agentforge:0.11.0 python -m pytest -p no:cacheprovider tests/integration/test_compose_broker_runtime.py -v -rs
  ```
- **Target Attribution (`VERIFIED ISOLATED`):** `agentforge-p54-rehearsal_p54-agentforge-internal` is an `internal: true` Compose network created exclusively for `agentforge-p54-rehearsal` (`docker network ls` Step 17496). Service DNS `execution-broker:8001` resolves strictly to `agentforge-p54-rehearsal-execution-broker-1` (Phase 4 `agentforge-execution-broker` runs on `agentforge-internal` and old `8000/tcp` image config). `task-17498.log` records `13 passed in 13.69s` with `FAIL_IF_SKIPPED=true`.
- **Nuances Observed:**
  1. Ephemeral container hex IDs and runtime endpoint IPs of `broker-test-runner` and `execution-broker-1` were not logged via `docker inspect` before `--rm`/`down -v` (`UNVERIFIABLE` by raw ID; container names and Compose project confirmed).
  2. Inside `tests/integration/test_compose_broker_runtime.py`, `test_broker_cleanup_*` skipped its inner `docker ps` shell check because `agentforge:0.11.0` omits the `docker` CLI (`shutil.which("docker") is None`), though subsequent host `docker volume ls --filter name=agentforge-ws-` and `docker ps -a --filter ancestor=agentforge-sandbox:latest` checks confirmed `0` orphans.
  3. `test_broker_stopped_causes_fail_closed` tested synthetic unreachable URL `127.0.0.1:59997` inside pytest, while live rehearsal broker stoppage was tested separately in `verify_p54_runtime.py` Step 7 (`/api/v1/ready -> 503`).

---

## 7. Sandbox Test Attribution (8 Tests)

- **Repro Command Verified in `task-17481.log`:**
  `C:\Users\swika\anaconda3\python.exe -m pytest tests/integration/test_docker_runtime_isolation.py -v -rs` (`platform win32`, `11.59s`, `8 passed`).
- **Docker Context / Daemon / Image:** Executed on `desktop-linux` against newly built `agentforge-sandbox:latest` (`sha256:f9db5a25bfef48617a212ef6d4ac5603603efa21e78648a790a6394792431af1`, created `2026-12-29T02:11:08+0530 IST`).
- **Critical Attribution Finding (`MED-541-01`):** Because `EXECUTION_BROKER_URL` was unset in the host PowerShell invocation, tests 1–7 used `CLIDockerClient` directly against the shared local `desktop-linux` daemon rather than routing through `agentforge-p54-rehearsal-execution-broker-1` / `docker-proxy-1`. Only `test_compose_broker_runtime.py` (13 tests) and `sandbox_workloads.py` (3 adversarial workloads) exercised the rehearsal broker + `docker-proxy` sandbox dispatch chain end-to-end. Both paths executed against `agentforge-sandbox:latest` and left `0` orphaned containers or `agentforge-ws-*` volumes.

---

## 8. Runtime Inventory Reconciliation

| Resource | Expected (Phase 5.4 Claim) | Evidence Found | Attribution | Verdict |
|---|---|---|---|---|
| Containers (`7`) | `tls-proxy-1`, `frontend-1`, `agentforge-1`, `execution-broker-1`, `docker-proxy-1`, `keycloak-p54-1`, `keycloak-postgres-p54-1` (`agentforge-p54-rehearsal-*`) | Named in `task-17378.log` (`Healthy`), `docker ps` Step 17491 (`Up 15–16m`), `docker stats` Step 17511, and `task-17521.log` (`Removed`); exact 12-char hex IDs not captured pre-teardown (`UNVERIFIABLE` per-ID) | `agentforge-p54-rehearsal` (`docker-compose.p54.yml`) | **VERIFIED (names/states); IDs/IPs UNVERIFIABLE** |
| Images (`7`) | `python:3.13-slim`, `node:24-alpine`, `nginxinc/nginx-unprivileged:1.27-alpine`, `agentforge:0.11.0`, `agentforge-broker:0.11.0`, `agentforge-frontend:0.11.0`, `agentforge-sandbox:latest` | `task-17324.log` digests, `task-17329.log` build digests, live `docker images` / `docker image inspect` (`5d4c8f187747`, `c0270fb5e513`, `aaabb373ef65`, `f9db5a25bfef`) | Local Docker image store (`desktop-linux`) | **VERIFIED** |
| Volumes (`5`) | `p54-storage`, `p54-artifacts`, `p54-workspaces`, `p54-broker-workspaces`, `p54-kc-pgdata` | Creation/removal logged in `task-17378.log` and `task-17521.log` with prefix `agentforge-p54-rehearsal_` | `agentforge-p54-rehearsal` | **VERIFIED** |
| Networks (`6`) | `p54-agentforge-internal`, `p54-broker-internal`, `p54-kc-internal` (internal), `p54-kc-edge`, `p54-agentforge-egress`, `p54-edge-public` | Listed verbatim by `docker network ls` (Step 17496), created in `task-17378.log`, removed in `task-17521.log` | `agentforge-p54-rehearsal` | **VERIFIED** |
| Host Ports (`2`) | `127.0.0.1:23443->8443`, `127.0.0.1:28443->8443` | Defined in `docker-compose.p54.yml` lines 102, 245; confirmed active by HTTPS calls in `verify_p54_runtime.py` & `browser_rehearsal_check.mjs`; internal services have `ports: []` | `tls-proxy-1` (`23443`), `keycloak-p54-1` (`28443`) | **VERIFIED** |
| Internal DNS & Health | `execution-broker:8001`, `docker-proxy:2375`, `keycloak-p54:8443`, `keycloak-postgres-p54:5432`, `agentforge:8000`, `frontend:8080` | `docker-compose.p54.yml` + `task-17378.log` (`Healthy`) + `task-17498.log` | `agentforge-p54-rehearsal` Compose DNS | **VERIFIED** |
| Runtime Hardening | Non-root users, `read_only`, `cap_drop=ALL`, `no-new-privileges`, memory limits | Config in `docker-compose.p54.yml` + `Dockerfile`; `NO_DOCKER_CLI` & image `User` in Step 17335; `docker stats` Mem limits (`1GiB`, `512MiB`, `256MiB`, `128MiB`). Note: `tls-proxy` kept `uid=101,gid=101` on `tmpfs` (not bare `- /tmp`) | `docker-compose.p54.yml` & built images | **VERIFIED (with tmpfs note)** |

---

## 9. Existing Infrastructure Preservation

Live `docker inspect`, `docker images`, `docker volume ls`, and `docker network ls` prove complete preservation of pre-Phase-5.4 resources:

- **Preserved Running Containers (`RestartCount = 0` on all 7):**
  - `agentforge-app` (`b0b7b937cde7`): Image `sha256:0b3517eea43b`, Created `2026-12-28T19:25:34Z`, Started `19:25:35Z`, port `0.0.0.0:8000`.
  - `agentforge-frontend` (`5b9a49aa9321`): Image `sha256:8e13a31c4a18`, Created `2026-12-28T13:58:05Z`, Started `13:58:06Z`, port `127.0.0.1:3000`.
  - `agentforge-tls-proxy` (`6603e9fc99bb`): Image `sha256:65645c7bb6a0`, Created `2026-12-28T19:27:12Z`, Started `19:27:13Z`, port `127.0.0.1:3443`.
  - `agentforge-execution-broker` (`5500a196f39c`): Image `sha256:74a00dfdb54d`, Created `2026-11-30T08:11:03Z`, Started `2026-12-27T08:43:18Z`.
  - `agentforge-docker-proxy` (`e7f0da10f3b9`): Image `sha256:be1ac64f33bd`, Created `2026-11-29T11:50:10Z`, Started `2026-12-27T08:43:18Z`.
  - `agentforge-keycloak-iso` (`b112e7fced85`): Image `sha256:044a457e0498`, Created `2026-12-28T19:13:42Z`, port `127.0.0.1:18445`.
  - `agentforge-kc-postgres-iso` (`5b8ae26c506f`): Image `sha256:3b057e1c2c6d`, Created `2026-12-28T19:13:42Z`.
- **Historical Stopped Containers Preserved (`Exited`, `RestartCount = 0`):** `agentforge-kc-tls` (`488568174dda`), `agentforge-kc-postgres-tls` (`40099a1bf6ee`), `agentforge-kc-retest` (`54729dc1c4ea`), `agentforge-kc-postgres-retest` (`f430207ee24f`), `agentforge-keycloak-dev` (`f37598f91ec9`), `agentforge-keycloak-postgres` (`ce39d6ee17f7`).
- **Pre-5.4 Image Tags vs Overwritten `:0.11.0` Tag Pointer:** Original image IDs were preserved without garbage collection as `agentforge:0.11.0-pre54` (`sha256:0b3517eea43b`) and `agentforge-frontend:0.11.0-pre54` (`sha256:8e13a31c4a18`). The mutable `:0.11.0` tag names now point to `5d4c8f187747` and `aaabb373ef65`, respectively (`INFO-541-01`).
- **Volumes & Networks Preserved:** `agentforge-storage`, `agentforge-artifacts`, `agentforge-workspaces`, `keycloak-postgres-data`, `keycloak-postgres-iso-data`, `agentforge-kc-tls_keycloak-postgres-tls-data`, `agentforge-kc-retest_keycloak-postgres-retest-data`, `agentforge-internal`, `broker-internal`, `agentforge_default`, `kc-iso-net`, `keycloak-internal`, `agentforge-kc-tls_kc-tls-net`, `agentforge-kc-retest_kc-retest-net`.

---

## 10. Security Verification Matrix

| Control Area | Source / Unit Evidence | Integration Evidence | Runtime Evidence (`agentforge-p54-rehearsal`) | Browser Evidence (`browser_rehearsal_check.mjs`) | Historical / Pre-5.4 Context |
|---|---|---|---|---|---|
| **TLS & Nginx** | `deploy/nginx/agentforge-tls.conf.template`, `security-headers-tls.conf`, `test_security_hardening.py` | CI Nginx config check (`nginx -t`) | `verify_p54_runtime.py`: strict CA verify `200`, HSTS (`max-age=31536000; includeSubDomains`) on edge, zero HSTS on `frontend-1`, `User=101:101`, `read_only=true`, `cap_drop=ALL` | Chromium navigated `https://localhost:23443/` with `ignoreHTTPSErrors: true` (**trust store not browser-verified**) | Phase 5.3 `rehearse_tls_p53.py` |
| **AuthN & BFF** | `backend/app/api/routes/auth.py`, `test_keycloak_oidc_integration.py` | `frontend/e2e/real-backend.spec.ts` | `verify_p54_runtime.py`: Keycloak 26.1.4 PKCE `S256`, `HttpOnly`+`Secure`+`SameSite=Lax`, CSRF/Origin `403`, bad JWT `401`, `/logout` -> `/session` `401` | Chromium real Keycloak PKCE login to `/dashboard`, `0` localStorage/sessionStorage keys, `HttpOnly`/`Secure`/`SameSite=Lax` cookies, `0` JS errors | Phase 4 isolated Keycloak SSO |
| **Authorization** | `authorization.py`, `dependencies.py`, `test_phase2a_auth_hardening.py`, `test_approval_*` | `test_approval_release_pipeline.py` | `verify_p54_runtime.py`: global `admin` & `requester` without repo ACL -> `403`; ACL grants enable `GEN-EE9A0B91` (`200`) & `appr_16e3e91861ae` (`201`); SoD self-approve -> `403`; reviewer approve -> `200`; `audit/verify` valid (`2` events); `readiness` `200`; `dry_run` release by `approve`-only reviewer -> `403` (positive live `dry_run` release not tested) | `governance.spec.ts` & `real-backend.spec.ts` UI flows | Phase 4 isolated ACL checks |
| **Middleware & Health** | `backend/app/main.py`, `test_security_hardening.py`, `test_health.py` | `test_app_init.py` | Edge bad `Content-Length` `400`, >2 MiB `413`; `docker exec` container loopback `127.0.0.1:8000` `-10`/`invalid` -> `400` & chunked >2 MiB -> `413`; `/health` `8.7ms`, `/ready` `115.7ms` | UI health/session polling clean | Phase 5.1/5.2 ASGI probes |
| **Resilience & Isolation** | `broker.py`, `docker_runner.py`, `test_docker_isolation.py` | `test_compose_broker_runtime.py` (`13/13` via `execution-broker:8001`), `test_docker_runtime_isolation.py` (`8/8` on host daemon) | Stopping `execution-broker-1` -> `/ready` `503` (`/health` `200`); stopping `frontend-1` -> edge `504` preserving HSTS; `sandbox_workloads.py` rejected network & failed syntax/runtime | N/A (UI E2E covers client errors) | Phase 4 broker stack |
| **Secrets & Logging** | `logging_config.py`, `config.py`, `.gitignore`, `.dockerignore`, `test_telemetry.py` | CI Bandit & audit | Unauth `/metrics` `401`, X-API-Key `401`, auth `200`; `docker logs` JSON `timestamp` confirmed in `agentforge-1` & `execution-broker-1` without secret leaks; env boundary checks clean | Zero session/token exposure to JS (`document.cookie` only `agentforge_csrf`) | Phase 5 secret-file checks |

---

## 11. Test-Result Verification Matrix

| Reported Suite / Tool | Reported Outcome | Evidence Status | Classification | Notes |
|---|---|---|---|---|
| Compose Broker Integration (`test_compose_broker_runtime.py`) | `13 passed` (`13.69s`, `FAIL_IF_SKIPPED=true`) | `task-17498.log` + Step 17497 command in `transcript.jsonl` | **Supported by artifact (isolated container `--rm`)** | Re-execution requires running rehearsal broker stack |
| Docker Sandbox Isolation (`test_docker_runtime_isolation.py`) | `8 passed` (`11.59s` standalone; also passed in full `pytest` run) | `task-17481.log` + `task-17536.log` | **Independently verified (against host `desktop-linux` daemon)** | Ran via host `CLIDockerClient`, not Compose broker |
| Backend Full `pytest` (mock mode) | `1,078 passed, 18 skipped, 1 warning` (`134.00s`) | `task-17536.log` (`2026-12-29 02:47:56 IST`) | **Supported by artifact (ran before `.md` doc edits)** | Code/tests unchanged afterward; `18` skips = `13` Compose broker + `4` live AI + `1` Windows symlink |
| Frontend Checks (`format`, `typecheck`, `lint`, `vitest`, `build`, `playwright`, `npm audit`) | `18` Vitest + `4` Playwright + build + `0` vulnerabilities | `task-17537.log` (`2026-12-29 02:47:01 IST`) | **Supported by artifact (ran before `.md` doc edits)** | Frontend code untouched after `task-17537` |
| Static Analysis (`ruff`, `mypy`, `bandit`) | `0` Ruff errors (`232` formatted), `0` MyPy (`130` files), `0` Bandit fails | `task-17553.log` (`2026-12-29 15:20:28 IST`) | **Independently verified (post-doc-edit)** | Ran after Phase 5.4 doc updates |
| Git Hygiene & Compose Config Validations | `HEAD` unchanged, `git diff --check` 0, 4 Compose topologies exit `0` | Steps 17553–17568 + Step 17573 | **Independently verified** | `docker-compose.prod.yml` standalone; `.frontend`/`.keycloak` overlays |

---

## 12. Findings Register

### `MED-541-01` — Sandbox Isolation Test Execution Attribution Gap
- **Severity:** **Medium**
- **Description:** `tests/integration/test_docker_runtime_isolation.py` (`8 passed`) ran from the Windows host via `CLIDockerClient` against `desktop-linux`, whereas `docs/phase-5.4-full-stack-runtime-rehearsal.md` (Section 6) implied all 21 tests ran inside/through the rehearsal Compose stack.
- **Evidence:** `task-17481.log` (`platform win32`, `EXECUTION_BROKER_URL` unset in tests 1–7); `tests/integration/test_docker_runtime_isolation.py`.
- **Impact:** Does not weaken sandbox runtime verification against `agentforge-sandbox:latest` (`f9db5a25bfef`), and broker-mediated dispatch was covered by the 13 `test_compose_broker_runtime.py` tests + `sandbox_workloads.py`, but attribution precision requires explicit separation.
- **Remediation:** Clarify distinction in `docs/phase-5.4-full-stack-runtime-rehearsal.md` Section 6 (applied in Phase 5.4.1).
- **Status:** **RESOLVED (Documentation Clarified)**

### `MED-541-02` — Browser Check Used `ignoreHTTPSErrors: true`
- **Severity:** **Medium**
- **Description:** `browser_rehearsal_check.mjs` line 77 passed `ignoreHTTPSErrors: true` to Playwright Chromium rather than validating Chromium trust against a trusted CA.
- **Evidence:** `browser_rehearsal_check.mjs` line 77.
- **Impact:** Headless Chromium flow verified PKCE SSO UI, WebStorage isolation, and cookie security flags, while TLS certificate verification rested on `verify_p54_runtime.py` (`ssl` CA context) and `agentforge-1` (`p54_ca_bundle.pem`), not Chromium CA trust.
- **Remediation:** Document qualifier explicitly and require real browser CA verification when external CA certificates are provisioned.
- **Status:** **DOCUMENTED (Residual Environment Dependency)**

### `MED-541-03` — Live Container `dry_run` Release Positive Path Not Exercised
- **Severity:** **Medium**
- **Description:** In `verify_p54_runtime.py`, `POST /api/v1/approval/requests/{id}/release` (`dry_run=True`) was invoked using `p54_reviewer` (who lacked `release` ACL), producing `dry_run_release_status: 403`.
- **Evidence:** `runtime_report.json` line 33 (`"dry_run_release_status": 403`).
- **Impact:** Fail-closed authorization was proved live, whereas positive in-container execution of `dry_run=True` release (vault artifact binding + mock release provider inside Linux Docker) rested on pre-existing unit/integration/Playwright tests.
- **Remediation:** Document negative-only coverage in `docs/phase-5.4-full-stack-runtime-rehearsal.md` Section 5 (applied in Phase 5.4.1) and include a `release`-ACL actor in pre-cutover staging.
- **Status:** **RESOLVED (Documentation Clarified)**

### `LOW-541-01` — Pre-Teardown Container Hex IDs & Compose Labels Not Captured
- **Severity:** **Low**
- **Description:** Rehearsal containers and `--rm` test containers (`pip-fetch`, `broker-test-runner`, `sandbox-workloads`) were removed without first persisting `docker inspect` JSON containing their 12-char container IDs, container IPs, and `com.docker.compose.*` label dicts.
- **Evidence:** `task-17378.log`, Step 17491, `task-17521.log`.
- **Impact:** Resource attribution relies on Compose project naming (`agentforge-p54-rehearsal-*`), `docker network ls`, `docker stats`, and teardown logs rather than saved `docker inspect` dumps.
- **Remediation:** Record `docker inspect` JSON snapshots prior to teardown in future rehearsals.
- **Status:** **DOCUMENTED**

### `LOW-541-02` — Minor Documentation Precision (`tmpfs` Options & Test Execution Ordering)
- **Severity:** **Low**
- **Description:** (1) `docs/phase-5.4-full-stack-runtime-rehearsal.md` Section 4 implied bare `- /tmp` resolved tmpfs across all hardened containers, whereas `docker-compose.p54.yml` line 250 retained `/tmp:uid=101,gid=101` on `tls-proxy` and used bare `- /tmp` only on `agentforge` and `execution-broker`. (2) `docs/phase-5.4-full-stack-runtime-rehearsal.md` Section 8 listed `pytest` (`task-17536`) and `frontend` (`task-17537`) under post-edit checks although they ran ~33 minutes before the final Markdown documentation edits (only `.md` files changed afterward).
- **Remediation:** Corrected both statements in `docs/phase-5.4-full-stack-runtime-rehearsal.md`.
- **Status:** **RESOLVED (Documentation Clarified)**

### `INFO-541-01` — Mutable `:0.11.0` Local Image Tag Re-Pointed
- **Severity:** **Informational**
- **Description:** Building `agentforge:0.11.0` (`5d4c8f187747`) and `agentforge-frontend:0.11.0` (`aaabb373ef65`) preserved old image digests under `*-pre54` tags (`0b3517eea43b`, `8e13a31c4a18`) and left running Phase 4 containers untouched, but updated the local `:0.11.0` tag pointers.
- **Impact:** Existing containers continue unaffected; future `docker compose -f docker-compose.yml up -d` without explicit pre-5.4 image pinning would recreate using the Phase 5.4 image.
- **Status:** **INFORMATIONAL**

---

## 13. Documentation Corrections Applied

Applied strictly documentation-only precision edits to [docs/phase-5.4-full-stack-runtime-rehearsal.md](phase-5.4-full-stack-runtime-rehearsal.md) covering:
1. Accurate `tmpfs` note distinguishing `agentforge`/`execution-broker` (`- /tmp`) vs `tls-proxy` (`/tmp:uid=101,gid=101`, `/var/run:uid=101,gid=101`, etc.).
2. Explicit Chromium `ignoreHTTPSErrors: true` qualifier and `dry_run` `403` fail-closed qualifier in Section 5.
3. Explicit host-daemon `CLIDockerClient` attribution vs Compose-broker attribution in Section 6.
4. Exact pre-doc-edit vs post-doc-edit timing attribution in Section 8 plus cross-reference to this audit report.

---

## 14. Final Verdict & Explicit Answers

**Final Phase 5.4.1 Verdict:** **`CONDITIONAL PASS`** — Core Phase 5.4 isolation, broker/sandbox execution, OIDC/BFF session security, middleware checks, fault resilience, and Phase 4 preservation claims are substantiated by concrete primary evidence (`HIGH-02` materially closed), subject to the documented attribution and test-scope qualifiers above.

1. **Did `127.0.0.1:8000` reach the isolated backend?** **Yes (`VERIFIED ISOLATED`).** Executed inside `agentforge-p54-rehearsal-agentforge-1` via `docker exec`, targeting container loopback `127.0.0.1:8000`.
2. **Were all 13 broker tests demonstrably run against the isolated broker?** **Yes (`13 passed`),** via `agentforge-p54-rehearsal-broker-test-runner` on `agentforge-p54-rehearsal_p54-agentforge-internal` targeting `execution-broker:8001` (with note that `docker` CLI checks inside pytest skipped cleanly because `agentforge:0.11.0` lacks Docker CLI).
3. **Were all 8 sandbox tests demonstrably run against the intended sandbox runtime?** **Qualified yes:** Executed `8 passed` against newly built `agentforge-sandbox:latest` (`f9db5a25bfef`), via host `CLIDockerClient` on `desktop-linux` daemon rather than through the Compose broker/proxy chain (which was verified separately by the 13 broker tests + `sandbox_workloads.py`).
4. **Was the 7-container / 5-volume / 6-network inventory accurate?** **Yes.** Confirmed across Compose definition, startup/teardown logs, network listing, and `docker stats` (exact per-container hex IDs before teardown not retained).
5. **Were existing Phase 4 resources demonstrably preserved?** **Yes.** Live `docker inspect` confirms original `Created` timestamps, `RestartCount=0`, original image IDs (`*-pre54` preserved), volumes, and networks untouched.
6. **Is `HIGH-02` genuinely closed?** **Yes.** Full-stack isolated Compose build, startup, TLS/OIDC/BFF/broker/sandbox runtime verification, and all 21 integration tests succeeded cleanly without regressing existing controls.
7. **What remains before public production deployment?** Trusted CA-signed `tls.crt`/`tls.key`, public DNS hostname, external/managed Keycloak 26.x realm provisioning, runtime `*_FILE` credentials, Chromium CA trust check against real certs, a positive-path live `dry_run` release rehearsal with `release` ACL, and PostgreSQL migration prior to multi-replica scaling.

---

## 15. Recommended Next Phase

- **Phase 5.5 — Final Pre-Commit Hygiene & Deployment Cutover Readiness:** Review and decide final commit grouping for Phases 5–5.4.1 changes on `main`, archive or clean non-essential scratch artifacts, and prepare an operator cutover runbook with explicit external CA TLS + managed Keycloak prerequisites before any live production cutover.
