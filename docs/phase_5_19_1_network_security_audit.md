# Phase 5.19.1 — Network Security, Port Binding & Production Compose Audit

- **Repository:** `D:\00. GITHUB\AgentForge` (`main`)
- **Audit Mode:** Live `docker inspect` / network inspection, host socket listening checks (`Get-NetTCPConnection` + loopback TCP connect probes), and Docker Compose schema validation (`docker compose config -q`).

---

## 1. Live Container Port Binding & Wildcard `:8000` Diagnosis (Finding B)

Live host listening sockets (`Get-NetTCPConnection -State Listen`) and `docker inspect` show:

| Container | Running Image ID | `HostConfig.PortBindings` | OCI `ExposedPorts` | Assessment |
|---|---|---|---|---|
| `agentforge-tls-proxy` | `nginx:1.27-alpine` | `127.0.0.1:3443->443/tcp` | `80/tcp, 443/tcp` | Loopback-only (`127.0.0.1`) |
| `agentforge-frontend` | `8e13a31c4a18` (`0.11.0-pre54`) | `127.0.0.1:3000->8080/tcp` | `8080/tcp` | Loopback-only (`127.0.0.1`) |
| `agentforge-keycloak-iso` | `quay.io/keycloak/keycloak:26.1.4` | `127.0.0.1:18445->8443/tcp` | `8080, 8443, 9000` | Loopback-only (`127.0.0.1`) |
| `agentforge-kc-postgres-iso` | `postgres:16.8-alpine` | `{}` | `5432/tcp` | Internal only (`PORT_5432_REACHABLE=False`) |
| `agentforge-execution-broker` | `74a00dfdb54d` | `{}` | `8000/tcp` *(base metadata)* | Internal only (`PORT_8001_REACHABLE=False`) |
| `agentforge-docker-proxy` | `tecnativa/docker-socket-proxy:latest` | `{}` | `2375/tcp` | Internal only (`PORT_2375_REACHABLE=False`) |
| `agentforge-app` | `0b3517eea43b` (`0.11.0-pre54`) | **`{"8000/tcp":[{"HostIp":"","HostPort":"8000"}]}`** (`0.0.0.0:8000` / `[::]:8000`) | `8000/tcp` | **Stale pre-`23eae4b` container wildcard binding** |

- **Why `agentforge-app` is wildcard-bound live:** Container `agentforge-app` was created `2026-12-28T19:25:34Z` (`docker-compose.yml` + `scratch/docker-compose.4f-cutover.yml`) **before** commit `23eae4bfd6436e63ed45dd130069114dc83febcf` (`2026-12-29 15:56 +0530`) hardened `docker-compose.yml` from `"8000:8000"` to `"127.0.0.1:8000:8000"`.
- **Sensitive Internal Ports Unreachable on Host:** Direct TCP probes against `127.0.0.1` ports `8001` (`execution-broker`), `2375` (`docker-proxy`), `5432` (`postgres`), and `9000` (`keycloak` management) all returned `False` (connection refused).
- **Script Audit Clarification Added:** In [`scripts/docker_health_audit.ps1`](../scripts/docker_health_audit.ps1), each container now explicitly reports `host_port_bindings` (from `.HostConfig.PortBindings`) and `has_wildcard_host_port`, separating non-published OCI `EXPOSE` metadata (`8000/tcp` on `agentforge-execution-broker` from base `Dockerfile` stage) from real host port bindings.

---

## 2. Live Docker Network Isolation & Production Subnet Conflict (Finding C)

| Network | `Internal` Flag | Live Subnet | Connected Running Containers |
|---|---|---|---|
| `agentforge-internal` | **`true`** | `172.19.0.0/16` | `execution-broker` (`.2`), `agentforge-app` (`.3`), `frontend` (`.4`), `tls-proxy` (`.5`) |
| `broker-internal` | **`true`** | `172.20.0.0/16` | `docker-proxy` (`.2`), `execution-broker` (`.3`) |
| `keycloak-internal` | **`true`** | — | *(0 running containers; used by exited dev Keycloak)* |
| `agentforge_default` | `false` | `172.18.0.0/16` | `agentforge-app` (`.2`), `frontend` (`.3`), `tls-proxy` (`.4`) |
| `kc-iso-net` | `false` | `172.24.0.0/16` | `keycloak-iso` (`.2`), `kc-postgres-iso` (`.3`), `agentforge-app` (`.4`) |

- **Isolation Verification:** `agentforge-execution-broker` reaches `docker-proxy` via internal network `broker-internal`, while `agentforge-app` reaches `execution-broker:8001` via internal network `agentforge-internal` and has **no** route to `docker-proxy`.
- **Important Cutover Finding (Subnet Mismatch):** [`docker-compose.prod.yml`](../docker-compose.prod.yml) defines `agentforge-internal` with IPAM subnet `${AGENTFORGE_INTERNAL_SUBNET:-172.30.10.0/24}` (`ip_range: 172.30.10.0/25`) and assigns static IP `${TLS_PROXY_INTERNAL_IP:-172.30.10.250}` to `tls-proxy` to enforce `RATE_LIMIT_TRUSTED_PROXIES=["172.30.10.250/32"]`. Because the live legacy network `agentforge-internal` uses `172.19.0.0/16`, transitioning to `docker-compose.prod.yml` requires stopping the legacy stack (preserving volumes) and removing/recreating `agentforge-internal` cleanly (`docs/phase_5_19_1_cutover_plan.md`).

---

## 3. Production Compose Exposure Verification (Finding D)

Validated static configuration (`docker compose config -q`, exit code `0`) on:
- `docker-compose.yml` (`ec=0`)
- `docker-compose.yml` + `docker-compose.frontend.yml` (`ec=0`)
- `docker-compose.yml` + `docker-compose.keycloak.yml` (`ec=0` with required local env placeholders)
- `docker-compose.prod.yml` (`ec=0`)
- `docker-compose.prod.yml` + `deploy/secrets/docker-compose.secrets.example.yml` (`ec=0`)

Confirmed security invariants in `docker-compose.prod.yml`:
1. Zero `ports:` entries on `docker-proxy`, `execution-broker`, `agentforge`, and `frontend`.
2. Only `tls-proxy` (`nginx:1.27-alpine@sha256:65645c...`, UID/GID `101:101`, `read_only: true`, `cap_drop: ALL`, `no-new-privileges:true`) binds a host port: `${AGENTFORGE_HTTPS_BIND:-127.0.0.1}:${AGENTFORGE_HTTPS_PORT:-3443}:8443`.
3. `agentforge` enforces `HOST_EXECUTION_FALLBACK_ALLOWED=false`, `AUTO_MERGE_ALLOWED=false`, `OIDC_ENABLED=true`, `OIDC_ALLOW_INSECURE_HTTP=false`, `BFF_COOKIE_SECURE=true`, `RATE_LIMIT_ENABLED=true`, `RATE_LIMIT_FAIL_CLOSED=true`, `RATE_LIMIT_TRUSTED_PROXIES=["172.30.10.250/32"]`, and mounts only `agentforge-internal` + `agentforge-egress`.
4. `frontend` runs non-root read-only Nginx on `agentforge-internal` only (`8080` unexposed to host).

- **Compose Fix Validated:** YES (`docker-compose.yml` loopback `127.0.0.1:8000:8000`; `docker-compose.prod.yml` zero backend/frontend/broker/proxy host ports).
- **Live Runtime Fix Applied:** NO — Awaiting explicit cutover authorization.
