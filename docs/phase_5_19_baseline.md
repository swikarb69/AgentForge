# Phase 5.19 — Baseline & Preservation Audit (Stage 0)

- **Audit Timestamp:** `2026-12-31T13:20+05:30`
- **Repository:** `D:\00. GITHUB\AgentForge`
- **Git Branch:** `main`
- **Starting `HEAD`:** `3b68dda4ea2edcd2f965db29c60d9c01322a4f08`
- **Remote Tracking `origin/main`:** `9af94ea2b80752bd554eb8e95976314d628318b4` (`2` local commits ahead, `0` behind)
- **Working Tree:** Clean relative to `HEAD`, preserving the two historical untracked audit files: `docs/phase_5_14_persistence_audit.md` and `docs/production_readiness_assessment.md`.

---

## 1. Existing Databases, Environment Files & Backup Assets (Read-Only)

| Asset | Path / Location | Size (Bytes) | SHA-256 / Observed Metadata | Notes |
|---|---|---|---|---|
| **Workspace `.env`** | `D:\00. GITHUB\AgentForge\.env` | `289` | `4443E63481DAAAF7D48CBAD24D57DDE4285BBB49F69DCA77133E3057CB6250A0` | Values intentionally never printed |
| **Workspace `.env.example`** | `D:\00. GITHUB\AgentForge\.env.example` | `5,985` (`173` lines) | Present cleanly | Template reference |
| **Workspace SQLite DB** | `D:\00. GITHUB\AgentForge\agentforge.db` | `245,760` | `8DBDBD04BF28BD33C7B8AA6B9BC885AF051BFE913D5A30944F5D1053A75F0554` | Protected by `AGENTFORGE_FORBIDDEN_DB_PATH` during tests |
| **Docker Volume DB** | `agentforge-storage` (`/app/agentforge-storage/agentforge.db` in `agentforge-app`) | `241,664` | Last modified `Dec 30 06:08` UTC | Accompanied by `/app/agentforge-artifacts/generation/` |
| **Pre-4F SQLite Backup** | `<AppData>\scratch\backups\agentforge.db.pre-4f.bak` | `172,032` | Preserved untouched (`pre-4F` cutover baseline) | Must never be overwritten or deleted |
| **Target Backup Directory** | `F:\AgentForgeBackups\` | N/A | **Does not exist yet** (`Test-Path == False`) | Dedicated target on `F:\` (`18.89 GB` free) |

---

## 2. Host Disk Capacity, Startup & Task Scheduler Baseline

| Drive | Format | Total (GB) | Free (GB) | Role |
|---|---|---|---|---|
| **`C:\`** | NTFS | `355.80` | `46.00` | Windows 11 OS, User Profile, Docker Desktop WSL2 `ext4.vhdx` |
| **`D:\`** | NTFS | `36.51` | `23.39` | `D:\00. GITHUB\AgentForge` repository & `.env` / `agentforge.db` |
| **`E:\`** | NTFS | `9.77` | `6.47` | Auxiliary local partition |
| **`F:\`** | NTFS | `31.00` | `18.89` | Auxiliary local partition (target `F:\AgentForgeBackups\`) |

- **Physical SSD Independence Note:** `C:`, `D:`, `E:`, and `F:` reside on the HP EliteBook's internal SSD hardware; `D:` and `F:` provide partition-level separation only, **not** physical media or fire/theft disaster independence.
- **Windows Startup & Docker Desktop:** `HKCU:\Software\Microsoft\Windows\CurrentVersion\Run\Docker Desktop` points to `Docker Desktop.exe`; `C:\Users\swika\AppData\Roaming\Docker\settings-store.json` records `AutoStart: False` (`WSL2 Default Distribution: Ubuntu`, `Default Version: 2`). No custom resource cap overrides set.
- **Task Scheduler Baseline:** **Zero** `AgentForge*` scheduled tasks currently registered in Windows Task Scheduler.

---

## 3. Existing Docker Inventory (`2026-12-31`, Unmodified)

- **Containers (`13` total: `7` running, `6` exited):**
  - *Running (`7`):* `agentforge-tls-proxy` (`127.0.0.1:3443->443/tcp`), `agentforge-app` (`0.0.0.0:8000->8000/tcp`, healthy), `agentforge-keycloak-iso` (`127.0.0.1:18445->8443/tcp`, healthy), `agentforge-kc-postgres-iso` (`5432/tcp` internal, healthy), `agentforge-frontend` (`127.0.0.1:3000->8080/tcp`, healthy), `agentforge-execution-broker` (`8000/tcp` internal, healthy), `agentforge-docker-proxy` (`2375/tcp` internal).
  - *Exited (`6`):* `agentforge-kc-tls`, `agentforge-kc-postgres-tls`, `agentforge-kc-retest`, `agentforge-kc-postgres-retest`, `agentforge-keycloak-dev`, `agentforge-keycloak-postgres` (all preserved untouched).
- **Images (`17`), Volumes (`11` incl. `agentforge-storage`, `agentforge-artifacts`, `agentforge-workspaces`, `keycloak-postgres-iso-data`, `keycloak-postgres-data`), Networks (`10`).**

---

## 4. Existing Phase 5.18-Z & Operational Assets Ready to Reuse

- Core DR Encryption & Restore Engine: [`backend/app/core/dr_backup.py`](../backend/app/core/dr_backup.py), [`scripts/dr_backup.py`](../scripts/dr_backup.py), [`scripts/dr_restore.py`](../scripts/dr_restore.py) (AES-256-GCM + 600k PBKDF2-HMAC-SHA256 + SHA-256 manifest + tar-slip validation + secret exclusion).
- Monitoring Manifests & Endpoints: `GET /api/v1/health`, `/api/v1/ready`, `/api/v1/metrics`, `/api/v1/metrics/prometheus`, [`deploy/monitoring/prometheus.yml`](../deploy/monitoring/prometheus.yml), [`deploy/monitoring/prometheus-alerts.yml`](../deploy/monitoring/prometheus-alerts.yml).
- Phase 5.18-Z Architecture Docs: `docs/phase_5_18_{provider_comparison,infrastructure_architecture,network_security_design,cost_model,provisioning_runbook,acceptance_matrix}.md`.
