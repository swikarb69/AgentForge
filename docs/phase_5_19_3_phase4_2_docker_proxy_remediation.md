# AgentForge — Phase 5.19.3 Phase 4.2: Docker Socket Proxy Least-Privilege Remediation (`F-4.5`)

**Date:** 2027-01-01  
**Branch:** `main`  
**Baseline HEAD:** `45777f0835c497bb69999246550bbd26a1c99ba2`  
**Scope:** Source, Compose, HAProxy template, isolated tests, and local commits (live runtime untouched pending explicit deployment authorization)

---

## 1. Original F-4.5 Finding & Root Cause

During Phase 4.1 (`docs/phase_5_19_3_phase4_1_socket_proxy_security_report.md`), inspection of `/tmp/haproxy.cfg` inside `tecnativa/docker-socket-proxy` and live non-mutating probes established **F-4.5 (Medium)**:

1. **`POST=1` opens all HTTP methods:** HAProxy rule `http-request deny unless METH_GET || { env(POST) -m bool }` lacks a method constraint on `{ env(POST) -m bool }`, admitting `POST`, `PUT`, `DELETE`, `PATCH`, and `OPTIONS` globally.
2. **Unanchored `CONTAINERS=1` prefix rule overrides `ALLOW_RESTARTS=0` and `EXEC=0`:** In upstream `haproxy.cfg.template`, `{ path,url_dec -m reg -i ^(/v[\d\.]+)?/containers } { env(CONTAINERS) -m bool }` matches **all `/containers/*` paths** after `ALLOW_RESTARTS=0` fails to match, silently permitting `kill`, `restart`, `pause`, `unpause`, `update`, `rename`, `DELETE`, `POST /containers/{id}/exec`, `GET`/`PUT /containers/{id}/archive`, and arbitrary uninspected `POST /containers/create` JSON bodies against **all** host containers (`agentforge-app`, `agentforge-keycloak-iso`, `agentforge-tls-proxy`, etc.).
3. **Unnecessary image/volume/event/system mutations:** `IMAGES=1`, `VOLUMES=1`, `SYSTEM=1`, and default `EVENTS=1` allowed arbitrary image pulls/deletes, deletion of non-sandbox volumes, and event streaming.

---

## 2. Original vs. Remediated API Permission Matrix

| Docker API Operation | Caller | Required? | Before (`F-4.5`) | After (Layer 2 `docker-proxy` + Layer 1 `docker-socket-backend`) | Scope / Impact |
|---|---|---|---|---|---|
| `HEAD` / `GET /_ping`, `GET /version`, `GET /info` | `CLIDockerClient.is_available`, CLI preflight, healthcheck | **Yes** | Allowed (`200`) | **Allowed** (empty query only) | Read-only daemon health |
| `GET /images/agentforge-sandbox(:latest\|:0.11.0)/json` | Image inspection | Optional RO | Allowed (all `/images/*`) | **Allowed** (allowlisted sandbox refs only, empty query) | Read-only metadata |
| `POST /volumes/create` | `docker volume create agentforge-ws-<12hex>` | **Yes** | Allowed (any name/driver) | **Allowed** ONLY when JSON `Name` matches `^agentforge-ws-[0-9a-f]{12}$`, `Driver in ("", "local")`, empty `DriverOpts` | Per-execution volume only |
| `DELETE /volumes/agentforge-ws-<12hex>` | `CLIDockerClient` cleanup | **Yes** | Allowed (any volume) | **Allowed** strictly for `agentforge-ws-[0-9a-f]{12}` | Prevents `agentforge-storage` delete |
| `POST /containers/create` | `docker create --name agentforge-sbx-<12hex>` | **Yes** | Allowed (no JSON body check) | **Allowed** ONLY with `?name=agentforge-sbx-<12hex>`, valid sandbox image, `User=10001:10001`, `Privileged=false`, `ReadonlyRootfs=true`, `CapDrop=[ALL]`, `no-new-privileges:true`, `NetworkMode=none`, sandbox-only `Binds` (`agentforge-ws-<12hex>:/sandbox/workspace`), `Memory<=512MB`, `NanoCpus<=2e9`, `PidsLimit<=64`, allowlisted `Cmd`/`Env`; registers returned `64-hex` ID | Closes privileged/bind/escape vector |
| `GET /containers/<sbx>/json` | `docker start -a` preflight | **Yes** | Allowed (all containers) | **Allowed** strictly for `agentforge-sbx-<12hex>` or tracked `64-hex` sandbox ID | Peer containers denied (`403`) |
| `HEAD` / `PUT /containers/<sbx>/archive` | `docker cp` workspace upload | **Yes** | Allowed (all containers, all paths, `GET` also open) | **Allowed** (`HEAD`/`PUT` only) for sandbox ID, `path` strictly under `/sandbox`, upload capped (`16 MB`); **`GET /archive` DENIED (`403`)** | Prevents arbitrary container read/write |
| `POST /containers/<sbx>/(attach\|wait\|start\|stop)` | `docker start -a` (`101 Switching Protocols` stream) | **Yes** | Allowed (all containers) | **Allowed** strictly for sandbox ID / tracked `64-hex` ID | Peer lifecycle denied (`403`) |
| `DELETE /containers/<sbx>` | `docker rm -f` cleanup | **Yes** | Allowed (all containers) | **Allowed** strictly for sandbox ID / tracked `64-hex` ID; revokes tracked `64-hex` ID | Peer container delete denied (`403`) |
| Peer container `kill`, `restart`, `pause`, `unpause`, `update`, `rename`, `exec`, `logs`, `export`, `GET /containers/json` | Unauthorized | **No** | Allowed/reached daemon (`kill`/`restart`/`pause`/`exec` bypassed `ALLOW_RESTARTS=0`) | **DENIED (`403`)** at **both** Layer 2 (`docker-proxy`) and Layer 1 (`haproxy.cfg.template`) | Eliminates peer tampering & RCE setup |
| Image pull/delete/build, non-sandbox volumes, `networks`, `secrets`, `services`, `swarm`, `configs`, `nodes`, `plugins`, `tasks`, `auth`, `events`, `system` | Unauthorized | **No** | `IMAGES`/`VOLUMES`/`SYSTEM`/`EVENTS` allowed | **DENIED (`403`)** at **both** layers | Eliminates cluster/registry/host ops |

---

## 3. Chosen Architecture & Alternatives Considered

- **Rejected Alternative A (Env-var-only tuning on `tecnativa/docker-socket-proxy`):** Setting `ALLOW_RESTARTS=0` and `EXEC=0` is proven insufficient whenever `CONTAINERS=1` + `POST=1` are set, and stock HAProxy templates cannot validate JSON bodies (`POST /containers/create`, `POST /volumes/create`) or query paths (`archive?path=...`).
- **Rejected Alternative B (Replacing `tecnativa/docker-socket-proxy` completely without Layer 1):** Mounting `/var/run/docker.sock` directly into Python increases exposure of the Python HTTP parser.
- **Selected Two-Layer Architecture (`docker-proxy` → `docker-socket-backend`):**
  1. **Layer 1 — `docker-socket-backend` (`tecnativa/docker-socket-proxy@sha256:be1ac64f...`):** Retains the pinned upstream HAProxy image, attaches **solely** to `docker-socket-internal` (`internal: true`), runs with `read_only: true` + `tmpfs` (`/tmp`, `/run`, `/var/lib/haproxy`), mounts `/var/run/docker.sock:ro`, and enforces our custom strict `./deploy/docker-proxy/haproxy.cfg.template:ro` (explicit HTTP methods, anchored paths, sandbox ID regexes, no `env(CONTAINERS)` / `env(POST)` catch-all).
  2. **Layer 2 — `docker-proxy` (`agentforge:0.11.0`, `backend/app/execution/docker_proxy.py`):** Runs **non-root (`agentforge`, UID `10001`)**, `read_only: true`, `cap_drop: [ALL]`, `no-new-privileges:true`, with **zero `/var/run/docker.sock` mount**. Parses HTTP/1.1 cleanly with smuggling guards, canonicalizes paths (rejecting `%` in path segments, `//`, `..`, `\`, malformed version prefixes, trailing slashes, duplicate/unexpected query params), validates `POST /containers/create` & `POST /volumes/create` JSON payloads via `SandboxContainerPayloadValidator` + `BrokerServerSecurityPolicy` + `ExecutionPolicyEnforcer`, tracks/revokes created `64-hex` sandbox container IDs cleanly across `docker create` → `start -a` (`101 Switching Protocols` raw TCP relay) → `rm -f`, and proxies chunked `PUT /archive` streams up to `16 MB`.

---

## 4. Implementation Details

- **Added:** `backend/app/execution/docker_proxy.py` (`AuthorizedDockerProxyPolicy`, `DockerAPIAuthorizationProxy`, `serve_proxy`)
- **Added:** `deploy/docker-proxy/haproxy.cfg.template`
- **Modified:** `docker-compose.yml` & `docker-compose.prod.yml` (split `docker-socket-backend` on `docker-socket-internal` + hardened `docker-proxy` bridging `broker-internal` and `docker-socket-internal`; preserved `AUTO_MERGE_ALLOWED=false`, `HOST_EXECUTION_FALLBACK_ALLOWED=false`, `EXECUTION_BROKER_AUTH_TOKEN`, pinned `be1ac64f...` digest)
- **Added:** `tests/unit/test_docker_proxy.py` (133 unit, adversarial bypass, payload, Compose/HAProxy invariant, and live-loopback async proxy server tests including HTTP smuggling rejection, `101 Switching Protocols` stream relay, chunked `PUT /archive`, `413` oversize cutoff, and `502` fail-closed upstream down)

---

## 5. Stage 5 Verification Results

### 5.1 Isolated Backend Pytest Suites (Post-Final Edit)
Executed with `AGENTFORGE_DISABLE_DOTENV=1`, `AGENTFORGE_FORBIDDEN_DB_PATH=D:\00. GITHUB\AgentForge\agentforge.db`, and isolated temp DB/workspace/artifact dirs:

| Suite | Result | Notes |
|---|---|---|
| `tests/unit/test_docker_proxy.py` | **133 passed** | All A–E & Compose/HAProxy invariant tests |
| `tests/unit/test_docker_isolation.py` | **123 passed** | Broker auth (`500`/`401`/`200`/lifespan), gatekeeper, policy ceilings |
| `tests/unit/test_docker_runner.py` | **9 passed** | No host fallback, timeouts, hardened CLI args |
| `tests/unit/test_execution_policy.py` | **22 passed** | Profile/command allowlists, shell injection blocking |
| `tests/unit/test_execution_models.py` | **12 passed** | Policy & model constraints |
| `tests/unit/test_workspace_security.py` | **20 passed, 1 skipped** | `test_validate_workspace_path_detects_symlink_escape` skipped on Windows (requires elevated symlink privilege; verified on Linux CI) |
| `tests/unit/test_security_hardening.py` | **22 passed** | Socket isolation & prod Compose hardening invariants |
| `tests/integration/test_execution_security.py` | **5 passed** | End-to-end execution rejection controls |
| `tests/integration/test_execution_pipeline.py` | **3 passed** | Execution API + service pipeline |
| `tests/unit/test_phase2a_auth_hardening.py` | **4 passed** | Repository ACL enforcement & cross-tenant `404` |
| `tests/unit/test_phase5_14_service_histories.py` | **15 passed** | Durable SQLite persistence |
| **Total** | **368 passed, 1 skipped (`exit 0`, 144.46s)** | *Note:* Live host-daemon `test_docker_runtime_isolation.py` & `test_compose_broker_runtime.py` omitted per non-mutating Phase 4.2 rule |

### 5.2 Compose Config & Static Analysis Gates (Post-Final Edit)
- `docker compose -f docker-compose.yml config -q` → exit `0`
- `docker compose -f docker-compose.prod.yml config -q` → exit `0`
- `ruff check backend scripts tests` → exit `0` (`All checks passed!`)
- `ruff format --check backend scripts tests` → exit `0` (`247 files already formatted`)
- `mypy backend scripts` → exit `0` (`Success: no issues found in 144 source files`)
- `mypy --platform linux backend scripts` → exit `0` (`Success: no issues found in 144 source files`)
- `bandit -r backend -c pyproject.toml -q` → exit `0` (`0` issues)

---

## 6. Updated Severity, Limitations & Operational Readiness

- **F-4.5 Disposition:** **Remediated in source/configuration (`Medium` → `Pending Runtime Deployment & E2E Verification`)**. Proxy-level method, path, container-ID, volume-name, archive-path, and JSON payload enforcement is active in both layers; full runtime closure requires rebuilding `agentforge:0.11.0`, recreating the Compose stack under an authorized deployment phase, and running `tests/integration/test_compose_broker_runtime.py` against the deployed two-layer proxy.
- **Remaining Limitations:**
  1. **Deployment pending:** Running containers still execute pre-4.2 `agentforge-docker-proxy` (`tecnativa/docker-socket-proxy` without custom template or Layer 2 guard) until authorized rebuild/cutover.
  2. **`docker-socket-backend` root UID (`F-4.1`, Low):** Retains `root` UID solely to access `srw-rw---- root:root` `/var/run/docker.sock:ro` inside Docker Desktop WSL2, now strictly isolated on `docker-socket-internal` with `read_only: true`, `tmpfs`, `64M` RAM, and custom least-privilege `haproxy.cfg.template`.
  3. **Live runtime `haproxy -c` & E2E smoke:** Must run during authorized deployment / CI pipeline (`compose-and-config-validation` and `broker-compose-e2e`).

---

## 7. Deployment & Rollback Considerations

- **Runtime Deployment Requirements:** Under an authorized maintenance window: rebuild `agentforge:0.11.0` (`docker compose -f docker-compose.prod.yml build agentforge docker-proxy`) and recreate `docker-socket-backend`, `docker-proxy`, and `execution-broker` (creating `docker-socket-internal`), keeping persistent volumes untouched.
- **Rollback Plan:** Revert Compose service topology to the pre-4.2 single-container `docker-proxy` definition (`45777f0835c497bb69999246550bbd26a1c99ba2`) while retaining `execution-broker` and all volumes.

---

## 8. Stage 7 Production Preservation Proof

Verified immediately before committing:
- **7 active containers unchanged (`restarts=0`):** `agentforge-app` (`37ae73b72277...`), `agentforge-execution-broker` (`41b215506177...`), `agentforge-docker-proxy` (`6a6fab65e11f...`), `agentforge-frontend` (`87d02740bfc3...`), `agentforge-tls-proxy` (`5ff54315b546...`), `agentforge-keycloak-iso` (`b112e7fced85...`, healthy), `agentforge-kc-postgres-iso` (`5b8ae26c506f...`, healthy).
- **Volumes & Networks unchanged:** `12` volumes, `12` networks.
- **Live Readiness & Data unchanged:** `GET https://127.0.0.1:3443/api/v1/ready` → `200`; `/app/agentforge-storage/agentforge.db` `SHA-256 = 0abe83fc2e91d690fbb2837a4923d1665361d00bbae483ec23f1c4d27ac91c5b`, `mtime = 1798713599`, `schema_migrations = 5`, `execution_reports = 0`, `generation_history = 0`, `approval_requests = 0`, `workflows = 0`, `users = 2`; `/app/agentforge-broker-workspaces` empty (`total 8`); `2` workspace files and `10` generation `.patch` files untouched; backups untouched; zero secrets exposed.
