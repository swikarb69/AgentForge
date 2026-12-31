# Phase 5.18-Z — Zero-Cost Network Security, Backups & Monitoring Design

- **Repository:** `D:\00. GITHUB\AgentForge` (`main` at `f4399c164444183fe8d0f0adf193835769707013`)

---

## 1. Host Firewall, Loopback Exposure & Security Invariants

### 1.1 Current Port Audit & Hardening Rule for Demo / Local Production-Like Mode
Currently observed running containers on the HP EliteBook dev stack show `agentforge-app` (`0.0.0.0:8000->8000/tcp` from base `docker-compose.yml`), `agentforge-frontend` (`127.0.0.1:3000->8080/tcp`), `agentforge-keycloak-iso` (`127.0.0.1:18445->8443/tcp`), and `agentforge-tls-proxy` (`127.0.0.1:3443->443/tcp`).

**Mandatory Zero-Cost Exposure Rules:**
1. **Default Local Mode (`0` LAN/WAN Exposure):** Keep Windows Defender Firewall blocking unsolicited inbound ports (`8000`, `3000`, `3443`, `18445`, `5432`, `9090`). When running hardened ingress tests or Quick Tunnels, run strictly `docker-compose.prod.yml` semantics where backend (`8000`), broker (`8001`), Docker proxy (`2375`), Keycloak PG (`5432`), and Prometheus (`9090`) have **ZERO host `ports:` bindings**, and `tls-proxy` binds **exclusively** to `127.0.0.1:3443`.
2. **Never Expose Internals Through Quick Tunnels:** A Quick Tunnel may point **only** to `https://127.0.0.1:3443` (`tls-proxy`, which enforces strict CSP `script-src 'self'`, `limit_req_zone`, HSTS, header sanitization, and `401` auth on `/api/v1/metrics*`). Never point `cloudflared` at `:8000`, `:8001`, `:2375`, `:5432`, or Keycloak `/admin`.
3. **18 Invariants Always Active:** `AUTO_MERGE_ALLOWED=false`, `HOST_EXECUTION_FALLBACK_ALLOWED=false`, human approval mandatory, SoD enforced, patch SHA-256 vault binding, explicit per-repo `WRITE`/`RELEASE` ACL (`ADMIN` != repo bypass), PKCE S256 BFF `HttpOnly`/`Secure` cookies, CSRF + Origin validation, and zero browser tokens.

---

## 2. Zero-Cost Secrets & Gemini Confidentiality Strategy

- **Host Secrets:** Store local secrets strictly outside Git in local restricted `.env` or secret files (`chmod 0440` inside WSL/container `/run/secrets/*`), never committed, never logged (`RedactingLogFilter`), and excluded fail-closed by `dr_backup.py`.
- **Gemini Free-Tier Data Governance:** Because Google AI Studio's `$0` no-card Free Tier allows Google product-improvement logging/human review outside EEA/UK/CH:
  - Set `AI_PROVIDER=mock` whenever working with sensitive/private repositories or CI (`0` external prompt transmission).
  - Reserve real Free-Tier `GEMINI_API_KEY` calls strictly for synthetic/non-confidential demo repositories (`GEMINI_API_KEY` confined strictly to `agentforge-app`, zero browser/broker/sandbox/log exposure).

---

## 3. Zero-Cost Encrypted Backup & Disaster Recovery (`scripts/dr_backup.py`)

Because paid cloud buckets and card-gated storage are excluded under `$0`:
1. **Local Multi-Copy Encrypted DR Architecture:**
   - Use built-in `scripts/dr_backup.py` (**AES-256-GCM + 600,000 PBKDF2-HMAC-SHA256 + SHA-256 manifest + AAD header verification + fail-closed secret exclusion**).
   - Snapshot atomically into **multiple distinct local destinations** already owned by the user:
     - **Copy 1 (Secondary Local Partition):** `F:\AgentForgeBackups\` (`18.89 GB` free NTFS partition separate from `C:` OS and `D:` repo)
     - **Copy 2 (Tertiary Physical Offline Media):** User-owned external USB flash drive / HDD when attached (air-gapped offline protection against ransomware or laptop SSD failure)
     - **Optional Copy 3 (Only if User Chooses Zero-Card Private Bucket):** Backblaze B2 Private Free Tier (`<=10 GB`, zero card, AES-256-GCM `.afbak` ciphertext ONLY; keep `backup.key` **strictly offline** in local password manager / printed emergency sheet, never uploaded).
2. **Retention Policy (`$0` Disk Budget):** Keep last **`7` daily** + **`4` weekly** `.afbak` bundles (auto-prune oldest beyond `~5 GB` total footprint on `F:\`).
3. **Honest Off-Site DR Caveat:** Local drives (`D:\` + `F:\` on the same HP EliteBook physical NVMe) **do NOT constitute off-site disaster recovery** against theft, fire, or full SSD death unless Copy 2 (offline USB stored separately) or an optional verified external target is actively rotated.
4. **Periodic Local Restore Verification:** Run `python scripts/dr_restore.py --verify-only` weekly and full isolated temp-dir restore test monthly (never overwriting live `agentforge.db`).

---

## 4. Zero-Cost Local Monitoring & Alerting (`$0` OSS Stack)

1. **Application Telemetry Already Active:** `GET /api/v1/health`, `GET /api/v1/ready` (`503` fail-closed), `GET /api/v1/metrics`, `GET /api/v1/metrics/prometheus` (`401` fail-closed in prod unless authenticated via `X-API-Key`), and structured JSON logging with `RedactingLogFilter`.
2. **Local Open-Source Stack (Docker Compose Optional Profile):**
   - **Prometheus (`Apache 2.0`):** Scrapes `agentforge:8000/api/v1/metrics/prometheus` via `deploy/monitoring/prometheus.yml` (`credentials_file`), bound strictly to `127.0.0.1:9090`.
   - **Alertmanager (`Apache 2.0`) + Grafana OSS (`AGPLv3`):** Evaluates `deploy/monitoring/prometheus-alerts.yml` (`11` rules) + `127.0.0.1:3001` dashboards (`0` cost).
   - **Windows Resource Checks:** PowerShell scheduled check (`Get-CimInstance` CPU/RAM, `DriveInfo` monitoring `C:\` `< 15 GB` free alert, `docker ps` healthcheck status).
3. **Alert Delivery Honesty:** Pure `$0` local Alertmanager logs & UI alerts work offline; external push notifications via public **`ntfy.sh`** require zero card/account for generic non-sensitive alerts (or self-host `ntfy` locally), whereas **reliable email/SMS paging usually requires an external SMTP/SMS provider and is NOT guaranteed permanently `$0` without card/domain verification**.
