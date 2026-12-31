# Phase 0 & Phase 1 — Pre-Cutover Baseline, Drift & Security Exposure Audit

- **Repository:** `D:\00. GITHUB\AgentForge` (`main`)
- **Verified `HEAD` Entering Phase 0:** `4707c9660c8d94878d9bf894836846f527ae3c57` (`0` behind, `9` ahead of `origin/main` `9af94ea2b80752bd554eb8e95976314d628318b4`)
- **Execution Mode:** Strictly read-only inspection (`0` container restarts, `0` DB changes, `0` network removals, `0` scheduled tasks, `0` pushes).
- **Mandatory Cutover Plan Correction Addendum:** See [docs/phase_5_19_3_cutover_addendum.md](phase_5_19_3_cutover_addendum.md) (Keycloak suitability, `74a00dfdb54d` rollback snapshot requirement, Migration v5 transactionality, network dependency proof, HAProxy socket allowlist audit, WSL disk capacity, and exact numbered cutover/rollback steps).

---

## 1. Phase 0 Verified Baseline

### A. Live Storage & Verified Encrypted Backups
- **Primary Backup (`F:`):** `F:\AgentForgeBackups\agentforge-live-docker-20261231T101036Z-d80dd2.afbak` (`100,003` B)
- **Offline USB Copy (`G:`):** `G:\AgentForgeBackups\agentforge-live-docker-20261231T101036Z-d80dd2.afbak` (`100,003` B)
- **Recorded & Re-Verified SHA-256 (both `F:` & `G:`):** `248cee9bff57c423149aad51b2688066c330c1c3f4729e77402aa6c280beb63f`
- **Keyfile ACL:** `C:\Users\swika\.agentforge\backup.key` (`24` B, `PROTECTED=True`, `NT AUTHORITY\SYSTEM:FullControl; Swikar\swika:FullControl`, contents never read/exposed).
- **Live DB Consistency vs. Backup:** Online snapshot of live `agentforge-app:/app/agentforge-storage/agentforge.db` returned `source_state_digest = 9ef3539b1612e069f65526da298548d96f6633628d78cdf474ebd5a193382171` (`schema_migrations = 4`) — **bit-for-bit identical** to `.afbak.meta.json` (`source_state_digest` & `source_schema_version: 4`).
- **Workspace Files Preserved:** `.env` (`4443E63481DAAAF7D48CBAD24D57DDE4285BBB49F69DCA77133E3057CB6250A0`), workspace `agentforge.db` (`8DBDBD04BF28BD33C7B8AA6B9BC885AF051BFE913D5A30944F5D1053A75F0554`), and historical untracked files `docs/phase_5_14_persistence_audit.md` and `docs/production_readiness_assessment.md`.

### B. Host Capacity
- `C:\`: `46.66 GB` free (`13.1%` — triggers `<15%` pressure warning).
- `D:\`: `23.39 GB` free (`64.1%`).
- `F:\`: `18.89 GB` free (`60.9%`).

### C. Application & Monitoring State
- `agentforge-tls-proxy` `/healthz`: `200`; `agentforge-frontend` `/healthz`: `200`; `agentforge-app` `/api/v1/health`: `200`; `agentforge-keycloak-iso` discovery: `200`; `agentforge-execution-broker` `/health` (internal): `200 {"status":"ok","docker_available":true}`; `agentforge-sandbox:latest` (`f9db5a25bfef`) present.
- **Prometheus / Alertmanager / Grafana:** Templates exist only for Prometheus scrape & alert rules (`deploy/monitoring/prometheus.yml`, `deploy/monitoring/prometheus-alerts.yml`); **no** Prometheus, Alertmanager, or Grafana containers or Grafana/Alertmanager config manifests are currently running or provisioned.

---

## 2. Phase 1 Runtime Drift & Security Exposure Findings

| Condition | Live Running State (`2026-12-31`) | Expected Hardened `docker-compose.prod.yml` / `HEAD` State | Impact / Classification |
|---|---|---|---|
| **Backend image** | `0b3517eea43b` (`agentforge:0.11.0-pre54`, Up 28h) | Newly built `agentforge:0.11.0` from `HEAD` (`app-runtime`) | **Stale** (local `5d4c8f187747` also predates `18be292`) |
| **`/api/v1/ready`** | `503` (`docker_sandbox: unavailable`, no `mode`, no `oidc`) | `200` (`mode="broker"`, `oidc.status="ok"`) | **Runtime Drift** |
| **`/api/v1/metrics`** | `200` unauthenticated on live `0b3517eea43b` | `401` unauthenticated (`PUBLIC_METRICS_ENABLED=false`) | **Security Exposure Drift** |
| **`/api/v1/metrics/prometheus`** | `401` | `401` unauthenticated | **Protected** (`8c36611` on `HEAD`) |
| **Backend host port** | `0.0.0.0:8000->8000/tcp` & `[::]:8000` | Zero host `ports:` on `agentforge` (dev `docker-compose.yml` uses `127.0.0.1:8000:8000`) | **Exposure Drift** |
| **Frontend host port** | `127.0.0.1:3000->8080/tcp` | Zero host `ports:` on `frontend` (TLS edge only on `:3443`) | **Exposure Drift** |
| **Backend & Broker hardening** | `read_only: false`, `cap_drop: None`, `execution-broker` `Mounts=[]`, `docker-proxy` mounts `/var/run/docker.sock` **`rw`** (`RW=True`) | `read_only: true`, `cap_drop: ALL`, `no-new-privileges:true`, `agentforge-broker-workspaces` mounted, `docker-proxy` socket **`:ro`** | **Hardening Drift** |
| **TLS Proxy Nginx** | Uses legacy `scratch/tls-proxy.conf` (no HTTP/2, no `security-headers-tls.conf` CSP, no Nginx `limit_req_zone`, double-proxies via `frontend`) | `deploy/nginx/agentforge-tls.conf.template` (UID `101:101`, `read_only: true`, `cap_drop: ALL`, IP `172.30.10.250`, `/api/*` direct -> `agentforge:8000`) | **Hardening Drift** |
| **SQLite Schema Version** | `schema_migrations = 4` (container DB `241,664` B + `24,752` B WAL) | **Migration v5** auto-runs at startup with verified pre-v5 `.bak` | **Pending Migration (`v4 -> v5`)** |

---

## 3. Resource Conflicts & Pre-Cutover Blockers

1. **Network Conflict (`agentforge-internal`):** Live `agentforge-internal` has IPAM subnet `172.19.0.0/16` (attached to `agentforge-app`, `agentforge-frontend`, `agentforge-tls-proxy`, `agentforge-execution-broker`), whereas `docker-compose.prod.yml` requires `subnet: 172.30.10.0/24` (`ip_range: 172.30.10.0/25`) and static `tls-proxy` IP `172.30.10.250` matching `RATE_LIMIT_TRUSTED_PROXIES=["172.30.10.250/32"]`.
2. **Legacy Containers Holding Ports / Names:** Running `agentforge-tls-proxy`, `agentforge-frontend`, `agentforge-app`, `agentforge-execution-broker`, and `agentforge-docker-proxy` reuse the exact `container_name`s required by `docker-compose.prod.yml`.
3. **Local Keycloak OIDC Wiring:** To preserve existing `agentforge-keycloak-iso` (`kc-iso-net`, `https://localhost:18445` external / `https://keycloak-iso:8443` internal) without mutating Keycloak data or realms, `agentforge` needs an additive local-cutover Compose overlay joining external `kc-iso-net`, mounting `ca_bundle.pem` (`:ro`, `SSL_CERT_FILE=/etc/ssl/certs/agentforge-kc-ca.pem`), and supplying the existing OIDC/broker/Gemini credentials via read-only secret files (`*_FILE`, never committed).
4. **Gate Status:** Phase 2 requires **explicit user authorization (Authorization Gate A)** before stopping/removing those 5 app-stack containers, recreating `agentforge-internal` / `broker-internal`, running Migration v5, or building/launching the `docker-compose.prod.yml` runtime.
