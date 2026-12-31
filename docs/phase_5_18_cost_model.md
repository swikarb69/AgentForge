# Phase 5.18-Z — Strict Zero-Cost Budget Proof (`$0 / Month`)

- **Repository:** `D:\00. GITHUB\AgentForge` (`main` at `f4399c164444183fe8d0f0adf193835769707013`)
- **Authorization Cap:** **`$0.00`**, **zero credit/debit cards**, **zero paid trials**.

---

## 1. Authoritative Zero-Cost Infrastructure Budget

| Component | Zero-Cost Implementation | Monthly Recurring Cost | Annual Recurring Cost | One-Time Infrastructure Cost | Card Required? | Usage Ceiling / Hard Limit |
|---|---|---|---|---|---|---|
| **Application & Broker Compute Host** | Existing **HP EliteBook** (`Ryzen 7 8840HS`, `31.28 GB` RAM, Win 11 + WSL2 Docker Desktop Personal) | **`$0.00`** | **`$0.00`** | **`$0.00`** | **No** | Existing local hardware; `0` cloud rental |
| **Application & Keycloak Persistence** | Local SQLite WAL (`agentforge-storage`) + Local Docker `postgres:16.8-alpine` (`agentforge-kc-postgres-iso`) | **`$0.00`** | **`$0.00`** | **`$0.00`** | **No** | Local NVMe disk (`23.39 GB` free `D:\`, `46.00 GB` free `C:\`) |
| **Identity Provider & TLS Proxy** | Local `quay.io/keycloak/keycloak:26.1.4` + Local `nginx:1.27-alpine` self-signed / local CA | **`$0.00`** | **`$0.00`** | **`$0.00`** | **No** | Local loopback `127.0.0.1:3443` & `127.0.0.1:18445` |
| **Remote CI/CD** | GitHub Free on public repo `swikarb69/AgentForge` (`9/9` verified Linux checks) | **`$0.00`** | **`$0.00`** | **`$0.00`** | **No** | Unlimited public-repo minutes; private capped before charge |
| **Encrypted Backup & Recovery** | `scripts/dr_backup.py` AES-256-GCM `.afbak` to `F:\` + existing user-owned USB drive | **`$0.00`** | **`$0.00`** | **`$0.00`** | **No** | Local `F:\` `18.89 GB` free (~`5 GB` retention policy) |
| **Monitoring, Metrics & Logs** | Built-in `/api/v1/metrics/prometheus` + OSS Prometheus (`Apache 2.0`) + Grafana OSS (`AGPLv3`) + Alertmanager | **`$0.00`** | **`$0.00`** | **`$0.00`** | **No** | Local `127.0.0.1:9090` / `127.0.0.1:3001` |
| **CORE INFRASTRUCTURE TOTAL** | **Verified Local Deployment (`$0` / No Card)** | **`$0.00`** | **`$0.00`** | **`$0.00`** | **NONE** | **Zero automatic charge paths** |

---

## 2. Optional Zero-Card Services & Explicit Limitations

| Optional Service | Cost (`$` / Card) | Verified Hard Limitations & Operational Boundary |
|---|---|---|
| **Google Gemini API (Free Tier)** | **`$0.00` / No Card** | Per-project RPM/TPM/RPD rate caps return **HTTP `429`** (zero overage charge); prompts outside EEA/UK/CH may be used for model improvement -> non-confidential demos only, or `AI_PROVIDER=mock` (`$0`). |
| **Cloudflare Quick Tunnels (`trycloudflare.com`)** | **`$0.00` / No Card / No Account** | Ephemeral URL changes every start; `200` concurrent request cap; **no SSE**; **no SLA**; stops on laptop sleep/exit; requires ephemeral OIDC redirect alignment (`docs/phase_5_18_infrastructure_architecture.md`). |
| **Backblaze B2 Private Free Tier** | **`$0.00` / No Card** *(private only)* | `10 GB` max storage cap; `3x` monthly average egress free; **public buckets require card** (remain forbidden). Upload ONLY AES-256-GCM `.afbak` bundles if used. |
| **`ntfy.sh` Push Notifications** | **`$0.00` / No Card** | Best-effort public server fair-use rate caps (`12h` transient retention; public topics readable if guessed -> send generic alert codes only, zero secrets/PII; self-hosted Docker Apache 2.0 recommended). |
| **DuckDNS** | **`$0.00` / No Card** | Hobby best-effort SLA; requires inbound home router port-forwarding if used (discouraged for personal laptops compared to ephemeral Quick Tunnels or local-only access). |

---

## 3. Excluded Existing & Non-Infrastructure Items
- Already-owned HP EliteBook hardware purchase, residential electricity, and existing home broadband ISP.
- Docker Desktop Commercial Licensing Check: `$0` under **Docker Personal** for personal/open-source/small-business use (`<250` employees AND `<$10M` revenue). Enterprise organizations exceeding those thresholds require a commercial Docker Desktop license (or native Linux/WSL2 `dockerd` without Docker Desktop UI).

---

## 4. Rejected Paid / Card-Required Alternatives (Archived from Prior Evaluation)
The following previously researched architectures remain **explicitly REJECTED** under the `$0` / zero-card constraint:
- **Oracle Cloud Always Free (`$0` compute list):** **REJECTED** — requires credit/debit card authorization hold at sign-up + reclaims idle VMs after 7 days.
- **Hetzner Cloud (`CX33` `~€8.49/mo`), DigitalOcean (`$48–$111/mo`), Vultr (`$48/mo`), AWS (`~$60–$245/mo`):** **REJECTED** — recurring monthly billing & payment card required.
- **Cloudflare Registrar (`~$11.17/yr`), Postmark (`$15/mo`), Amazon SES, Managed PostgreSQL (`$15–$60/mo`):** **REJECTED** — billing accounts / cards required.
