# AgentForge — Production Network & Security Architecture

**Audited Baseline:** `3ab9fafbf6f6cbe6561ce6a9751c62e953afb80d` (`main`)  
**Primary Sources:** [`docker-compose.prod.yml`](../docker-compose.prod.yml), [`deploy/nginx/agentforge-tls.conf.template`](../deploy/nginx/agentforge-tls.conf.template), [`backend/app/core/config.py`](../backend/app/core/config.py), [`backend/app/core/rate_limit.py`](../backend/app/core/rate_limit.py), [`backend/app/main.py`](../backend/app/main.py), [`backend/app/execution/broker.py`](../backend/app/execution/broker.py)

---

## 1. Network Segmentation & Public Exposure Invariant

**Invariant:** **`tls-proxy` (`agentforge-tls-proxy`) is the ONLY public application ingress.** FastAPI backend (`8000`), React SPA Nginx (`8080`), execution broker (`8001`), Docker socket proxy (`2375`), Keycloak database (`5432`), and Keycloak management (`9000`) must **never** be exposed publicly.

```mermaid
flowchart TD
    subgraph PublicZone["Zone 1: Public Untrusted Internet"]
        Client["User Browser / API Caller"]
    end

    subgraph EdgeNet["Zone 2: agentforge-edge-public (TCP 443 -> Container 8443)"]
        TLS["agentforge-tls-proxy (nginx:1.27-alpine, 172.30.10.250)"]
    end

    subgraph AppInternal["Zone 3: agentforge-internal (internal: true, 172.30.10.0/24)"]
        FE["agentforge-frontend (port 8080 internal only)"]
        BE["agentforge-app (port 8000 internal only)"]
        BR["agentforge-execution-broker (port 8001 internal only)"]
    end

    subgraph BrokerInternal["Zone 4: broker-internal (internal: true)"]
        DP["agentforge-docker-proxy (port 2375, socket :ro)"]
        SBX["agentforge-sandbox (--network none)"]
    end

    subgraph EgressNet["Zone 5: agentforge-egress (Outbound HTTPS Only)"]
        KC["External Keycloak 26.x (HTTPS 443)"]
        EXT["Gemini API & GitHub REST (HTTPS 443)"]
    end

    Client -->|"TLS 1.2/1.3 (limit_req_zone)"| TLS
    TLS -->|"/"| FE
    TLS -->|"/api/* (X-Forwarded-For=$remote_addr)"| BE
    BE -->|"Bearer + HTTP"| BR
    BR -->|"TCP 2375"| DP
    DP -.-> SBX
    BE -->|"Outbound TLS Only"| KC
    BE -->|"Outbound TLS Only"| EXT
```

---

## 2. Boundary-by-Boundary Architecture Matrix

| # | Zone / Component | External Reachability | Network(s) | Listening / Bound Port(s) | Key Security Controls & Gaps |
|---|---|---|---|---|---|
| **1** | **Public Ingress Firewall / LB** | Internet (`443/tcp`, optional temporary `80/tcp` ACME) | Public -> Host edge | `443` (external) | **Unprovisioned.** Must block all ports other than `443` (+ restricted `22` admin / optional ACME `80`). |
| **2** | **TLS Reverse Proxy (`tls-proxy`)** | **Yes** (`edge-public`) | `edge-public`, `agentforge-internal` (`172.30.10.250/32`) | Host `${AGENTFORGE_HTTPS_BIND:-127.0.0.1}:${AGENTFORGE_HTTPS_PORT:-3443}:8443` | **Warning:** Compose default binds `127.0.0.1:3443`; set `AGENTFORGE_HTTPS_BIND=0.0.0.0` & `AGENTFORGE_HTTPS_PORT=443` (or upstream host LB) for public ingress. Enforces TLS 1.2/1.3, AEAD ciphers, HSTS, `limit_req_zone` (`30r/m` auth, `180r/m` API), strips spoofed `X-Forwarded-For`/`Forwarded` headers, routes `^/api(/|$)` directly to `agentforge:8000` (bypassing `frontend`). |
| **3** | **Frontend (`agentforge-frontend`)** | **No** (zero `ports:`) | `agentforge-internal` | `8080` internal only | Serves static React 19 Vite bundle as UID `101` (`read_only`, `cap_drop ALL`). *(Dev note: `docker-compose.frontend.yml` exposes `127.0.0.1:3000:8080` for local dev only — never use in prod.)* |
| **4** | **FastAPI Backend (`agentforge-app`)** | **No** (zero `ports:` in `docker-compose.prod.yml`) | `agentforge-internal`, `agentforge-egress` | `8000` internal only | No Docker CLI (`app-runtime`), `read_only`, `cap_drop ALL`, UID `10001`. Trusts ONLY exact `/32` `RATE_LIMIT_TRUSTED_PROXIES=["172.30.10.250/32"]` validated against `AGENTFORGE_INTERNAL_IP_RANGE=172.30.10.0/25` (`config.py`). OpenAPI `/docs`/`/redoc`/`/openapi.json` disabled (`None`), `/metrics` requires auth in prod. *(Dev note: local base `docker-compose.yml` binds `127.0.0.1:8000` — do not deploy base Compose to prod.)* |
| **5** | **Keycloak (`agentforge` realm)** | HTTPS IdP endpoint ONLY (`443/tcp`) | External / IdP DMZ | `443` HTTPS (`9000` mgmt blocked publicly!) | `start` prod mode (`sslRequired="all"`). Never use `docker-compose.keycloak.yml` (`start-dev`, HTTP `8080`) in production. Keep management port `9000` internal-only. |
| **6** | **PostgreSQL (Keycloak / Future App DB)** | **No** | Private DB subnet | `5432` private only | Mandatory TLS (`sslmode=verify-full`), least-privilege roles, never accessible from public internet or sandbox networks. |
| **7** | **Execution Broker (`execution-broker`)** | **No** (zero `ports:`) | `agentforge-internal`, `broker-internal` | `8001` internal only | Enforces constant-time bearer auth (`EXECUTION_BROKER_AUTH_TOKEN` / `_FILE`), fail-closed startup if empty, immutable `BrokerServerSecurityPolicy` (`60s`, `512m`, `2.0 CPU`, `64 PIDs`), UID `10001`. |
| **8** | **Docker Socket Proxy (`docker-proxy`)** | **No** | `broker-internal` (`internal: true`) | `2375` internal only | Pinned `tecnativa/docker-socket-proxy@sha256:be1ac64f...`, mounts `/var/run/docker.sock:ro`, blocks `BUILD=0`, `EXEC=0`, `NETWORKS=0`, `SECRETS=0`, `SWARM=0`. Completely unreachable from `agentforge-app` or `frontend`. |
| **9** | **Ephemeral Sandbox (`agentforge-sandbox`)** | **No** (`--network none`) | None (`--network none`) | Zero sockets | Runs as `sandboxuser` (`10001`), `--read-only`, `--cap-drop ALL`, clean workspace filtered by `PROTECTED_PATHS` (no `.env*`, keys, or AI credentials). `HOST_EXECUTION_FALLBACK_ALLOWED=false` permanently enforced. |

---

## 3. Verified vs. Residual Edge Security Properties

- **Header Spoofing & Co-Tenant Isolation:** `docker-compose.prod.yml` isolates `agentforge-internal` IPAM (`172.30.10.0/24`), restricts dynamic container IP allocation to `172.30.10.0/25`, pins `tls-proxy` at `172.30.10.250/32`, and resets `X-Forwarded-For` to `$remote_addr` inside Nginx (`Forwarded`, `True-Client-IP`, `X-Client-IP` cleared). `Settings._validate_proxy_trust_boundary()` fails startup closed if `RATE_LIMIT_TRUSTED_PROXIES` overlaps `AGENTFORGE_INTERNAL_IP_RANGE` or uses broad CIDRs (`10/8`, `172.16/12`, `192.168/16`, `0.0.0.0/0`).
- **Residual Gap — SPA CSP Strictness:** `deploy/nginx/agentforge-tls.conf.template` enforces `Content-Security-Policy: default-src 'self'; object-src 'none'; frame-ancestors 'none'; base-uri 'self'` on API paths (`/api/*`), whereas the `/` SPA location currently retains `'unsafe-inline'` in `script-src` and `style-src`. Removing `'unsafe-inline'` from `script-src` requires verifying the Vite production bundle requires zero inline script execution.
- **Residual Gap — Upstream Cloud LB / Proxy Real-IP:** `agentforge-tls.conf.template` assumes `tls-proxy` directly receives client TCP connections (`$remote_addr`). If deployed behind an external Cloud ALB/WAF terminating TLS first, Nginx must be explicitly configured with `ngx_http_realip_module` (`set_real_ip_from <EXPLICIT_LB_CIDR>; real_ip_header X-Forwarded-For;`), otherwise all users share the LB IP's rate-limit bucket.

---

## 4. Non-Negotiable Preserved Security Invariants

1. `AUTO_MERGE_ALLOWED=false` and `HOST_EXECUTION_FALLBACK_ALLOWED=false` enforced across `config.py`, Compose, and runtime validators.
2. Explicit human approval, separation of duties (`approved_by != requested_by`), immutable `approval_audit_events` hash chain, and exact UTF-8 SHA-256 `ArtifactBinding` verification in `ControlledReleaseService`.
3. Mandatory `EXECUTION_BROKER_AUTH_TOKEN` authentication cleanly isolating sandbox execution from `agentforge-app`.
4. Explicit server-side repository ACLs (`user_repository_permissions`); Keycloak realm `administrator` grants zero automatic repository or release privileges, and authorization always precedes protected resource access.
5. `(issuer, subject)` strict OIDC mapping with zero automatic email linking (`SqliteIdentityStore`).
6. BFF cookies keep `HttpOnly`, `Secure` (production), and `SameSite=Lax` with `X-CSRF-Token` + `Origin` checks and zero browser-held access/refresh tokens.
7. Gemini/AI keys stored in `SecretStr`, never injected into frontend, broker, sandbox, prompts, logs (`RedactingLogFilter`), or Git.
