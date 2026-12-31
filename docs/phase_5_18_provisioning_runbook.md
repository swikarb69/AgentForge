# Phase 5.18-Z — Zero-Cost Deployment, Demo, Backup & Monitoring Runbook

- **Repository:** `D:\00. GITHUB\AgentForge` (`main` at `f4399c164444183fe8d0f0adf193835769707013`)
- **Constraint:** All procedures run at **`$0.00`** on existing HP EliteBook hardware (`Windows 11 + WSL2 + Docker Desktop`), preserving all existing containers, volumes, `.env`, and `agentforge.db`.

---

## 1. Local `$0` Deployment Verification & Operation

| Stage | Prerequisites | Required Authorization | Actions | Validation | Rollback |
|---|---|---|---|---|---|
| **1. Baseline Safety Check** | Existing HP EliteBook + Docker Desktop | Local operator | Check `git status --short`, verify `.env` & `agentforge.db` present untouched, verify `docker ps` shows `agentforge-app`, `agentforge-frontend`, `agentforge-execution-broker`, `agentforge-docker-proxy`, `agentforge-tls-proxy`, `agentforge-keycloak-iso`, `agentforge-kc-postgres-iso` | All `7` containers healthy/up; `C:\` & `D:\` sufficient free space (`>=15%`) | Stop immediately if unexpected volume/container state detected |
| **2. Local Hardened Startup (`127.0.0.1`)** | Verified `docker-compose.prod.yml` + local `.env`/secrets | Local operator *(do not wipe existing volumes)* | Operate hardened production-like stack bound strictly to `127.0.0.1:3443` (`AGENTFORGE_HTTPS_BIND=127.0.0.1`, `PORT=3443`, `AI_PROVIDER=mock` or non-confidential Free-Tier Gemini) | `curl.exe -k https://127.0.0.1:3443/healthz` -> `ok`; `/api/v1/ready` -> `200` | `docker compose stop tls-proxy` to halt ingress cleanly |
| **3. Local Encrypted DR Backup Automation** | Offline `backup.key` stored outside repo & `F:\AgentForgeBackups\` created | **User authorizes Task Scheduler / script activation** | Schedule daily/6h `python scripts/dr_backup.py --source-db ... --artifacts-dir ... --key-file ... --output F:\AgentForgeBackups\agentforge-<TS>.afbak` (prune oldest >`7` daily / `4` weekly); copy periodically to offline user USB | `python scripts/dr_restore.py --bundle ... --verify-only` returns `"verified": true` (`0`) | Disable scheduled task; keep existing `.afbak` snapshots |
| **4. Monthly Isolated Local Restore Drill** | Latest `.afbak` bundle + `backup.key` | Local operator | Extract/restore into `%TEMP%\dr-drill\` (`python scripts/dr_restore.py --bundle ... --target-db %TEMP%\dr-drill\test.db --target-artifacts-dir %TEMP%\dr-drill\arts --key-file ...`) | `post_restore_integrity == "ok"`, `artifacts_restored >= 1`, `verify_audit_integrity` `True` | Delete `%TEMP%\dr-drill` cleanly |
| **5. Local Prometheus / Grafana OSS Monitoring** | `deploy/monitoring/prometheus.yml` + `prometheus-alerts.yml` | **User authorizes optional monitoring containers** | Run optional local Prometheus (`127.0.0.1:9090`), Alertmanager (`127.0.0.1:9093`), Grafana OSS (`127.0.0.1:3001`) scraping `agentforge:8000/api/v1/metrics/prometheus` via local `API_KEY` | Prom target `up == 1`; synthetic alert fires cleanly in local Alertmanager UI / optional self-hosted `ntfy` | Stop monitoring Compose profile |
| **6. Optional Ephemeral Quick Tunnel Demo** | `cloudflared` binary installed (requires authorization; currently missing); hardened port bindings (`tls-proxy` ONLY) | **Explicit user authorization per live demo session** | Launch `cloudflared tunnel --url https://127.0.0.1:3443 --no-tls-verify`, inspect generated `https://<RANDOM>.trycloudflare.com`, update temporary runtime origin + Keycloak redirect URI for that session ONLY if proxying OIDC safely, **run browser login+logout E2E test first**, share session link cleanly (`--allowed-mail` PIN if configured) | External HTTPS browser login, PKCE S256 callback, CSRF, and logout pass cleanly on exact temporary URL | **`Ctrl+C` kills `cloudflared` immediately**, revert ephemeral redirect config -> demo reverts 100% private localhost |

---

## 2. Explicit Host Availability & Shutdown Discipline
- **Clean Shutdown:** Always wait for active workflows / executions to finish before laptop sleep or `docker compose stop`, ensuring SQLite WAL checkpoints cleanly without abrupt host kill.
- **No Unattended Remote Uptime Claims:** Document to demo visitors that public Quick Tunnel links expire immediately when `cloudflared` exits, HP EliteBook sleeps, or home Wi-Fi drops.
