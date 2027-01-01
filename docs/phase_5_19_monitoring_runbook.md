# Phase 5.19 — Local Zero-Cost Monitoring & Health Audit Runbook (Stage 5)

- **Repository:** `D:\00. GITHUB\AgentForge`
- **Design Constraint:** Strictly read-only checks, `$0` software only, zero automatic container restarts, zero public metrics exposure.

---

## 1. Existing vs. Added Monitoring Components

| Component | Source / Script | Read-Only? | What It Monitors |
|---|---|---|---|
| **Backend Telemetry & Prometheus** | `backend/app/core/telemetry.py`, `backend/app/main.py` (`GET /api/v1/metrics`, `/api/v1/metrics/prometheus`), `deploy/monitoring/prometheus*.yml` | **Yes** | Workflow totals/failures, `auth_failures`, `authz_denials`, `broker_failures`, `rate_limit_rejections`; `401` protected in production |
| **Operational Host & Endpoint Probe** | `scripts/health_check.ps1` | **Yes** | Loopback `https://127.0.0.1:3443` (`/healthz`, `/api/v1/health`, `/api/v1/ready`, `/metrics/prometheus` 401 guard), Frontend `/healthz`, Keycloak OIDC discovery, CPU %, RAM used/free GB, `C:\`/`D:\`/`F:\` free space warnings (`<15%` or `C:\ < 15 GB`), `F:\AgentForgeBackups\` status/age, sensitive ports `0.0.0.0` check |
| **Docker Inventory & Isolation Audit** | `scripts/docker_health_audit.ps1` | **Yes** | Container running/exited status, `.State.Health.Status`, `RestartCount`, image count, `agentforge-internal`/`broker-internal`/`keycloak-internal` `Internal=true`, `EXECUTION_BROKER_AUTH_TOKEN` presence (boolean only), `docker system df` |

---

## 2. Observed Live Run Findings (`2026-12-31`)

Executing both read-only scripts against the HP EliteBook host confirmed:
- **`tls-proxy` `/healthz`:** `200`, **`frontend` `/healthz`:** `200`, **`/api/v1/health`:** `200`, **Keycloak discovery:** `200`, **`/api/v1/metrics/prometheus` unauthenticated:** `401` (protected!).
- **`/api/v1/ready`:** Returned `503` because running pre-Phase-5.13 container `agentforge-app` (`0b3517eea43b`) reports `docker_sandbox: unavailable` (`fallback_allowed: false` — fail-closed preserved).
- **Disk Pressure Warning Triggered Truthfully on `C:\`:** `45.79 / 355.8 GB` free (`12.9% < 15%`), with `9.869 GB` Docker Build Cache (`4.38 GB` reclaimable reported by `docker system df`).
- **Port Audit Finding:** `agentforge-app` binds `0.0.0.0:8000` (from base dev `docker-compose.yml`), whereas `8001`, `2375`, `5432`, `9000` are **not** wildcard-bound. Use `docker-compose.prod.yml` before any external/tunnel demo so `8000` is also unpublished.

---

## 3. Operator Usage Commands

```powershell
# Human-readable operational & host check
powershell -NoProfile -ExecutionPolicy Bypass -File scripts/health_check.ps1

# Machine-parseable JSON output (pipe to logs or local checks)
powershell -NoProfile -ExecutionPolicy Bypass -File scripts/health_check.ps1 -Json

# Read-only Docker network/restart/broker audit
powershell -NoProfile -ExecutionPolicy Bypass -File scripts/docker_health_audit.ps1
```

*Alerting Note:* Pure local OSS Prometheus + Alertmanager evaluate rules (`deploy/monitoring/prometheus-alerts.yml`, including availability, TLS expiry, auth/rate-limit spikes, disk pressure, container restarts, backup staleness/verification, and restore failures) cleanly at `$0` once monitoring containers are authorized and started. External email/SMS alerting is excluded from `$0` guarantees (optional public `ntfy.sh` notifications must contain generic alert codes only, zero secrets/PII).

## 4. Backup Task Manual Registration (`scripts/install_backup_task.ps1`)

`scripts/install_backup_task.ps1` defaults to `-TargetMode LiveDocker`, targeting `scripts/live_docker_backup.py` (`agentforge-app` SQLite+WAL, artifacts, workspaces, and `agentforge-kc-postgres-iso` PostgreSQL) with `--key-file` (never passing raw secrets) and `IgnoreNew` overlap protection:

```powershell
# Inspect proposed task without registering:
powershell -NoProfile -ExecutionPolicy Bypass -File scripts/install_backup_task.ps1 -PythonExe C:\Users\swika\anaconda3\python.exe -InspectOnly

# Manual interactive registration (requires typing YES):
powershell -NoProfile -ExecutionPolicy Bypass -File scripts/install_backup_task.ps1 -PythonExe C:\Users\swika\anaconda3\python.exe
```
