# AgentForge — Phase 5.19.3 Phase 4.1: Docker Socket Proxy Security Review & F-4.1 Disposition

**Date:** 2026-12-31  
**Branch:** `main`  
**Git HEAD:** `45777f0835c497bb69999246550bbd26a1c99ba2` (uncommitted Phase 3.1 `F-3.1` fix preserved)  
**Target Runtime:** Active hardened local Compose stack (`docker-compose.prod.yml`)  
**Phase Mode:** **READ-ONLY SECURITY INVESTIGATION** (`docs/phase_5_19_3_phase4_1_socket_proxy_security_report.md` only)

---

## 1. Executive Verdict

**VERDICT: `CONDITIONAL PASS` — F-4.1 split and updated (`F-4.1` container hardening remains `Low`; newly proven HAProxy prefix/method over-permission `F-4.5` rated `Medium`)**

Independent inspection of `/tmp/haproxy.cfg` and live non-mutating probes inside `agentforge-execution-broker` proved two distinct security properties:

1. **Upstream boundary (`agentforge-app` → `agentforge-execution-broker`) is strong:** `SandboxExecutionBroker`, `SandboxContainerPayloadValidator`, constant-time `EXECUTION_BROKER_AUTH_TOKEN`, `OIDC`/BFF RBAC (`RepositoryPermission.WRITE`), and network segmentation (`broker-internal`) prevent end users and even a compromised `agentforge-app` from requesting privileged containers, arbitrary host mounts, forbidden commands, unapproved images, or Docker API endpoints via `/v1/execute`.
2. **Downstream socket proxy (`agentforge-docker-proxy`) does NOT provide independent least-privilege isolation against a compromised broker process (`F-4.5`, Medium):** In `tecnativa/docker-socket-proxy`, `POST=1` opens all HTTP methods (`POST`, `PUT`, `DELETE`, etc.) without method checks, and the unanchored prefix ACL `{ path,url_dec -m reg -i ^(/v[\d\.]+)?/containers } { env(CONTAINERS) -m bool }` sits *after* `ALLOW_RESTARTS=0`, silently overriding `ALLOW_RESTARTS=0` and `ALLOW_PAUSE=0` and forwarding `kill`, `restart`, `pause`, `update`, `rename`, `DELETE`, `/containers/{id}/exec` creation, `GET`/`PUT /containers/{id}/archive`, and arbitrary uninspected `POST /containers/create` payloads across *all* host-daemon containers (including `agentforge-app` and `agentforge-keycloak-iso`).

Consequently, **the broker (`SandboxExecutionBroker`) is a sufficient primary security boundary** against external/application abuse, **proxy-level hardening is recommended before multi-tenant / untrusted-code production exposure**, and **live non-exploit runtime execution testing (`broker` → `docker-proxy` → `agentforge-sandbox`) remains an outstanding readiness gate**.

---

## 2. Stage 0 Baseline Evidence

### 2.1 Git & Report Baseline
- **Branch / HEAD:** `main` / `45777f0835c497bb69999246550bbd26a1c99ba2`
- **Prior Uncommitted State Preserved:** `M backend/app/api/routes/auth.py`, `M tests/unit/test_keycloak_oidc_integration.py`, `?? docs/phase_5_14_persistence_audit.md`, `?? docs/phase_5_19_3_phase3_auth_e2e_report.md`, `?? docs/phase_5_19_3_phase4_broker_sandbox_report.md`, `?? docs/production_readiness_assessment.md`.

### 2.2 Active Container Inventory
| Container | Full Container ID (prefix) | Image ID | Restarts | User | ReadonlyRootfs | CapDrop | CapAdd | Ports | Networks |
|---|---|---|---|---|---|---|---|---|---|
| `agentforge-app` | `37ae73b72277...` | `sha256:27efcd1a...` | `0` | `agentforge` | `true` | `[ALL]` | `null` | none | `agentforge-internal`, `agentforge-egress`, `kc-iso-net` |
| `agentforge-execution-broker` | `41b215506177...` | `sha256:a272b047...` | `0` | `agentforge` | `true` | `[ALL]` | `null` | none | `agentforge-internal`, `broker-internal` |
| `agentforge-docker-proxy` | `6a6fab65e11f...` | `sha256:be1ac64f...` | `0` | `root` | `false` | `null` | `null` | none | `broker-internal` |
| `agentforge-frontend` | `87d02740bfc3...` | `sha256:5da9ed76...` | `0` | `101:101` | `true` | `[ALL]` | `null` | none | `agentforge-internal` |
| `agentforge-tls-proxy` | `5ff54315b546...` | `sha256:65645c7b...` | `0` | `101:101` | `true` | `[ALL]` | `null` | `127.0.0.1:3443->8443` | `agentforge-edge-public`, `agentforge-internal` |
| `agentforge-keycloak-iso` | `b112e7fced85...` | `sha256:044a457e...` | `0` | `1000` | `false` | `null` | `null` | `127.0.0.1:18445->8443` | `kc-iso-net` |
| `agentforge-kc-postgres-iso` | `5b8ae26c506f...` | `sha256:3b057e1c...` | `0` | `""` | `false` | `null` | `null` | none | `kc-iso-net` |

*(6 historical exited Keycloak containers also preserved; total **12** volumes and **12** networks.)*

### 2.3 Deployed `agentforge-docker-proxy` Environment
Verified directly via `env | sort` inside `agentforge-docker-proxy` (zero secret values present):
- **Enabled (`=1`):** `CONTAINERS=1`, `ALLOW_START=1`, `ALLOW_STOP=1`, `IMAGES=1`, `INFO=1`, `PING=1`, `POST=1`, `SYSTEM=1`, `VERSION=1`, `VOLUMES=1`, `EVENTS=1` (image default).
- **Disabled (`=0`):** `ALLOW_RESTARTS=0`, `AUTH=0`, `BUILD=0`, `COMMIT=0`, `CONFIGS=0`, `DISTRIBUTION=0`, `EXEC=0`, `GRPC=0`, `NETWORKS=0`, `NODES=0`, `PLUGINS=0`, `SECRETS=0`, `SERVICES=0`, `SESSION=0`, `SWARM=0`, `TASKS=0`.
- **Socket / Runtime Config:** `SOCKET_PATH=/var/run/docker.sock`, `DISABLE_IPV6=0`, `LOG_LEVEL=warning`, `HAPROXY_VERSION=3.4.7`.

---

## 3. Effective Docker API Permission Matrix (Stage 1)

### 3.1 Critical `/tmp/haproxy.cfg` Mechanisms Verified
1. **HTTP Method Rule (`line 47`):**
   ```haproxy
   http-request deny unless METH_GET || { env(POST) -m bool }
   ```
   When `POST=1`, `{ env(POST) -m bool }` matches **all HTTP methods** (`GET`, `HEAD`, `OPTIONS`, `POST`, `PUT`, `DELETE`, `PATCH`). It does **not** restrict mutations solely to `POST`.
2. **Unanchored Prefix Match Order (`lines 49–60`):**
   ```haproxy
   http-request allow if { path,url_dec -m reg -i ^(/v[\d\.]+)?/containers/[a-zA-Z0-9_.-]+/((stop)|(restart)|(kill)) } { env(ALLOW_RESTARTS) -m bool }
   ...
   http-request allow if { path,url_dec -m reg -i ^(/v[\d\.]+)?/containers } { env(CONTAINERS) -m bool }
   ```
   HAProxy evaluates `http-request allow` rules in order and allows on **first match** without an explicit deny rule for disabled container sub-routes. When `ALLOW_RESTARTS=0` and `ALLOW_PAUSE` is unset, requests fail line 49/52 and immediately match line 58 (`CONTAINERS=1`), which matches **every path beginning with `/containers` or `/v<ver>/containers`**.
3. **API Versioning & Alternate Routes:** Every rule uses `^(/v[\d\.]+)?/...`, so versioned (`/v1.45/...`) and unversioned routes behave identically (confirmed: `/v1.45/containers/json` → `200`, `/v1.45/containers/nonexistent-p41/exec` → `400` daemon reach-through, `/v1.45/exec/.../start` → `403`, `/v1.45/secrets` → `403`). No secondary socket/port exists on `agentforge-docker-proxy`.

### 3.2 Classification Table (A / B / C / D)

Categories per investigation spec:
- **A** — Explicitly denied by HAProxy (`403` confirmed or `=0` path rule with no overriding prefix)
- **B** — Allowed by proxy, but **strictly restricted/never exposed by upstream broker**
- **C** — Allowed by proxy and **not adequately restricted at proxy layer** if broker process itself were compromised
- **D** — Not tested live (mutating payload withheld)

| Docker API Operation | Live Proxy Probe / HAProxy Match | Broker Behavior (`broker.py` / `docker_runner.py`) | Effective Class |
|---|---|---|---|
| `GET /_ping`, `/version`, `/info`, `/containers/json`, `/images/json`, `/volumes`, `HEAD`/`OPTIONS /_ping` | `200` (allowed) | Used for daemon health & container ops; unreachable from `agentforge-app` (`ConnectError`) | **B** |
| `GET /events` | `200` (stream allowed via default `EVENTS=1`) | Unused by `CLIDockerClient` | **B** (operational excess) |
| `POST /exec/{id}/start`, `/build`, `/secrets/create`, `/networks/create`, `/auth`, `DELETE /exec/*`, `DELETE /networks/*`, `GET /secrets`, `/networks`, `/configs`, `/nodes`, `/services`, `/swarm`, `/tasks`, `/plugins` | **`403`** (denied by HAProxy before daemon) | Never invoked by broker | **A** |
| `POST /containers/create` | Allowed by `CONTAINERS=1` + `POST=1`; body uninspected by HAProxy (**D** not executed live) | Broker hardcodes `--user 10001:10001`, `--cap-drop ALL`, `--read-only`, `--network none`, `no-new-privileges`, memory/CPU/PIDs caps, and exact image/command/mount allowlists | **B** (against caller/app) / **C** (if broker compromised) |
| `POST /containers/{id}/start`, `/stop` | Allowed by `ALLOW_START=1`, `ALLOW_STOP=1`, `CONTAINERS=1` (**D** live start/stop) | Broker calls `start -a` only on `agentforge-sbx-<12hex>` container it just created | **B** (app boundary) / **C** (cross-container scope at proxy) |
| `POST /containers/{id}/kill`, `/restart`, `/pause`, `/update`, `/rename`, `DELETE /containers/{id}` | **Reached Docker daemon** (`404`/`400` on nonexistent ID; HAProxy bypasses `ALLOW_RESTARTS=0` via `CONTAINERS=1`) | Broker calls only `rm -f agentforge-sbx-<12hex>` in cleanup | **C** (proxy fails to honor `ALLOW_RESTARTS=0` / scope to sandbox IDs) |
| `POST /containers/{id}/exec` | **Reached Docker daemon** (`400` empty JSON body on `/containers/nonexistent-p41/exec`; HAProxy `EXEC=0` only catches `/exec/*`, not `/containers/*/exec`) | Never invoked by broker; `/exec/{id}/start` remains `403` blocked by `EXEC=0` | **C** (partial: creation allowed, `/exec/*/start` **A**) |
| `PUT /containers/{id}/archive` | **Reached Docker daemon** (`400` on nonexistent ID) | **Required operationally** by `CLIDockerClient.run_container` (`docker cp ... <sbx>:/sandbox/workspace/`) | **B** (app boundary) / **C** (cross-container write at proxy) |
| `GET /containers/{id}/archive`, `/logs`, `/json`, `/export` | Allowed by `CONTAINERS=1` + `METH_GET` (`GET /containers/json` → `200`) | Broker only captures `start -a` stdout/stderr | **C** (if broker compromised, can inspect/exfiltrate peer containers) |
| `POST /images/create`, `DELETE /images/{id}` | **Reached Docker daemon** (`DELETE /images/nonexistent-p41` → `404` via `IMAGES=1` + `POST=1`) | Broker never pulls/deletes images | **C** (if broker compromised; `BUILD=0` remains **A**) |
| `POST /volumes/create`, `DELETE /volumes/{id}` | **Reached Docker daemon** (`DELETE /volumes/nonexistent-p41` → `404` via `VOLUMES=1` + `POST=1`) | Broker creates/deletes only `agentforge-ws-<12hex>` | **B** (app boundary) / **C** (if broker compromised, unused volumes unprotected) |
| `POST /system/df` / system ops | **Reached Docker daemon** (`404` via `SYSTEM=1` + `POST=1`) | Unused (`_ping`/`version`/`info` sufficient) | **C** (unneeded `SYSTEM=1` write surface) |

---

## 4. Broker Container-Creation Security Analysis (Stage 2)

End-to-end call chain traced across `execution.py` → `dependencies.py` → `service.py` → `test_executor.py` → `docker_runner.py` → `broker.py` → `gatekeeper.py`:

1. **Request Authentication & Caller Authorization:**
   - `POST /api/v1/execution/create` (`backend/app/api/routes/execution.py:45`) invokes `resolve_optional_route_actor(request)` (`backend/app/api/dependencies.py:34`, enforcing OIDC Bearer JWT or BFF session + CSRF double-submit token on cookie writes when `is_auth_enforced=True`) and `enforce_route_repo_permission(actor, payload.repository_path, RepositoryPermission.WRITE, action_label="execute_repository")` → `engine.enforce_can_execute_repository`. `linked generation_id` ownership is also checked via `enforce_linked_resource_access`.
   - `ExecutionService` creates an ephemeral `WorkspaceManager` copy (excluding `.git`, `.env*`, keys/certs/DBs, outside symlinks) and applies validated patches via `PatchApplier` (blocking protected files and traversal).
2. **Broker Authentication & Startup Failure-Closed:**
   - `broker_lifespan` (`backend/app/execution/broker.py:599`) raises `RuntimeError` on startup if `EXECUTION_BROKER_AUTH_TOKEN` (or `*_FILE`) is missing/blank.
   - `verify_broker_auth` (`broker.py:169`) fails closed (`HTTP 500` if server secret absent; `HTTP 401` on missing/malformed `Bearer` or empty `X-Broker-Token`) using `hmac.compare_digest(token, expected)`.
3. **Caller-Controlled Fields & Payload Gatekeeper Bypass Check:**
   - From external API (`CreateExecutionRequest`), callers **cannot** specify `command`, `image`, `mounts`, `user`, `cap_add`, `privileged`, `devices`, or `network_mode`. `TestExecutor` maps `verification_profile` strictly to `["pytest", "-q"]` or `["ruff", "check", "."]`.
   - Even against internal `POST /v1/execute` (`ExecutionBrokerRequest` with valid `EXECUTION_BROKER_AUTH_TOKEN`), `SandboxExecutionBroker._validate_and_constrain_policy` (`broker.py:278`) restricts every untrusted field:
     - `execution_id`: regex `^[a-zA-Z0-9_-]{1,64}$`, salted with random broker UUID (`internal_id`) — no traversal/overwrite.
     - `image`: exact match in `BrokerServerSecurityPolicy.ALLOWED_IMAGES` (`agentforge-sandbox:latest`, `agentforge-sandbox:0.11.0`, `agentforge-sandbox`).
     - `command`: executable in `("python", "python3", "pytest", "ruff", "mypy", "git", "echo")` and blocked by `ExecutionPolicyEnforcer.validate_command` against `;`, `&&`, `||`, `|`, `` ` ``, `$(`, `${`, `>`, `<`, `\n`, `\r` and `denied_command_patterns`; appended strictly **after** `image` in `CLIDockerClient._build_docker_args`, so arguments cannot inject Docker CLI flags.
     - `policy`: hardcoded server maxima (`timeout <= 60s`, `memory <= 512m`, `cpu <= 2.0`, `pids <= 64`, `output <= 100KB`, `network_enabled=False` strictly forced).
     - `environment`: key checked against `PROHIBITED_ENV_VARS` **and** positive allowlist `("PYTHONUNBUFFERED", "PYTHONDONTWRITEBYTECODE", "PATH", "LANG", "LC_ALL", "TMPDIR")`, passed via separate `-e` arguments in `subprocess.run(..., shell=False)` before `image`. Note: no caller field controls mounts, binds, user, capabilities, or privileged flags.
     - `workspace_files`: max `500` files, `1 MB`/file, `10 MB` aggregate; rejects null bytes, `..`, leading `/` or `\`, drive letters, escapes via `.resolve().is_relative_to(exec_ws_dir)`, and parent-chain symlinks; deterministic `finally` cleanup via `_safe_cleanup_workspace`.
4. **Hardened Container Flags (`CLIDockerClient._build_docker_args` & `validate_docker_cli_args`):**
   - Always emits `--user 10001:10001`, `--cap-drop ALL`, `--security-opt no-new-privileges:true`, `--read-only`, `--tmpfs /tmp:rw,noexec,nosuid,size=64m`, `--network none`, `--memory`, `--cpus`, `--pids-limit`, and isolated named volume `-v agentforge-ws-<12hex>:/sandbox/workspace:rw`.
   - `SandboxContainerPayloadValidator.validate_docker_cli_args` (`gatekeeper.py:390`) re-validates the complete CLI array before execution, and `run_container` (`docker_runner.py:249`) runs `docker volume create` → `docker create` → `docker cp` → `docker start -a` → `finally` `rm -f` container & volume.

**Finding:** No untrusted caller-controlled field (via `/api/v1/execution/create` or `POST /v1/execute`) can bypass `SandboxExecutionBroker` or `SandboxContainerPayloadValidator` to mount host paths, `docker.sock`, enable `Privileged`, add capabilities, run as root, or enable networking.

---

## 5. Threat Scenarios & Mitigations

| Scenario | Attack Path | Current Mitigation | Residual Exposure |
|---|---|---|---|
| **T1: Malicious user submits exploit patch / policy via API** | `/api/v1/execution/create` with `network_enabled=true`, `memory_limit="8g"`, traversal diff | OIDC+CSRF+WRITE ACL; `PatchApplier` traversal/protected checks; `SandboxExecutionBroker` rejects invalid policy; sandbox runs `--network none`, `10001:10001`, `--cap-drop ALL`, `--read-only` | **Low** (contained inside ephemeral sandbox; live runtime execution still pending verification) |
| **T2: Compromised `agentforge-app` abuses broker** | Uses `/run/secrets/broker_auth_token` to send custom `POST /v1/execute` JSON | `broker` enforces `ALLOWED_IMAGES`, `ALLOWED_COMMANDS`, env/policy ceilings; no mount/cap/flag fields exist in schema; `agentforge-app` cannot reach `docker-proxy:2375` directly | **Low** (mitigated by broker schema & gatekeeper) |
| **T3: Compromised `agentforge-execution-broker` abuses `docker-proxy`** | Exploits broker dependency/process, then calls `POST /containers/create` (`Privileged=true`, `/` bind) or `PUT /containers/agentforge-keycloak-iso/archive` or `GET /containers/agentforge-app/archive` | Broker runs UID `10001`, `RO=true`, `CapDrop=[ALL]`, `no-new-privileges`, `1 CPU`/`512MB`, internal-only access behind bearer token, and never executes workspace code directly on broker host | **Medium (`F-4.5`)**: if broker process is compromised, `docker-proxy` imposes **no** container-body or target-container boundary (`CONTAINERS=1` + `POST=1`) |
| **T4: Lateral compromise of `agentforge-docker-proxy`** | Targets HAProxy `User=root`, `RO=false`, `CapDrop=null` via `broker-internal` | Proxy listens only on `broker-internal` (`internal: true`), `0` host ports, `no-new-privileges:true`, `128M` RAM cap | **Low (`F-4.1`)**: requires prior broker compromise + HAProxy memory/socket exploit |

---

## 6. Proxy Hardening Options & Compatibility Assessment (Stage 3)

| Proposed Hardening | Security Benefit | Compatibility Risk / Breaking Impact | Required Regression Tests |
|---|---|---|---|
| **Set `EVENTS=0` (and `SYSTEM=0`)** | Eliminates streaming `/events` & unneeded `/system` routes | Minimal (`docker version` / `_ping` / `info` do not require `EVENTS`; verify `CLIDockerClient.is_available()` uses `/version` or `/info` cleanly) | `CLIDockerClient.is_available()` against proxy with `EVENTS=0`, `SYSTEM=0` |
| **Mount `/var/lib/haproxy` & `/run` as `tmpfs` and enable `read_only: true` on `docker-proxy`** | Prevents persistent filesystem tampering inside `docker-proxy` | **Low risk:** matches `tls-proxy` pattern; must size tmpfs cleanly so `pidfile /run/haproxy.pid` & `server-state-file /var/lib/haproxy/server-state` remain writable | Compose startup + `docker-proxy` health / `/_ping` after container boot |
| **Drop unused Linux caps (`cap_drop: [ALL]`, minimal `cap_add: [DAC_OVERRIDE]` or socket GID group matching for non-root UID)** | Shrinks root/cap privilege inside `docker-proxy` | **Medium risk on Windows Docker Desktop / Linux:** `/var/run/docker.sock` inside WSL2 VM is `srw-rw---- root:root`; removing `root`/`DAC_OVERRIDE` without `group_add` matching host socket GID breaks `docker-proxy` socket connect (`EACCES`) | Test inside target Linux host + WSL2 Docker Desktop with real `docker -H tcp://docker-proxy:2375 version` |
| **Replace or front `tecnativa/docker-socket-proxy` with custom method+path+JSON-body-validating proxy (or dedicated rootless sandbox Docker host/VM)** | **Closes `F-4.5` completely:** blocks `kill`/`restart`/`exec`/`DELETE`/`archive` on non-`agentforge-sbx-*` containers, blocks non-`agentforge-ws-*` volumes, rejects `Privileged`/`Binds`/`CapAdd` on `POST /containers/create`, blocks `IMAGES` mutation | **High engineering impact if custom proxy misses a Docker CLI Engine call:** `CLIDockerClient` relies on `POST /volumes/create`, `DELETE /volumes/{vol}`, `POST /containers/create`, `PUT /containers/{sbx}/archive` (`docker cp`), `POST /containers/{sbx}/start`, `POST /containers/{sbx}/attach` (or `wait`/`logs`), `DELETE /containers/{sbx}` (some calls vary slightly across Docker CLI versions). Alternatively, running `CLIDockerClient` on `agentforge-execution-broker` directly via vetted Docker Engine HTTP SDK calls through a dedicated validating proxy eliminates CLI flag/archive ambiguity | Full matrix unit + integration tests: deny `POST /containers/agentforge-app/*`, deny `Privileged=true`, allow full `agentforge-sbx-*` lifecycle including `PUT /containers/agentforge-sbx-*/archive` (`docker cp`) |

---

## 7. Stage 4 Isolated Regression Test Results

Executed offline in isolated temporary workspace/DB/artifact directories (`AGENTFORGE_DISABLE_DOTENV=1`, `AGENTFORGE_FORBIDDEN_DB_PATH=D:\00. GITHUB\AgentForge\agentforge.db`):

| Test Suite | Result | Duration / Notes |
|---|---|---|
| `tests/unit/test_docker_isolation.py` | **123 passed** | Broker auth (`500`/`401`/`200`/lifespan), gatekeeper API/CLI payloads, policy limits, path traversal |
| `tests/unit/test_docker_runner.py` | **9 passed** | No host fallback, timeout, command reject, hardened CLI args |
| `tests/unit/test_execution_policy.py` | **22 passed** | Profile mapping, shell injection block, env filtering, bounds |
| `tests/unit/test_workspace_security.py` | **20 passed, 1 skipped** | Workspace isolation & cleanup guards (`test_validate_workspace_path_detects_symlink_escape` skipped on Windows due to OS symlink privilege) |
| `tests/integration/test_execution_security.py` | **5 passed** | No host fallback, traversal/protected-path patch blocks, bounds, size limit |
| `tests/unit/test_phase2a_auth_hardening.py` | **4 passed** | `/api/v1/execution/*` RBAC & cross-tenant `404` isolation |
| **Combined Exit Status** | **`183 passed, 1 skipped` (`exit 0`, 96.00s)** | Zero source or test files modified during Phase 4.1 |

---

## 8. Severity Reassessment & Disposition (Stage 5)

| Finding ID | Severity | Status / Decision | Justification |
|---|---|---|---|
| **F-4.1** | **Low** | **Retained Low** (narrowed to proxy container runtime hardening) | `agentforge-docker-proxy` runs `User=root`, `ReadonlyRootfs=false`, `CapDrop=null`, `EVENTS=1` to accommodate upstream HAProxy & `srw-rw---- root:root` Docker Desktop socket permissions; mitigated by `0` host ports, `broker-internal` isolation, and `no-new-privileges:true`. |
| **F-4.5** | **Medium** | **New / Reclassified Proxy Scope Finding** | Live probes & `/tmp/haproxy.cfg` inspection proved `CONTAINERS=1` + `POST=1` in `tecnativa/docker-socket-proxy` opens all HTTP methods (`PUT`, `DELETE`, `POST`), bypasses `ALLOW_RESTARTS=0` (`kill`/`restart`/`pause`/`update`/`rename`), permits `POST /containers/*/exec`, allows `GET`/`PUT /containers/*/archive` against peer containers (`agentforge-app`, `agentforge-keycloak-iso`), allows image/volume deletion, and passes arbitrary `/containers/create` JSON bodies. Mitigated upstream by `SandboxExecutionBroker` + hardened broker runtime, leaving **Medium** residual risk if the broker process itself were compromised. |
| **F-4.2** | **Informational** | **Open Gate** | Live non-exploit execution (`POST /v1/execute` → `docker-proxy` → `agentforge-sandbox`) & `tests/integration/test_docker_runtime_isolation.py` have not yet been executed in Phases 4 / 4.1. |
| **F-4.3** | **Informational** | **Platform Constraint** | `test_validate_workspace_path_detects_symlink_escape` skipped on Windows (requires elevated symlink privilege; verified on Linux CI). |
| **F-4.4** | **Informational** | **Pending Cutover** | Uncommitted Phase 3.1 `F-3.1` logout Origin fix remains local in working tree and not yet deployed in running `agentforge-app`. |

**Explicit Stage 5 Answers:**
- **Does F-4.1 remain Low?** Yes for proxy container runtime configuration (`User=root`, `RO=false`, `CapDrop=null`, `EVENTS=1`), while the newly proven HAProxy ACL over-permission (`CONTAINERS=1 + POST=1` prefix bypass overriding `ALLOW_RESTARTS=0` & cross-container scope) is classified separately as **F-4.5 (`Medium`)**.
- **Is the broker a sufficient security boundary?** **Yes** against end users and compromised `agentforge-app`; **No** as an isolation boundary *between* a compromised broker process and peer host containers/Docker daemon (where `docker-proxy` currently provides only weak path filtering).
- **Is proxy-level hardening required?** Low-risk hardening (`EVENTS=0`, `SYSTEM=0`, `read_only` + HAProxy `tmpfs`) is straightforward maintenance hygiene; **if threat model assumes potential compromise of `agentforge-execution-broker` (e.g., multi-tenant untrusted execution)**, replacing `tecnativa/docker-socket-proxy` with a custom payload/prefix-validating proxy or rootless remote sandbox daemon is required.
- **Does runtime execution testing remain an outstanding gate?** **Yes.**
- **Can the current system be considered production-ready?** **Conditional (`NOT UNRESERVEDLY READY`)** — requires (1) rebuilding/deploying Phase 3.1 `F-3.1`, (2) running an authorized live non-exploit `broker → proxy → sandbox` end-to-end verification, and (3) either accepting/documenting `F-4.5` for single-tenant trusted-operator hosting or deploying a body/prefix-enforcing Docker proxy.

---

## 9. Explicit Untested Areas

Per Phase 4.1 strict read-only boundaries, the following were **intentionally not executed**:
- Actual `POST /v1/execute` or `POST /containers/create` execution against the live Docker daemon (`tests/integration/test_docker_runtime_isolation.py`).
- Mutating `POST /images/create`, `DELETE` on real volumes/containers, or `PUT /containers/{real_id}/archive`.
- Live Linux `os.symlink()` unit test (`test_validate_workspace_path_detects_symlink_escape`).

---

## 10. Final Preservation Evidence

Verified immediately after Stage 4 tests:
- **Running Containers (7/7 healthy/running, `restarts=0`):**
  - `agentforge-app` (`37ae73b72277...`, `restarts=0`)
  - `agentforge-execution-broker` (`41b215506177...`, `restarts=0`)
  - `agentforge-docker-proxy` (`6a6fab65e11f...`, `restarts=0`)
  - `agentforge-frontend` (`87d02740bfc3...`, `restarts=0`)
  - `agentforge-tls-proxy` (`5ff54315b546...`, `restarts=0`)
  - `agentforge-keycloak-iso` (`b112e7fced85...`, `restarts=0`, healthy)
  - `agentforge-kc-postgres-iso` (`5b8ae26c506f...`, `restarts=0`, healthy)
- **Networks & Volumes:** Unchanged (`12` networks, `12` volumes).
- **Database, Workspaces & Artifacts:**
  - `GET https://127.0.0.1:3443/api/v1/ready` → `200`
  - `/app/agentforge-storage/agentforge.db` unchanged: `SHA-256 = 0abe83fc2e91d690fbb2837a4923d1665361d00bbae483ec23f1c4d27ac91c5b`, `mtime = 1798713599`, `schema_migrations = 5`, `execution_reports = 0`, `generation_history = 0`, `approval_requests = 0`, `workflows = 0`, `users = 2`
  - `/app/agentforge-broker-workspaces` empty (`total 8`); `/app/agentforge-workspaces` (`2` files) and `/app/agentforge-artifacts/generation` (`10` `.patch` files) unchanged
- **Git State:** `main` at `45777f0835c497bb69999246550bbd26a1c99ba2`; no source/config/test files modified; only [docs/phase_5_19_3_phase4_1_socket_proxy_security_report.md](file:///D:/00.%20GITHUB/AgentForge/docs/phase_5_19_3_phase4_1_socket_proxy_security_report.md) added beyond preserved Phase 3.1 working-tree files.

**Stopping here and awaiting explicit user authorization before Phase 5 or any remediation.**
