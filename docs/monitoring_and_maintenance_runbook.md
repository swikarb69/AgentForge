# AgentForge — Monitoring, Telemetry & Maintenance Runbook

**Implementation Modules:** [`backend/app/core/telemetry.py`](../backend/app/core/telemetry.py), [`backend/app/core/logging_config.py`](../backend/app/core/logging_config.py), [`backend/app/main.py`](../backend/app/main.py), [`backend/app/execution/broker.py`](../backend/app/execution/broker.py), [`deploy/nginx/agentforge-tls.conf.template`](../deploy/nginx/agentforge-tls.conf.template)

> [!IMPORTANT]
> **Implemented vs. External Scope Disclosure:**  
> AgentForge currently implements structured secret-redacting JSON logging, HTTP health/readiness endpoints, and an **authenticated JSON** metrics endpoint (`/api/v1/metrics`). AgentForge does **NOT** currently include a Prometheus `/metrics` text exporter, OpenTelemetry collector, Grafana dashboards, PagerDuty/Slack webhook alerting, automatic cron backup timers, or automatic background `LifecycleReconciler` scheduling. Those must be provisioned externally or via host systemd/cron timers before relying on unattended operations.

---

## 1. Existing Implemented Observability & Capabilities

### 1. Implemented Logging & Tracing
- **Structured Logging (`backend/app/core/logging_config.py`):** Setting `LOG_FORMAT=json` (default in `docker-compose.prod.yml`) outputs JSON lines containing `timestamp`, `level`, `logger`, `correlation_id`, `message`, and redacted `exception` via `StructuredJsonFormatter`.
- **Secret Redaction (`RedactingLogFilter` & `scrub_log_text`):** Automatically scrubs Gemini keys (`AIza...`), GitHub tokens (`ghp_...`, `github_pat_...`), OpenAI keys (`sk-...`), `Bearer ...` headers, and BFF/OIDC cookies (`agentforge_session=`, `agentforge_oidc_state=`).
- **Correlation Tracing (`CorrelationIdMiddleware`):** Propagates or generates `X-Correlation-ID` and `X-Request-ID` headers across every API request/response.

### 2. Implemented Health, Readiness & Metrics Endpoints
- **`GET /healthz` (`tls-proxy` & `frontend` Nginx):** Returns HTTP `200 ok` for container edge liveness.
- **`GET /api/v1/health` (Public, exempt from auth):** Returns HTTP `200 {"status": "healthy"}`.
- **`GET /api/v1/version` (Public, exempt from auth):** Returns app name & version (`0.11.0`).
- **`GET /health` on `execution-broker` (`8001` internal only):** Internal broker liveness probe.
- **`GET /api/v1/ready` (Public, exempt from auth):** Probes storage backend (`store.count()`), Docker sandbox (`BrokerDockerClient.is_available()` or CLI), `settings.validate_configuration()`, and OIDC readiness (`is_oidc_configured`). Returns HTTP **`503`** whenever storage/config fails or (in production) when `docker_sandbox` or `oidc` is unavailable.
- **`GET /api/v1/metrics` (Requires Authentication in Production unless `PUBLIC_METRICS_ENABLED=true`):** Returns JSON `MetricsResponse`:
  - `workflows`: `total_workflows`, `active_workflows`, `completed_workflows`, `failed_workflows`, `paused_workflows`, `failure_rate_percentage`
  - `system`: `uptime_seconds`, `python_version`, `process_id`, `platform`
  - `operations` *(in-process atomic counters reset on container restart)*: `auth_failures`, `authz_denials`, `generation_successes`, `generation_failures`, `broker_failures`, `rate_limit_rejections`

---

## 2. Operational Domain Matrix (Implemented vs. Manual vs. Recommended)

| Domain | Existing Telemetry / Signals | Manual Operator Check (Verified Commands) | Recommended Not-Yet-Implemented Automation |
|---|---|---|---|
| **1. Disk Usage** | Docker container/volume host storage limits (`daemon.json` log rotation recommended) | Host disk & Docker volumes: `df -h /var/lib/docker` and `docker system df -v` | Host exporter / cron alerting at `>= 75%` warn, `>= 85%` critical |
| **2. Database Health** | `/api/v1/ready` runs `store.count()`; SQLite WAL `busy_timeout=30000` | Read-only SQLite check via snapshot: `scripts/db_backup.py` reports `"integrity_check": "ok"` & `table_counts` | Periodic automated integrity & WAL checkpoint size monitoring |
| **3. Backup Freshness** | Verified manifest `.sha256.json` emits `created_at`, `size_bytes`, `sha256` per backup run | Inspect latest timestamp/size of off-host backup & local manifest `jq .created_at <manifest>.sha256.json`; run `/tmp/drill` `scripts/db_restore.py` monthly | Systemd/cron timer every 6h + dead-man's-switch alert if newest off-server backup age `> 8h` |
| **4. Artifact Integrity** | Release/recovery paths check SHA-256 fail-closed; `LifecycleReconciler` emits `INTEGRITY_VIOLATION` events | Run authenticated `GET /api/v1/approval/requests/{id}/audit/verify` and `LifecycleReconciler.reconcile(dry_run=True)` | Scheduled dry-run reconciliation report & alert on any `INTEGRITY_VIOLATION` |
| **5. Workspace Retention** | Config setting `WORKSPACE_RETENTION_SECONDS=3600` (`config.py`); `WorkspaceManager.find_stale_workspaces()` & `LifecycleReconciler` | Inspect stale workspaces via `LifecycleReconciler.reconcile(dry_run=True)` (`WOULD_DELETE`, `SKIPPED_PROTECTED`, `SKIPPED_UNCERTAIN`) | Scheduled non-destructive dry-run check + safe `dry_run=False` maintenance job under lease lock |
| **6. Container Health** | Docker `HEALTHCHECK` on `execution-broker`, `agentforge`, `frontend`, `tls-proxy` + `/api/v1/ready` | `docker compose -f docker-compose.prod.yml ps` and `curl -fsS https://<AGENTFORGE_DOMAIN>/api/v1/ready` | External HTTP probe every 30s on `/healthz` + `/api/v1/ready` + container OOM/restart alerts |
| **7. TLS Certificate Expiry** | Nginx TLS 1.2/1.3 only (`agentforge-tls.conf.template`) | `openssl x509 -in /etc/agentforge/tls/tls.crt -noout -dates -checkend 1209600` (exit non-zero if `<14d`) | Daily Certbot dry-run/expiry monitor alerting at `<14d` (warn) and `<7d` (critical) + `--force-recreate --no-deps tls-proxy` deploy hook |
| **8. Authentication Failures** | `MetricsResponse.operations.auth_failures` & `authz_denials`; SQLite `identity_audit_events` (`idp_outage`, `token_rejected`) | Query authenticated `GET /api/v1/metrics`; inspect `docker logs agentforge-app` for `Authentication failed` / `idp_outage`; inspect `identity_audit_events` | Log-based alert on spikes in `auth_failures`, `idp_outage`, or unexpected `ADMIN` permission updates |
| **9. Rate-Limit Activity** | `MetricsResponse.operations.rate_limit_rejections`; Nginx `limit_req_status 429` logs; `SqliteRateLimitStore` fails closed (`503`) on DB error | Check authenticated `GET /api/v1/metrics` -> `operations.rate_limit_rejections` and `docker logs agentforge-tls-proxy` for HTTP `429` / `503` | Log aggregation dashboard & threshold alerts on `429` surges or any `503` fail-closed limiter event |
| **10. Service Errors** | `MetricsResponse.workflows.failed_workflows`, `failure_rate_percentage`, `generation_failures`, `broker_failures`; JSON logs at `ERROR`/`CRITICAL` | Filter JSON logs: `docker logs --since 1h agentforge-app` (level `ERROR`/`CRITICAL`), check `agentforge-execution-broker` logs | External log aggregation (Loki/ELK/CloudWatch) with alerts on `CRITICAL`, `5xx`, and `broker_failures > 0` |

---

## 3. Recommended Routine Maintenance Cadence (*Operator Checklist*)
- **Continuous (Every 1–5m via External Probe):** Probe `https://<AGENTFORGE_DOMAIN>/healthz` and `https://<AGENTFORGE_DOMAIN>/api/v1/ready` (`200`).
- **Every 6 Hours (External Cron/Timer — Not Built In):** Run verified SQLite online backup (`scripts/db_backup.py`), synchronized `agentforge-artifacts` snapshot, Keycloak `pg_dump -Fc`, client-side encryption, and off-server upload.
- **Daily:** Review disk free space (`<75%`), certificate expiry (`>=14d`), and authenticated `MetricsResponse` counters (`auth_failures`, `rate_limit_rejections`, `broker_failures`, `failed_workflows`).
- **Weekly:** Run `LifecycleReconciler.reconcile(dry_run=True)` review; schedule controlled `dry_run=False` workspace cleanup only after verifying zero active/paused conflicts and verifying fresh DB backup.
- **Monthly:** Execute an isolated non-production restore drill in `/tmp/drill/` using `scripts/db_restore.py`, plus `certbot renew --dry-run` (or equivalent CA renewal check) and `pip-audit` / `npm audit --omit=dev` dependency review via CI.
