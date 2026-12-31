# Phase 5.19.1 — Traceable Acceptance Matrix

- **Repository:** `D:\00. GITHUB\AgentForge` (`main`)
- **Explicit Distinction Labels:** `Source fix tested` | `Compose fix validated` | `Runtime fix not applied` | `Runtime fix verified`
- **Row Verdicts:** `PASS` | `FAIL` | `BLOCKED` | `NOT TESTED` | `NOT APPLICABLE`

---

| ID | Investigation / Hardening Item | Fix State | Verification & Observed Result | Verdict | Remaining Gap |
|---|---|---|---|---|---|
| **5.19.1-A** | Diagnose `/api/v1/ready` `503` (`docker_sandbox: unavailable`) on running `agentforge-app` | `Source fix tested` / `Runtime fix not applied` | Proved running `0b3517eea43b` lacks `BrokerDockerClient` in `telemetry.py`; `http://execution-broker:8001/health` returned `200 {"status":"ok","docker_available":true}` inside `agentforge-app`; added `test_readiness_production_uses_broker_without_local_docker_cli` (`14/14` in `test_telemetry.py`) | **PASS** *(Diagnosis & Source Verified)* | Running `agentforge-app` still `503` until authorized cutover rebuilds & recreates containers |
| **5.19.1-B** | Diagnose `agentforge-app` wildcard `0.0.0.0:8000` / `[::]:8000` binding | `Compose fix validated` / `Runtime fix not applied` | Proved `agentforge-app` predates `23eae4b`; `docker-compose.yml` binds `127.0.0.1:8000:8000`; `docker-compose.prod.yml` binds zero backend ports (`config -q` exit `0`) | **PASS** *(Diagnosis & Compose Verified)* | Running `agentforge-app` still binds `::`/`0.0.0.0:8000` until authorized cutover |
| **5.19.1-C** | Verify broker connectivity & Docker network isolation | `Compose fix validated` / `Runtime fix not applied` | `agentforge-internal` & `broker-internal` `Internal=true`; `8001`/`2375`/`5432`/`9000` unreachable (`False`); detected `172.19.0.0/16` vs `docker-compose.prod.yml` `172.30.10.0/24` cutover requirement | **PASS** | Must remove legacy `172.19.0.0/16` `agentforge-internal` network (keeping volumes) during cutover |
| **5.19.1-D** | Verify `docker-compose.prod.yml` TLS-proxy-only exposure | `Compose fix validated` | `docker-compose.prod.yml` & `+ secrets.example.yml` passed `config -q` (`0`); only `tls-proxy` exposes `:3443->8443` | **PASS** | Live cutover to `docker-compose.prod.yml` awaiting explicit approval |
| **5.19.1-E** | Resolve `F:\AgentForgeBackups\` discrepancy | **NOT APPLICABLE** *(No Bug)* | `Get-Disk` + `Get-Partition` proved `C:/D:/E:/F:` share `Disk 0`; `F:\` is mounted with `18.89 GB` free; `F:\AgentForgeBackups` absent because interactive keyfile backup hasn't run yet | **PASS** | User must initialize `~/.agentforge/backup.key`, run first backup, and copy offline to USB |
| **5.19.1-F** | Monitoring script diagnostics & full validation suite | `Source fix tested` | Updated `health_check.ps1` & `docker_health_audit.ps1` (`PARSE_ERRORS=0`, live `EC=0`), `ruff` (`0`), `mypy` Win+Linux (`0`), `bandit` (`0`), `1,191 passed / 18 skipped` isolated pytest | **PASS** | Live container cutover runtime re-verification deferred to post-cutover check |
