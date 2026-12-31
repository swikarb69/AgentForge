# Phase 5.18-Z — Zero-Cost HP EliteBook Architecture & Public Demo Strategy

- **Repository:** `D:\00. GITHUB\AgentForge` (`main` at `f4399c164444183fe8d0f0adf193835769707013`)
- **Primary Host:** Existing **HP EliteBook** (`AMD Ryzen 7 8840HS`, `8` cores / `16` threads, `31.28 GB` physical RAM, Windows 11, WSL2 `Ubuntu`, Docker Desktop)
- **Local Drive Inventory Observed (`2026-12-31`):** `C:\` (`355.80 GB` total / **`46.00 GB` free**), `D:\` (`36.51 GB` total / `23.39 GB` free), `E:\` (`9.77 GB` total / `6.47 GB` free), `F:\` (`31.00 GB` total / `18.89 GB` free).

---

## 1. Zero-Cost Local Host Topology (`$0 / Month`)

```mermaid
flowchart TB
    Browser["Local Browser (https://127.0.0.1:3443) or Optional Ephemeral Quick Tunnel"]

    subgraph EliteBook["HP EliteBook (Ryzen 7 8840HS, 32 GB RAM, Windows 11 + WSL2 Docker Desktop)"]
        subgraph LoopbackIngress["Host Loopback Bindings (127.0.0.1 ONLY — UFW/Defender Blocked Externally)"]
            TLS["agentforge-tls-proxy (nginx:1.27-alpine, UID 101, 127.0.0.1:3443->443)"]
        end

        subgraph InternalNet["agentforge-internal (Docker internal: true, 172.30.10.0/24)"]
            FE["agentforge-frontend (nginx-unprivileged UID 101, script-src 'self', :8080)"]
            BE["agentforge-app (FastAPI app-runtime UID 10001, SQLite replicas=1, :8000)"]
            BR["agentforge-execution-broker (UID 10001, :8001)"]
            KC["agentforge-keycloak-iso (Keycloak 26.1.4 HTTPS :8443, loopback 127.0.0.1:18445)"]
            KCPG["agentforge-kc-postgres-iso (postgres:16.8-alpine, internal :5432 ONLY)"]
            MON["Optional Local Prometheus / Grafana OSS (127.0.0.1:9090/:3001)"]
        end

        subgraph BrokerNet["broker-internal (internal: true)"]
            DP["agentforge-docker-proxy (socket :ro, :2375)"]
            SBX["agentforge-sandbox (--network none, cgroup capped)"]
        end

        subgraph DiskStorage["Local Persistent Volumes & Encrypted DR Copies"]
            VOL["Docker Volumes: agentforge-storage (SQLite WAL), agentforge-artifacts (.patch), keycloak-pg"]
            DR["Local DR Backups: scripts/dr_backup.py (AES-256-GCM .afbak -> D:\\ & F:\\ + USB Drive)"]
        end
    end

    ExtGemini["Optional Gemini Free Tier (No Card, Hard 429 Cap, Non-Sensitive Prompts Only)"]

    Browser -->|"HTTPS + Strict CSP + HSTS"| TLS
    TLS -->|"/ (Static SPA)"| FE
    TLS -->|"/api/* (Direct API + X-Forwarded-For=$remote_addr)"| BE
    BE --> VOL
    BE -->|"Bearer HTTP"| BR
    BR --> DP
    DP -.-> SBX
    BE -->|"OIDC Discovery / Token Exchange"| KC
    KC --> KCPG
    BE -.->|"Optional Outbound HTTPS (or AI_PROVIDER=mock)"| ExtGemini
    VOL --> DR
```

---

## 2. HP EliteBook Hardware, WSL2 & Operational Tradeoff Analysis

| Dimension | Measured Host State & Zero-Cost Assessment | Operational Rule / Mitigation |
|---|---|---|
| **Compute & Memory** | Ryzen 7 `8840HS` (`16` threads) + `31.28 GB` RAM comfortably runs all `7` AgentForge containers + local Prometheus/Grafana OSS (`~4–6 GB` active container footprint, >20 GB headroom) | Cap WSL2 memory (optional `.wslconfig` `memory=12GB`–`16GB`) only if user authorizes host config tweaks; keep existing defaults untouched now |
| **Disk Capacity (`C:\` WSL2 Pressure)** | `D:\` (`23.39 GB` free) hosts repo; **Docker Desktop `ext4.vhdx` lives on `C:\` (`46.00 GB` free)** | Monitor `C:\` free space closely; clean **unused build cache (`docker builder prune`) ONLY manually** when safe, NEVER run `docker volume prune` |
| **Thermal, Power & Sleep Availability** | **CRITICAL LIMITATION:** Laptop sleep, hibernation, lid close, reboot, Windows Update restart, battery exhaustion, or home Wi-Fi/ISP outage **immediately takes AgentForge & any active tunnel offline** | **Do NOT represent this laptop as 24/7 enterprise HA hosting.** Keep plugged in on AC power with High/Balanced power plan during active demo sessions |
| **Persistence Architecture** | AgentForge governance, vault, identity/ACLs, BFF sessions & rate limits remain **WAL-mode SQLite (`replicas=1`)**. Keycloak uses local Docker `postgres:16.8-alpine` (`agentforge-kc-postgres-iso`) inside private bridge network | Zero cloud DB dependency, zero network storage locking risks; preserve all existing containers & volumes |
| **Restart Recovery** | Containers configured with `restart: unless-stopped` recover automatically once Docker Desktop & WSL2 start after host boot | Windows OS reboot requires user sign-in (or Docker Desktop auto-start) before containers come back online |

---

## 3. Zero-Cost Public Demonstration & OIDC Feasibility Assessment

### 3.1 Cloudflare Quick Tunnels (`developers.cloudflare.com/tunnel/get-started/quick-tunnels/`)
- **Status on Host:** `cloudflared` CLI is **NOT installed** (`Get-Command cloudflared` returned missing); zero tunnel active today.
- **Verified Rules & Technical Constraints:** `$0`, **no account**, **no card**, `200` concurrent request cap (`429`), **no Server-Sent Events (SSE)**, **no SLA**, URL (`https://<random>.trycloudflare.com`) regenerates randomly on every start, and dies when the `cloudflared` process exits or laptop sleeps.

### 3.2 OIDC/BFF Feasibility Verdict for Public Quick Tunnel Demo
AgentForge's production BFF authentication enforces strict cryptographic origin & URI consistency:
1. Browser initiates `/api/v1/auth/login` -> FastAPI redirects browser to **`OIDC_ISSUER_URL`** (`Keycloak`).
2. Keycloak verifies exact `client_id=agentforge-web` **`redirectUris`** (`https://<APP_ORIGIN>/api/v1/auth/callback`) and **`webOrigins`**, then returns authorization `code` + PKCE challenge verification.
3. FastAPI validates exact **`Origin` / `Host`**, **`APP_PUBLIC_BASE_URL`**, **`OIDC_REDIRECT_URI`**, and **`Secure; HttpOnly` BFF cookies**.

**Critical Feasibility Finding:**
- If an external remote user opens `https://<random-app>.trycloudflare.com`, **their browser MUST also reach Keycloak over HTTPS** (it cannot reach `127.0.0.1:18445` on your laptop unless proxied!).
- Because Quick Tunnels issue a **brand-new ephemeral URL** on each start:
  1. Either Keycloak `/realms/agentforge/...` is path-proxied safely behind `tls-proxy` on that single ephemeral `tls-proxy` tunnel (without ever exposing Keycloak `/admin` console!), OR a second ephemeral tunnel fronts Keycloak HTTPS and `.env`/realm config are dynamically re-rendered for both random hostnames at demo start;
  2. **Whenever `cloudflared` restarts, the hostname changes**, invalidating any prior bookmarks, OIDC client config, and active BFF sessions.
- **Authoritative Conclusion:**
  - **Primary Supported Zero-Cost Deployment:** **Local HP EliteBook HTTPS (`https://127.0.0.1:3443` + `agentforge-keycloak-iso`)** — already running, **zero ephemeral URL churn**, full OIDC BFF + PKCE S256 + ACL + Broker + Gemini/Mock workflow verified!
  - **Public Quick Tunnel Demo:** Strictly **CONDITIONAL / EPHEMERAL ONLY** — install `cloudflared` only if authorized, expose **exclusively** `tls-proxy` (`127.0.0.1:3443`, never `:8000`, `:8001`, `:2375`, `:5432`, or Keycloak `/admin`), prefer Cloudflare Access `--allowed-mail` PIN restriction where applicable, **execute a full live browser OIDC login + CSRF + logout verification against that exact session URL before sharing it**, and stop `cloudflared` immediately afterward.
