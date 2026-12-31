# Phase 5.19.1 — Runtime Readiness Diagnosis (`GET /api/v1/ready` -> `503`)

- **Repository:** `D:\00. GITHUB\AgentForge` (`main`)
- **Audit Mode:** Read-only inspection of live Docker containers, image layers, and current repository source code. Live containers were **not** restarted, recreated, or modified.

---

## 1. Observed Live Symptom

Probing the running local stack through `agentforge-tls-proxy` (`https://127.0.0.1:3443/api/v1/ready`) returns HTTP **`503 Service Unavailable`** with:

```json
{
  "ready": false,
  "environment": "production",
  "checks": {
    "storage": {
      "status": "ok",
      "message": "Storage backend 'sqlite' is reachable.",
      "details": { "backend": "sqlite" }
    },
    "docker_sandbox": {
      "status": "unavailable",
      "message": "Docker daemon unreachable or not installed.",
      "details": { "available": false, "fallback_allowed": false }
    },
    "configuration": {
      "status": "ok",
      "message": "Configuration safety rules verified.",
      "details": { "environment": "production" }
    }
  }
}
```

Additionally, live probes detected two secondary runtime-drift symptoms on the same running backend container:
- `GET https://127.0.0.1:3443/api/v1/metrics` returns **`200`** without authentication.
- `GET https://127.0.0.1:3443/api/v1/metrics/prometheus` returns **`401`**.

---

## 2. Direct Container vs. Repository Root-Cause Proof

Inspecting the running container `/agentforge-app` vs. the current repository `HEAD` establishes the exact root cause:

1. **Stale Container Image Running in `/agentforge-app`:**
   - Running container `/agentforge-app` runs image `sha256:0b3517eea43b8bece656a9b0ba3946ff5d231c45d643dba48d6e278284d39642` (`agentforge:0.11.0-pre54`, container created `2026-12-28T19:25:34.438Z` during Phase 4F cutover).
   - Inspecting `/app/backend/app/core/telemetry.py` inside live `/agentforge-app` proved `check_readiness()` calls `CLIDockerClient().is_available()` unconditionally and contains **zero** references to `BrokerDockerClient` or `settings.EXECUTION_BROKER_URL`.
   - Because `Dockerfile` (`app-runtime`) intentionally omits Docker CLI and `/var/run/docker.sock`, `CLIDockerClient.is_available()` returns `False` (`Docker daemon unreachable or not installed.`), and `HOST_EXECUTION_FALLBACK_ALLOWED=false` causes `/api/v1/ready` to fail closed with `503`.
   - That same stale `0b3517eea43b` image predates commit `18be29266d36378211a07906d1010b9157630649` (`security: harden backend config, ASGI request limits, logging, and metrics auth`), which also explains why unauthenticated `/api/v1/metrics` returned `200` on `/agentforge-app`.
   - Note also that local image `agentforge:0.11.0` (`sha256:5d4c8f187747...`, created `2026-12-28T20:39:13Z`) also predates `18be292`, so rebuilding fresh images from current `HEAD` is mandatory at cutover time.

2. **Broker Connectivity Already Works Live Inside `/agentforge-app`:**
   - Inside `/agentforge-app`, `EXECUTION_BROKER_URL=http://execution-broker:8001` and `EXECUTION_BROKER_AUTH_TOKEN` (`HAS_BROKER_TOKEN=True`) are already set.
   - Executing `httpx.get("http://execution-broker:8001/health", timeout=3.0)` inside running `/agentforge-app` succeeded with:
     `STATUS=200 BODY={"status":"ok","docker_available":true}`.

3. **Repository Code Already Contains the Readiness Fix (`18be292`):**
   - Current [`backend/app/core/telemetry.py`](../backend/app/core/telemetry.py) `check_readiness()` inspects `if settings.EXECUTION_BROKER_URL:` first and probes [`BrokerDockerClient`](../backend/app/execution/docker_runner.py)`.is_available()` (`GET http://execution-broker:8001/health`), reporting `status="ok"`, `details={"available": True, "mode": "broker", "fallback_allowed": ...}`, plus evaluating `checks["oidc"]` when `OIDC_ENABLED=true`.
   - Current [`backend/app/main.py`](../backend/app/main.py) `_is_public_path()` requires authentication for both `/api/v1/metrics` and `/api/v1/metrics/prometheus` in production (`PUBLIC_METRICS_ENABLED=false` default).

---

## 3. Phase 5.19.1 Hardening Added

1. **Production Broker Readiness Regression Test:** Added `test_readiness_production_uses_broker_without_local_docker_cli` in [`tests/unit/test_telemetry.py`](../tests/unit/test_telemetry.py) verifying that in `ENVIRONMENT="production"` with `EXECUTION_BROKER_URL` and `OIDC_ENABLED=true`, `/api/v1/ready`:
   - Calls `BrokerDockerClient.is_available()` -> `GET http://execution-broker:8001/health` without touching `CLIDockerClient` (raising `AssertionError` if `CLIDockerClient` is called).
   - Returns HTTP `200` (`ready=True`, `docker_sandbox.status="ok"`, `mode="broker"`, `oidc.status="ok"`) when broker returns `200 {"status": "ok", "docker_available": True}`.
   - Returns HTTP `503` (`ready=False`, `docker_sandbox.status="unavailable"`, `mode="broker"`) when broker returns `503`.
2. **Diagnostic Enhancement in [`scripts/health_check.ps1`](../scripts/health_check.ps1):**
   - Parses `/api/v1/ready` payload to surface `docker_sandbox_status`, `docker_sandbox_mode`, and `oidc_checked`, making stale-container image drift immediately visible.
   - Adds `/api/v1/metrics` authentication probe alongside `/api/v1/metrics/prometheus`.
   - Guards `Get-CimInstance` CPU/RAM queries against restricted CIM environments to prevent divide-by-zero errors.

---

## 4. Status Distinction

- **Source Fix Tested:** YES — `check_readiness()` broker path and production auth metrics guard pass in isolated pytest (`tests/unit/test_telemetry.py`).
- **Live Runtime Fix Applied:** NO — Per strict authorization boundary, `/agentforge-app` remains running on `0b3517eea43b` untouched; live runtime cutover awaits explicit user authorization (`docs/phase_5_19_1_cutover_plan.md`).
