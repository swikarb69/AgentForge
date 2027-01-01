# AgentForge — Phase 5.19.3 Phase 4: Execution Broker & Sandbox Security Validation Report

**Date:** 2026-12-31  
**Branch:** `main`  
**Git HEAD:** `45777f0835c497bb69999246550bbd26a1c99ba2` (uncommitted Phase 3.1 `F-3.1` fix preserved locally)  
**Target Runtime:** Hardened local Docker Compose stack (`docker-compose.prod.yml`)  
**Phase Scope:** Execution Broker, Docker Socket Proxy, and Sandbox Isolation — **VALIDATION ONLY**

---

## 1. Executive Verdict

**VERDICT: `PASS` (Validation Scope)**

AgentForge's execution isolation chain (`agentforge-app` → `agentforge-execution-broker` → `agentforge-docker-proxy` → `/var/run/docker.sock:ro` → ephemeral `agentforge-sandbox` containers) enforces defense-in-depth authentication, network segmentation, path containment, capability dropping, read-only root filesystems, and strict prohibition of host execution fallback.

- **0 Critical**, **0 High**, **0 Medium**, **1 Low**, and **3 Informational** observations were recorded.
- All **235** executed backend execution/broker/policy/workspace/ACL security unit and integration tests passed (`1` Windows-specific symlink permission skip), and all **5** static security/type/lint gates (`ruff check`, `ruff format --check`, `mypy` Windows, `mypy --platform linux`, and `bandit`) passed with exit code `0`.
- Per Phase 4 strict boundaries, no live execution jobs were submitted to `POST /v1/execute`, no exploit payloads were executed against the live Docker daemon, and zero containers, volumes, networks, workspaces, artifacts, or databases were mutated.

---

## 2. Scope and Preservation Statement

Authorized Phase 4 activities executed:
- Read-only `docker inspect`, `docker ps`, `docker volume ls`, `docker network ls`, and `docker image inspect`.
- Source-code and configuration audits across `docker-compose.prod.yml`, `Dockerfile`, `backend/app/execution/*`, `backend/app/generation/patch.py`, `backend/app/api/routes/execution.py`, and `/tmp/haproxy.cfg` inside `agentforge-docker-proxy`.
- Non-mutating live HTTP/TCP probes from inside `agentforge-app` and `agentforge-execution-broker` (`/health`, unauthenticated/malformed/invalid `POST /v1/execute` auth checks returning `401`, unreachable `docker-proxy:2375` from `agentforge-app`, and HAProxy ACL probes inside `agentforge-execution-broker`).
- Isolated `pytest` execution with `AGENTFORGE_DISABLE_DOTENV=1`, `AGENTFORGE_FORBIDDEN_DB_PATH=D:\00. GITHUB\AgentForge\agentforge.db`, and ephemeral temporary storage/workspace/artifact directories cleaned up on completion.

Preserved untouched:
- All **7** running containers (`13` total including 6 exited historical Keycloak containers), **12** volumes, and **12** networks.
- Live SQLite storage (`schema_migrations = 5`, `execution_reports = 0`, `users = 2`), `agentforge-broker-workspaces` (empty), `agentforge-workspaces` (`2` historical `iso-synth-repo` files), and `agentforge-artifacts` (`10` historical `GEN-*.patch` files).
- Live Keycloak (`agentforge-keycloak-iso`), `agentforge-tls-proxy`, and uncommitted Phase 3.1 (`F-3.1`) local working-tree files.

---

## 3. Execution Architecture & Trust Boundaries

```text
  [Authenticated Client]
           │ HTTPS (:3443 -> :8443)
           ▼
  [agentforge-tls-proxy]  (nginx 1.27-alpine, 101:101, RO, cap_drop ALL, IP 172.30.10.250)
           │ agentforge-internal (internal: true)
           ▼
  [agentforge-app]        (agentforge:0.11.0, UID 10001, RO, cap_drop ALL, NO docker CLI/sock)
           │ POST /v1/execute + Bearer / X-Broker-Token (over agentforge-internal)
           ▼
  [agentforge-execution-broker] (agentforge-broker:0.11.0, UID 10001, RO, cap_drop ALL, +docker CLI)
           │ tcp://docker-proxy:2375 over broker-internal (internal: true)
           ▼
  [agentforge-docker-proxy]     (tecnativa/docker-socket-proxy, root, HAProxy API filter)
           │ /var/run/docker.sock:ro (srw-rw---- root:root)
           ▼
  [Host Docker Daemon] ──spawns──► [Ephemeral Sandbox Container] (10001:10001, RO, cap_drop ALL, --network=none)
```

**Key Boundary Proofs:**
1. **Application has zero Docker binary and zero Docker socket access:** `Dockerfile` (`app-runtime`) installs no `docker-cli`/`docker.io` packages, `docker-compose.prod.yml` attaches `agentforge` only to `agentforge-internal` and `agentforge-egress`, and live TCP connection probes from `agentforge-app` to `http://docker-proxy:2375/_ping` and `http://agentforge-docker-proxy:2375/_ping` failed with `httpx.ConnectError`.
2. **Broker mediates Docker access cleanly:** `agentforge-execution-broker` bridges `agentforge-internal` and `broker-internal`, mounts `agentforge-broker-workspaces` (`RW`) and secret `/run/secrets/broker_auth_token:ro`, and rejects malformed/unprivileged/disallowed policies before calling Docker.
3. **Socket proxy has zero external exposure:** `agentforge-docker-proxy` binds `0` host ports and attaches solely to `broker-internal` (`internal: true`).

---

## 4. Container & Network Hardening Matrix

Observed via `docker ps` and `docker inspect`:

| Container | Image / Digest | User | ReadonlyRootfs | CapDrop | CapAdd | NoNewPrivs | Privileged | Restarts | Networks |
|---|---|---|---|---|---|---|---|---|---|
| `agentforge-app` | `agentforge:0.11.0` (`sha256:27efcd1a...`) | `agentforge` (10001) | `true` | `["ALL"]` | `null` | `true` | `false` | `0` | `agentforge-internal`, `agentforge-egress` |
| `agentforge-execution-broker` | `agentforge-broker:0.11.0` (`sha256:a272b047...`) | `agentforge` (10001) | `true` | `["ALL"]` | `null` | `true` | `false` | `0` | `agentforge-internal`, `broker-internal` |
| `agentforge-docker-proxy` | `tecnativa/docker-socket-proxy` (`sha256:be1ac64f...`) | `root` (0) | `false` | `null` | `null` | `true` | `false` | `0` | `broker-internal` |
| `agentforge-frontend` | `agentforge-frontend:0.11.0` | non-root | `true` | `["ALL"]` | `null` | `true` | `false` | `0` | `agentforge-internal` |
| `agentforge-tls-proxy` | `nginx:1.27-alpine` (`sha256:65645c7b...`) | `101:101` | `true` | `["ALL"]` | `null` | `true` | `false` | `0` | `agentforge-internal`, `agentforge-edge-public` |
| `agentforge-keycloak-iso` | `quay.io/keycloak/keycloak:26.1.4` | — | — | — | — | — | — | `0` | Up 29h (healthy) |
| `agentforge-kc-postgres-iso` | `postgres:16.8-alpine` | — | — | — | — | — | — | `0` | Up 29h (healthy) |

Relevant runtime flags in `agentforge-app` & `agentforge-execution-broker` (keys inspected only; secret values withheld):
- `HOST_EXECUTION_FALLBACK_ALLOWED=false`, `AUTO_MERGE_ALLOWED=false`
- `DOCKER_CONTAINER_GATEKEEPER_ENFORCED=true`, `DOCKER_PER_EXECUTION_VOLUMES=true`
- Broker auth wired via `EXECUTION_BROKER_AUTH_TOKEN_FILE` (`/run/secrets/broker_auth_token:ro`).

---

## 5. Execution Broker Authentication & Authorization Findings

### 5.1 Broker Endpoint Security (`backend/app/execution/broker.py`)
- **Fail-closed startup:** `create_broker_app()` lifespan checks `get_expected_broker_token()` and refuses to boot (`RuntimeError: EXECUTION_BROKER_AUTH_TOKEN is not configured`) when missing or blank.
- **Fail-closed request check:** `verify_broker_auth()` returns HTTP `500` if `expected` becomes missing/blank and uses `hmac.compare_digest(token.encode("utf-8"), expected.encode("utf-8"))` for constant-time comparison across `Authorization: Bearer <token>` and `X-Broker-Token`.
- **Malformed header rejection:** Empty `X-Broker-Token`, missing headers, non-`Bearer` schemes (e.g. `Basic`), or `Bearer` with missing/extra segments all return HTTP `401`.
- **Live non-mutating probes from inside `agentforge-app` against `http://execution-broker:8001`:**
  - `GET /health` → `200 {"status":"ok","docker_available":true}` (zero secret/path leakage).
  - `POST /v1/execute` with **no headers** → `401 Unauthorized`.
  - `POST /v1/execute` with **invalid `Authorization: Bearer invalid-probe-token`** → `401 Unauthorized`.
  - `POST /v1/execute` with **empty `X-Broker-Token: ""`** → `401 Unauthorized`.
  - `POST /v1/execute` with **`Authorization: Basic ...`** → `401 Unauthorized`.

### 5.2 Application Execution API RBAC (`backend/app/api/routes/execution.py`)
- `POST /api/v1/execution/create` enforces `RepositoryPermission.WRITE` via `enforce_route_repo_permission(...)`. `READ`, `TRIAGE` (review), `APPROVE`, and `RELEASE` roles, cross-repo tokens, and unauthenticated callers are all rejected (`401`/`403`), and global `ADMIN` bypass without explicit repo permission is prevented in Phase 2A ACL tests (`test_phase2a_auth_hardening.py`).
- `GET /api/v1/execution/reports`, `GET /api/v1/execution/summaries`, and `GET /api/v1/execution/reports/{execution_id}` enforce `READ` filtering and hidden-resource `404` responses (`enforce_hidden_resource_read`) to prevent cross-tenant ID enumeration.

---

## 6. Docker Socket Proxy Assessment (`agentforge-docker-proxy`)

### 6.1 Configuration & Live HAProxy ACL Probes
Inspected `/tmp/haproxy.cfg` inside `agentforge-docker-proxy` and executed read-only HTTP probes from `agentforge-execution-broker` to `http://docker-proxy:2375`:

| Endpoint / Method | Expected Policy | Live Response | Assessment |
|---|---|---|---|
| `GET /_ping`, `GET /version`, `GET /info` | `PING=1`, `VERSION=1`, `INFO=1` | `200` | Allowed for broker daemon healthcheck |
| `GET /containers/json`, `GET /images/json`, `GET /volumes` | `CONTAINERS=1`, `IMAGES=1`, `VOLUMES=1` | `200` | Allowed for container/volume lifecycle |
| `GET /events` | `EVENTS` default enabled | `200` (stream) | Low risk on `broker-internal`, though unused |
| `GET /exec`, `/secrets`, `/networks`, `/configs`, `/nodes`, `/services`, `/swarm`, `/tasks`, `/auth`, `/plugins` | Disabled (`=0`) | **`403`** (all 10) | Blocked by HAProxy ACL |
| `POST /build`, `/exec`, `/secrets/create`, `/networks/create`, `/services/create` | Disabled (`=0`) | **`403`** (all 5) | Blocked by HAProxy ACL |
| `DELETE /containers/nonexistent`, `PUT /containers/nonexistent` | `CONTAINERS=1` passes path | `404` (daemon) | Reaches daemon (`CONTAINERS=1` permits container ops) |

### 6.2 Risk Analysis of `User=root`, `RO=False`, `CapDrop=null`
- Upstream `tecnativa/docker-socket-proxy` writes `/var/lib/haproxy` state and `/run/haproxy.pid` and opens `/var/run/docker.sock`, which inside Docker Desktop WSL2 VM has `srw-rw---- root:root` permissions. Consequently, running `docker-proxy` with non-root UID, `read_only: true` (without extra tmpfs mounts), or stripped `CAP_DAC_OVERRIDE` breaks upstream HAProxy/socket access unless socket GID mapping and tmpfs paths are engineered specifically.
- **L7 Filtering Scope Caveat (Finding F-4.1, LOW):** HAProxy filters Docker REST calls by HTTP verb and path prefix (`CONTAINERS=1`, `POST=1`), not JSON request-body attributes on `POST /containers/create`. Therefore, blocking `--privileged`, host bind mounts, `docker.sock` mounts, and host namespaces depends on `SandboxExecutionBroker` + `SandboxContainerPayloadValidator` + keeping `agentforge-execution-broker` hardened (`RO=True`, `CapDrop=["ALL"]`, UID `10001`, secret bearer auth) and `broker-internal` (`internal: true`).

---

## 7. Sandbox Isolation & Gatekeeper Validation

Verified in `backend/app/execution/gatekeeper.py`, `backend/app/execution/policy.py`, `backend/app/execution/docker_runner.py`, `backend/app/execution/broker.py`, and `docker image inspect agentforge-sandbox:latest`:

- **Sandbox Image (`agentforge-sandbox:latest`):** `ID=sha256:f9db5a25bfef48617a212ef6d4ac5603603efa21e78648a790a6394792431af1`, default image user `sandboxuser` (Python `3.13.18`), overridden explicitly by `CLIDockerClient._build_docker_args()` with `--user 10001:10001`.
- **Mandatory Container Flags (`CLIDockerClient._build_docker_args`):**
  - `--user 10001:10001`
  - `--cap-drop ALL`
  - `--security-opt no-new-privileges:true`
  - `--read-only` + constrained `--tmpfs /tmp:rw,noexec,nosuid,size=64m`
  - `--network none`
  - `--memory`, `--cpus`, `--pids-limit` bounded by `BrokerServerSecurityPolicy` (`MAX_MEMORY_MB=1024`, `MAX_CPU_CORES=2.0`, `MAX_TIMEOUT_SECONDS=60`, `MAX_PROCESS_LIMIT=64`, `ALLOW_NETWORK=False`).
- **Dual-Layer Gatekeeper (`SandboxContainerPayloadValidator` & `SandboxExecutionBroker`):**
  - Rejects `Privileged=True`, non-empty `CapAdd`, missing `CapDrop=["ALL"]`, missing `no-new-privileges:true`, non-`none` `NetworkMode`, host `PidMode`/`IpcMode`, missing `ReadonlyRootfs`, `Binds`/`Mounts` touching `/var/run/docker.sock` or host roots (`/`, `/etc`, `/proc`, `/sys`, `/root`, `C:\`), and root users (`0`, `root`, `0:0`, empty).
  - Enforces exact sandbox image allowlist (`DEFAULT_ALLOWED_IMAGES = {"agentforge-sandbox:latest", "agentforge-sandbox:0.11.0"}`).
  - Strips/rejects secret env vars (`PROHIBITED_ENV_VARS` including `DOCKER_HOST`, `API_KEY`, `GITHUB_TOKEN`, `GEMINI_API_KEY`, `OPENAI_API_KEY`, `EXECUTION_BROKER_AUTH_TOKEN`, `LD_PRELOAD`, etc.).
- **No Host Execution Fallback (`DockerRunner.execute` / `execute_async`):** When `client.is_available()` is `False`, execution immediately fails (`ExecutionStatus.FAILED`, exit code `127`, error `"Host execution fallback is strictly prohibited."`).

---

## 8. Workspace & Artifact Containment Findings

- **`WorkspaceManager` (`backend/app/execution/workspace.py`):**
  - Enforces ID validation (blocks `\x00`, `..`, `/`, `\`) and `is_relative_to(workspace_root)` containment.
  - Excludes `.git`, `.venv`, `node_modules`, `.env*`, `*.pem`, `*.key`, `*.secret`, `*.db`, `*.sqlite`, `id_rsa`, `id_ed25519`, `credentials.json`, `secrets.json`, and skips symlinks resolving outside the source repo.
  - Cleanup (`cleanup()`) refuses to delete `WORKSPACE_ROOT` or any outside path; `.session()` context managers guarantee cleanup even on exceptions.
- **Broker Workspace Isolation (`backend/app/execution/broker.py`):**
  - Validates `execution_id` (`^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$`, no `..`), rejects workspace files >`256` count / `1 MB` per file / `10 MB` total, blocks null bytes, `..`, leading `/` or `\`, drive letters, and parent-chain symlinks, and deterministically removes `exec_ws_dir` in `finally` via `_safe_cleanup_workspace`.
  - When `DOCKER_NAMED_VOLUME=agentforge-ws` is set on the broker, isolated per-execution Docker named volumes (`agentforge-ws-<uuid>`) are created, populated/cleaned up inside `CLIDockerClient.run_container`.
- **`PatchApplier` (`backend/app/execution/patch_applier.py`):** Blocks protected paths (`.env`, `.git`, `Dockerfile`, `docker-compose.yml`, etc.), directory traversal, and baseline hash mismatches.
- **`PatchBuilder.save_artifact` (`backend/app/generation/patch.py`):** Rejects unsafe IDs (`\x00`, `/`, `\`, `:`, `..`), verifies target stays strictly inside `artifact_dir` without symlinks, and writes atomically via `tempfile.mkstemp` + `fsync` + `0o600` (POSIX) + `os.replace`.

---

## 9. Negative Security Test & Static Validation Matrix

### 9.1 Isolated Test Suite Execution
Command run with `AGENTFORGE_DISABLE_DOTENV=1`, `AGENTFORGE_FORBIDDEN_DB_PATH=D:\00. GITHUB\AgentForge\agentforge.db`, and isolated temp `DATABASE_URL` / `WORKSPACE_ROOT` / `GENERATION_ARTIFACT_DIR` / `REPAIR_ARTIFACT_DIR`:

| Suite | Count / Outcome | Scenarios Covered |
|---|---|---|
| `tests/unit/test_docker_isolation.py` | **123 passed** | Docker API/CLI gatekeeper (`--privileged`, host namespaces, `docker.sock` binds/mounts, root user, cap-drop, read-only, unapproved images), broker auth (missing/empty server config `500`, missing/wrong/malformed headers `401`, valid `200`, lifespan fail-closed, `/health` no leakage), broker policy caps, env injection, `execution_id`/workspace-file traversal, cleanup safety |
| `tests/unit/test_docker_runner.py` | **9 passed** | No host fallback (`exit_code=127`), policy timeout/truncation, unapproved command rejection (`126`), hardened CLI args (`10001:10001`, `--cap-drop ALL`, `--read-only`, `--network none`) |
| `tests/unit/test_execution_policy.py` | **22 passed** | Profile/command allowlists, shell metacharacter blocking, env sanitization, policy bounds |
| `tests/unit/test_execution_models.py` | **12 passed** | Pydantic execution models & validation constraints |
| `tests/unit/test_workspace_security.py` | **20 passed, 1 skipped** | Sibling isolation, cleanup refusal outside root, guaranteed cleanup on crash, excluded files; `test_validate_workspace_path_detects_symlink_escape` skipped on Windows (requires elevated symlink privilege; verified on Linux CI) |
| `tests/unit/test_security_hardening.py` | **22 passed** | Socket isolation (`-H tcp://docker-proxy:2375`), `docker-compose.yml` no socket mount in `agentforge`, auth/CI checks |
| `tests/integration/test_execution_security.py` | **5 passed** | End-to-end execution rejection on unavailable Docker, traversal patch, protected `.env` patch, invalid bounds, workspace size cap |
| `tests/integration/test_execution_pipeline.py` | **3 passed** | Execution API + service pipeline |
| `tests/unit/test_phase2a_auth_hardening.py` | **4 passed** | `POST /api/v1/execution/create` role/repo ACL enforcement, cross-tenant `404` report isolation |
| `tests/unit/test_phase5_14_service_histories.py` | **15 passed** | Durable SQLite persistence for execution/generation/debugging/review reports |
| **Total** | **235 passed, 1 skipped (`exit 0`)** | *Note:* Live host-daemon exploit suite `tests/integration/test_docker_runtime_isolation.py` intentionally excluded per Phase 4 rule against running exploit payloads against the live Docker daemon |

### 9.2 Static Analysis Gates
- `ruff check backend scripts tests` → exit `0` (`All checks passed!`)
- `ruff format --check backend scripts tests` → exit `0` (`245 files already formatted`)
- `mypy backend scripts` → exit `0` (`Success: no issues found in 143 source files`)
- `mypy --platform linux backend scripts` → exit `0` (`Success: no issues found in 143 source files`)
- `bandit -r backend -c pyproject.toml -q` → exit `0` (`0` issues)

---

## 10. Findings & Severity Table

| ID | Severity | Finding | Evidence / Risk | Recommendation |
|---|---|---|---|---|
| **F-4.1** | **LOW** | `agentforge-docker-proxy` (`tecnativa/docker-socket-proxy`) runs with `User=root`, `ReadonlyRootfs=false`, `CapDrop=null`, default `EVENTS=1`, and HTTP-verb/path-only L7 inspection (`CONTAINERS=1, POST=1`). | Mitigated by `broker-internal` (`internal: true`), broker `RO=True`/`CapDrop=ALL`/UID `10001`, secret `EXECUTION_BROKER_AUTH_TOKEN`, and `SandboxContainerPayloadValidator`. If broker container were ever compromised, HAProxy would not inspect `POST /containers/create` JSON bodies. | Document as accepted upstream Docker Desktop socket-proxy trade-off; optionally set `EVENTS=0` in `docker-compose.prod.yml` during a future maintenance window if unused. |
| **F-4.2** | **INFO** | Live `POST /v1/execute` container spawn & `tests/integration/test_docker_runtime_isolation.py` were excluded from Phase 4 runtime execution. | Enforced intentionally by Phase 4 read-only / non-mutating boundary; broker `/health` confirmed `docker_available: true` and gatekeeper/policy/runner tests covered behavior via mocked interfaces (`235 passed`). | Execute `test_docker_runtime_isolation.py` only in an explicitly authorized staging/CI runner or post-Phase-5 test window. |
| **F-4.3** | **INFO** | `test_workspace_security.py::test_validate_workspace_path_detects_symlink_escape` skipped on Windows due to OS symlink privilege restriction. | Symlink escape checks run under Linux in GitHub Actions CI, and broker `workspace_files` symlink validation is active in code (`broker.py:517-524`). | Verify Linux CI run remains green when Phase 5 commits are pushed. |
| **F-4.4** | **INFO** | Uncommitted Phase 3.1 `F-3.1` logout Origin fix remains in local working tree and is not yet rebuilt into `agentforge:0.11.0`. | Confirmed in `agentforge-app` (`grep` exit `1`); preserved per Phase 3.1/4 freeze. | Commit and deploy cleanly only upon explicit Phase 5 authorization. |

---

## 11. Production Preservation Proof

Verified immediately before concluding Phase 4:
- **Containers:** All `7` active containers (`agentforge-app` `37ae73b72277`, `agentforge-execution-broker` `41b215506177`, `agentforge-docker-proxy` `6a6fab65e11f`, `agentforge-frontend` `87d02740bfc3`, `agentforge-tls-proxy` `5ff54315b546`, `agentforge-keycloak-iso` `b112e7fced85`, `agentforge-kc-postgres-iso` `5b8ae26c506f`) remained healthy/running with **`restarts=0`** (`13` total containers, `12` volumes, `12` networks).
- **Live Readiness:** `GET https://127.0.0.1:3443/api/v1/ready` → HTTP `200`.
- **Broker Workspace Volume:** `/app/agentforge-broker-workspaces` inside `agentforge-execution-broker` remained completely empty (`total 8`).
- **Database & Artifacts:** `/app/agentforge-storage/agentforge.db` unchanged (`mtime=1798713599`, SHA-256 `0abe83fc2e91d690fbb2837a4923d1665361d00bbae483ec23f1c4d27ac91c5b`, `schema_migrations=5`, `execution_reports=0`, `generation_history=0`, `approval_requests=0`, `workflows=0`, `users=2`); `/app/agentforge-workspaces` (`2` files) and `/app/agentforge-artifacts/generation` (`10` `.patch` files) preserved untouched.

---

## 12. Readiness Recommendation Before Phase 5

Phase 4 (**Execution Broker & Sandbox Security Validation**) is complete with **`PASS`** verdict. No Phase 4 blocker prevents advancing to **Phase 5**, subject to explicit user authorization for any Phase 5 build/deploy/backup/DR actions (including committing/rebuilding the pending Phase 3.1 `F-3.1` logout Origin fix if desired).

**Stopping here and awaiting explicit Phase 5 approval.**
