# AgentForge — Production Observability & Incident Response Architecture

**Audited Baseline:** `3ab9fafbf6f6cbe6561ce6a9751c62e953afb80d` (`main`)  
**Companion Runbooks:** [monitoring_and_maintenance_runbook.md](monitoring_and_maintenance_runbook.md), [security_operations_runbook.md](security_operations_runbook.md)

> [!IMPORTANT]
> **Implemented vs. Target Boundary:** AgentForge implements secret-scrubbing structured JSON logging (`logging_config.py`), request correlation IDs, HTTP health/readiness probes, authenticated JSON & Prometheus metrics (`GET /api/v1/metrics` and `GET /api/v1/metrics/prometheus`), and Prometheus scrape/alert templates (`deploy/monitoring/prometheus.yml`, `deploy/monitoring/prometheus-alerts.yml`). Live Prometheus/Alertmanager servers, OpenTelemetry exporters, external log shipping, dashboards, and external alert routing are **EXTERNAL_DEPENDENCIES** and must be provisioned and tested on the target host.

---

## 1. Signal Inventory: Implemented Today vs. Proposed Production Stack

| Signal Domain | Implemented in Repository Today | Missing / Proposed External Monitoring Architecture | Alert Threshold & Severity |
|---|---|---|---|
| **Application Health & Readiness** | `GET /healthz` (Nginx), `GET /api/v1/health`, `GET /api/v1/version`, `GET /api/v1/ready` (`503` on storage/config/broker/OIDC failure) | External blackbox HTTP/TLS probe every 30s from outside host + uptime history | Down / `503` > 60s -> **SEV-1** |
| **Authentication Failures** | `MetricsResponse.operations.auth_failures`, `authz_denials`, SQLite `identity_audit_events` | Shipper parsing JSON logs + time-series counters for `401`/`403` bursts | >20 failures/min or anomalous `authz_denials` -> **SEV-2** |
| **OIDC Availability** | `/api/v1/ready` validates `is_oidc_configured`; `idp_outage` events logged on discovery/JWKS failure | Synthetic probe of `https://<KEYCLOAK_DOMAIN>/realms/agentforge/.well-known/openid-configuration` | IdP unreachable > 60s -> **SEV-1** |
| **Database Availability & Pool Saturation** | `/api/v1/ready` executes SQLite `store.count()`; `busy_timeout=30000` | *External:* Postgres exporter (`pg_up`, active vs `max_connections`, PgBouncer queue depth, WAL lag) + SQLite WAL size monitor | `>=80%` pool saturation or DB unreachable -> **SEV-1** |
| **Execution Broker Availability** | `execution-broker` `HEALTHCHECK` (`/health`); `/api/v1/ready` (`docker_sandbox.mode="broker"`); `operations.broker_failures` | Alert on `broker_failures` increase or `agentforge-execution-broker` unhealthy | `ready` degraded / broker down -> **SEV-2** |
| **Sandbox Execution Failures** | `execution_reports` table + `execution-broker` JSON logs + timeouts (`60s`) | Log query alerting on sudden spike in `ContainerSecurityError` / timeouts / OOMs | Spike in `SecurityError` or escape signals -> **SEV-1/SEV-2** |
| **Workflow & Queue Failures** | `MetricsResponse.workflows` (`active`, `failed`, `paused`, `failure_rate_percentage`) | Time-series delta tracking + alert on sustained elevated `failure_rate_percentage` | Sustained `>25%` failures or wedged runs -> **SEV-2** |
| **HTTP Rate Limiting** | Nginx `429` access logs; FastAPI `operations.rate_limit_rejections`; `503` if `SqliteRateLimitStore` fails closed | Shipper alert on HTTP `429` spikes & **immediate page on `503`** limiter error | Any `503` fail-closed -> **SEV-2**; `429` burst -> **SEV-3** |
| **Artifact Integrity (`INTEGRITY_VIOLATION`)** | Release/recovery SHA-256 verification fail-closed; `LifecycleReconciler` emits `INTEGRITY_VIOLATION` events | Scheduled dry-run reconciliation log monitor alerting immediately on any violation | `>= 1 INTEGRITY_VIOLATION` -> **SEV-2 (freeze releases)** |
| **Backup Success & Age** | `.sha256.json` manifest `created_at`, `integrity_check`, `table_counts` on manual/pre-v5 runs | External timer/heartbeat + off-host bucket object age check | Last verified off-host backup age `> 8h` or job failure -> **SEV-2** |
| **Disk, CPU & Memory Capacity** | Compose CPU/memory limits enforced (`docker-compose.prod.yml`) | Host node exporter / cloud agent metrics on `/var/lib/docker`, `/var/log`, CPU, RAM | Disk `>=75%` warn (**SEV-3**), `>=85%` critical (**SEV-1**); OOM kills -> **SEV-2** |
| **TLS Certificate Expiration** | Nginx enforces TLS 1.2/1.3 only | Daily blackbox TLS expiry probe + `certbot.timer` failure alert | `<14d` remaining (**SEV-2**); `<7d` (**SEV-1**) |
| **Container Restarts** | `restart: unless-stopped` + Docker healthchecks | Container daemon/cAdvisor restart counter monitor | `>= 2` unexpected restarts in 15m -> **SEV-2** |
| **Migration Failures** | `_cross_process_migration_lock` + atomic rollback + `CRITICAL`/`ERROR` log | Startup failure & crashloop log monitor (`Configuration validation failed` / SQLite errors) | Migration/startup failure -> **SEV-1** |
| **Lifecycle Reconciliation** | Structured `ReconciliationEvent` JSONL log output (no built-in scheduler yet) | External systemd/cron wrapper shipping JSONL audit summaries | Lock contention timeout / `INTEGRITY_VIOLATION` -> **SEV-2** |

---

## 2. Target Log Collection, Metrics & Alerting Architecture

### 1. Structured Log Pipeline & Mandatory Redaction
- **Producer Configuration:** Set `LOG_FORMAT=json` and `LOG_LEVEL=INFO` on `agentforge` and `execution-broker` ([`logging_config.py`](../backend/app/core/logging_config.py)), preserving `X-Correlation-ID` (`CorrelationIdMiddleware`). Configure Docker daemon log driver rotation (`max-size: 20m`, `max-file: 5`) alongside shipping container `stdout`/`stderr` + Nginx access/error logs to central immutable storage (e.g., Vector/Fluent Bit -> Loki/CloudWatch/SIEM).
- **Redaction Rules:** Backend `RedactingLogFilter` & `scrub_log_text()` strip Gemini/OpenAI/GitHub keys, `Bearer` tokens, and `agentforge_session`/`agentforge_oidc_state` cookies. Ensure upstream Nginx logs never log `Authorization`, `Cookie`, or `X-CSRF-Token` headers.
- **Retention Guidance:** Retain application/access logs at least **30 days** online; retain immutable security audit logs (`approval_audit_events`, `identity_audit_events`, `ReconciliationEvent` JSONL, Keycloak Admin events) for **90+ days** off-host.

### 2. Proposed Metrics & Dashboards
Since AgentForge exposes authenticated JSON `/api/v1/metrics` (`PUBLIC_METRICS_ENABLED=false`), bridge into external monitoring by either:
1. Adding a lightweight host metrics-poller sidecar/cron using an authorized service credential against internal endpoints + Node Exporter + cAdvisor + Postgres Exporter + Blackbox Exporter into Prometheus/Grafana, **or**
2. Implementing native OpenTelemetry / Prometheus `/metrics` (behind private monitoring network/auth) in a future observability enhancement.
- **Core Operational Dashboards:** Edge HTTP status/429s + TLS expiry, Backend Health/Ready/RateLimit/Errors, Governance Releases & Workflow Failure Rates, Sandbox Broker/Proxy Health, Host Disk/Memory/Backup Freshness.

---

## 3. Alert Routing, Severity & Security Investigation Workflow

- **Alert Routing & On-Call Response:** Route **SEV-1** (service down, DB/IdP/TLS expiry outage, suspected compromise, unapproved release) immediately to synchronous paging (PagerDuty/Opsgenie/phone) with `<15 min` acknowledgement; route **SEV-2** (`INTEGRITY_VIOLATION`, backup failure, `<14d` TLS cert, `503` rate-limiter backend error, ACL error) within `30 min`; route **SEV-3** (`>=75%` disk warning, legitimate-blocked `429` burst) to business-hours triage (`<4h`).
- **Security Event Investigation Workflow:**
  1. Correlate caller `X-Correlation-ID` across `tls-proxy`, `agentforge-app`, and `execution-broker` logs.
  2. Cross-reference actor/session state in SQLite `identity_audit_events` and governance hash chains (`GET /api/v1/approval/requests/{id}/audit/verify`).
  3. Preserve forensic snapshots (`scripts/db_backup.py` + `ReconciliationEvent` JSONL + container logs) prior to cleanup and execute containment/recovery per [security_operations_runbook.md](security_operations_runbook.md).
