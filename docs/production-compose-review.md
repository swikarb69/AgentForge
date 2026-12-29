# AgentForge — Production Docker Compose & Hardening Review

- **Target File:** [`docker-compose.prod.yml`](../docker-compose.prod.yml)
- **Supporting Dockerfiles:** [`Dockerfile`](../Dockerfile), [`frontend/Dockerfile`](../frontend/Dockerfile), [`sandbox/Dockerfile`](../sandbox/Dockerfile)
- **Status Legend:** Static Configuration = **Verified** (`config -q` + `nginx -t` + Unit Tests) | Isolated Staging Rehearsal = **Verified (Phase 5.4 / 5.4.1 CONDITIONAL PASS)** | Production Host Execution = **Pending Provisioning**

---

## 1. Supply-Chain & Image Digest Review

| Service / Image Reference | Digest Pin Status | Runtime User | Notes |
|---|---|---|---|
| `docker-proxy`: `tecnativa/docker-socket-proxy@sha256:be1ac64f...` | **Pinned by SHA-256** | Upstream container | Restricted Docker API flags (`BUILD=0`, `EXEC=0`, `SECRETS=0`, `NETWORKS=0`, `:ro` socket) |
| `tls-proxy`: `nginx:1.27-alpine@sha256:65645c7b...` | **Pinned by SHA-256** | `101:101` (non-root) | Configured with `/tmp`, `/var/run`, `/var/cache/nginx`, `/etc/nginx/conf.d` tmpfs + `/usr/bin/curl` healthcheck |
| `Dockerfile` (`builder`, `app-runtime`) | `python:3.13-slim@sha256:8ecf205d...` **Pinned** | `agentforge` (`10001`) | `app-runtime` omits Docker CLI; builds `agentforge:0.11.0` cleanly |
| `Dockerfile` (`broker-runtime`) | Inherits `app-runtime` (pinned base) | `agentforge` (`10001`) | Adds `docker-cli` + `docker.io` strictly to broker target `agentforge-broker:0.11.0` |
| `frontend/Dockerfile` | `node:24-alpine@sha256:deb5d667...` + `nginxinc/nginx-unprivileged:1.27-alpine@sha256:65e3e85d...` **Pinned** | `101:101` (non-root) | Serves static compiled Vite bundle + internal `/api/` proxy; `wget` healthcheck |
| `sandbox/Dockerfile` | `python:3.13-slim@sha256:8ecf205d...` **Pinned** | `sandboxuser` (`10001`) | Sandbox executions run `--network none`, `--read-only`, `--cap-drop ALL`. When publishing to a remote production registry, pin internal built images (`agentforge*`) by pushed registry digest too. |

---

## 2. Hardening Control-by-Control Verification

1. **Ingress & Network Segmentation:**
   - `agentforge` (`8000`) and `frontend` (`8080`) define **zero** `ports:` bindings — inaccessible from host interfaces or external internet.
   - `tls-proxy` publishes `${AGENTFORGE_HTTPS_BIND:-127.0.0.1}:${AGENTFORGE_HTTPS_PORT:-3443}:8443` on `edge-public` (default loopback host port `3443` to container port `8443`; configure `0.0.0.0:443:8443` for direct public HTTPS ingress).
   - `agentforge-internal` and `broker-internal` are declared `internal: true`.
   - Only `agentforge` joins `agentforge-egress` (outbound Keycloak OIDC/JWKS, Gemini API, GitHub API). `execution-broker` and `docker-proxy` share `broker-internal` exclusively.
2. **Privilege, Filesystem & Resource Controls:**
   - `read_only: true`, `cap_drop: [ALL]`, and `no-new-privileges:true` enforced across `execution-broker`, `agentforge`, `frontend`, and `tls-proxy` (`no-new-privileges:true` on `docker-proxy`).
   - Appropriate writable `tmpfs` mounts (`/tmp` on `agentforge`/`execution-broker`; `/tmp`, `/var/cache/nginx` on `frontend`; `uid=101,gid=101` tmpfs mounts on `tls-proxy`).
   - Explicit CPU/Memory `deploy.resources.limits`: `docker-proxy` (`0.50 CPU / 128M`), `execution-broker` (`1.00 CPU / 512M`), `agentforge` (`2.00 CPU / 1G`), `frontend` (`0.50 CPU / 256M`), `tls-proxy` (`0.50 CPU / 256M`).
3. **Health Checks, Restarts & Volumes:**
   - `restart: unless-stopped` on all 5 services.
   - Startup dependencies enforce `docker-proxy -> execution-broker (healthy) -> agentforge (healthy) -> frontend (healthy) -> tls-proxy`.
   - Persistent volumes (`agentforge-storage`, `agentforge-artifacts`, `agentforge-workspaces`, `agentforge-broker-workspaces`) are explicitly declared cleanly.
4. **Secret Mounts & Invariants:**
   - `AUTO_MERGE_ALLOWED=false`, `HOST_EXECUTION_FALLBACK_ALLOWED=false`, `OIDC_ENABLED=true`, `OIDC_ALLOW_INSECURE_HTTP=false`, `BFF_COOKIE_SECURE=true`, `API_KEY_AUTH_ENABLED=${API_KEY_AUTH_ENABLED:-false}`, `LOG_FORMAT=json`.
   - `*_FILE` environment placeholders are wired cleanly across `agentforge` and `execution-broker`, ready for read-only secret mounting via [`deploy/secrets/docker-compose.secrets.example.yml`](../deploy/secrets/docker-compose.secrets.example.yml).

---

## 3. Verification Status Summary
- Static validation (`docker compose -f docker-compose.prod.yml config -q` + `nginx -t`): **PASS**.
- Isolated multi-service rehearsal (`agentforge-p54-rehearsal` + `13` broker tests): **CONDITIONAL PASS** (see [phase-5.4.1-independent-evidence-audit.md](phase-5.4.1-independent-evidence-audit.md) for Chromium CA / live positive release staging prerequisites).
- Live production cutover: **NOT EXECUTED / PENDING OPERATOR PROVISIONING**.
