# Phase 5.19.1 — Final Runtime Readiness, Network & Cutover Assessment Report

- **Repository:** `D:\00. GITHUB\AgentForge` (`main`)
- **Starting `HEAD`:** `927e365db041f237212897dd7abc70b65134f8ba` (`origin/main`: `9af94ea2b80752bd554eb8e95976314d628318b4`)
- **Preservation Verified:** `.env` (`4443E634...`), `agentforge.db` (`8DBDBD04...`), `13` Docker containers, `11` volumes, and `0` scheduled tasks remain completely untouched.

---

## 1. Executive Summary

All five Phase 5.19 runtime/host observations (`A` through `E`) are now completely diagnosed and proven with direct container, socket, partition, and test evidence:

1. **Why `/api/v1/ready` returned `503` (`docker_sandbox: unavailable`):** Live `agentforge-app` runs stale pre-`18be292` image `0b3517eea43b` (`agentforge:0.11.0-pre54`), whose `/app/backend/app/core/telemetry.py` lacks `BrokerDockerClient` probing. Live connectivity from `agentforge-app` to `http://execution-broker:8001/health` already works (`200 {"status":"ok","docker_available":true}`), and current repository `HEAD` code passes production broker readiness without Docker CLI (`tests/unit/test_telemetry.py`). Running `agentforge-app` remains `503` strictly because containers were intentionally not restarted.
2. **Why `agentforge-app` binds `0.0.0.0:8000` / `[::]:8000`:** Running `agentforge-app` was launched in Phase 4F prior to commit `23eae4b`, which pinned `docker-compose.yml` to `127.0.0.1:8000:8000`. Hardened `docker-compose.prod.yml` publishes **zero** ports on backend, frontend, execution broker, and docker proxy — exposing only `tls-proxy` (`127.0.0.1:3443->8443`).
3. **Broker & Network Isolation + Cutover Prerequisite Discovered:** `agentforge-internal` and `broker-internal` are both `Internal=true`, and sensitive ports (`8001`, `2375`, `5432`, `9000`) are unreachable from the host (`False`). However, migrating from legacy `agentforge-internal` (`172.19.0.0/16`) to `docker-compose.prod.yml` (`172.30.10.0/24`, `tls-proxy` `172.30.10.250`) requires removing & recreating `agentforge-internal` (without `-v`) during cutover ([`docs/phase_5_19_1_cutover_plan.md`](phase_5_19_1_cutover_plan.md)).
4. **Why `F:\AgentForgeBackups\` was absent despite `18.89 GB` free:** Partition `F:\` (`18.89 GB` / `31.00 GB` free) shares physical NVMe `Disk 0` with `C:`, `D:`, and `E:`. Phase 5.18-Z measured `F:\` capacity as a target; `F:\AgentForgeBackups\` does not exist because interactive backup key initialization has not yet been authorized.

---

## 2. Modified Code, Tests & Monitoring Scripts

- [`tests/unit/test_telemetry.py`](../tests/unit/test_telemetry.py): Added `test_readiness_production_uses_broker_without_local_docker_cli` verifying HTTP broker `/api/v1/ready` in `ENVIRONMENT="production"` without invoking `CLIDockerClient`.
- [`scripts/health_check.ps1`](../scripts/health_check.ps1): Added `/api/v1/ready` JSON (`docker_sandbox_status`, `docker_sandbox_mode`, `oidc_checked`) parsing, `/api/v1/metrics` auth probe, and CIM error guards.
- [`scripts/docker_health_audit.ps1`](../scripts/docker_health_audit.ps1): Added `host_port_bindings` and `has_wildcard_host_port` to separate OCI `EXPOSE` metadata from bound host ports.

---

## 3. Validation Summary (Verified After Final Code/Script Edits)

- **Isolated Backend Full Pytest Suite:** `1,191 passed, 18 skipped, 1 warning` (`FULL_PYTEST_EC=0`; `AGENTFORGE_DISABLE_DOTENV=1` + `AGENTFORGE_FORBIDDEN_DB_PATH`).
- **Ruff (`check` + `format --check`):** Exit `0` across all `242` files.
- **MyPy (Windows & Linux platforms):** Exit `0` (`141` source files).
- **Bandit:** Exit `0` (`backend`).
- **PowerShell AST Parse & Live Read-Only Probes:** `PARSE_ERRORS=0` on both `.ps1` scripts; live `health_check.ps1` & `docker_health_audit.ps1` exit `0`.
- **Compose Static Validation (`config -q`):** `0` across `docker-compose.yml`, `+ frontend`, `+ keycloak`, `docker-compose.prod.yml`, and `docker-compose.prod.yml + secrets.example.yml`.

---

## 4. Remaining Actions Requiring Explicit Authorization

1. Authorize & execute [`docs/phase_5_19_1_cutover_plan.md`](phase_5_19_1_cutover_plan.md) to rebuild images from `HEAD` and bring up `docker-compose.prod.yml` cleanly so live `/api/v1/ready` returns `200` (`mode=broker`), `/api/v1/metrics` returns `401`, and port `8000` is unexposed.
2. Create `~/.agentforge/backup.key`, run first `scripts/backup_automation.py` backup into `F:\AgentForgeBackups\`, run `scripts/install_backup_task.ps1`, and copy `.afbak` offline to removable USB storage.
