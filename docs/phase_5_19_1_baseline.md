# Phase 5.19.1 — Baseline & Preservation Verification

- **Repository:** `D:\00. GITHUB\AgentForge`
- **Git Branch:** `main`
- **Starting `HEAD`:** `927e365db041f237212897dd7abc70b65134f8ba`
- **Remote Tracking `origin/main`:** `9af94ea2b80752bd554eb8e95976314d628318b4` (`5` local commits ahead, `0` behind)
- **Preserved Untracked Audit Files:** `docs/phase_5_14_persistence_audit.md`, `docs/production_readiness_assessment.md`

---

## 1. Preserved Workspace Files & Hashes

| Asset | Size (Bytes) | SHA-256 | Preserved? |
|---|---|---|---|
| `D:\00. GITHUB\AgentForge\.env` | `289` | `4443E63481DAAAF7D48CBAD24D57DDE4285BBB49F69DCA77133E3057CB6250A0` | **Yes** (never printed or edited) |
| `D:\00. GITHUB\AgentForge\agentforge.db` | `245,760` | `8DBDBD04BF28BD33C7B8AA6B9BC885AF051BFE913D5A30944F5D1053A75F0554` | **Yes** (enforced via `AGENTFORGE_FORBIDDEN_DB_PATH`) |
| `F:\AgentForgeBackups\` | N/A | Does not exist (`Test-Path == False`) | **Yes** (uncreated) |
| `~/.agentforge/backup.key` | N/A | Not initialized by agent | **Yes** |
| Windows Scheduled Tasks (`AgentForge*`) | N/A | `0` tasks registered | **Yes** |

---

## 2. Preserved Live Docker Inventory (`13` Total Containers / `17` Images / `11` Volumes / `10` Networks)

- **Running (`7`):** `agentforge-tls-proxy`, `agentforge-app` (`0b3517eea43b`), `agentforge-keycloak-iso`, `agentforge-kc-postgres-iso`, `agentforge-frontend` (`8e13a31c4a18`), `agentforge-execution-broker` (`74a00dfdb54d`), `agentforge-docker-proxy`.
- **Exited (`6`):** `agentforge-kc-tls`, `agentforge-kc-postgres-tls`, `agentforge-kc-retest`, `agentforge-kc-postgres-retest`, `agentforge-keycloak-dev`, `agentforge-keycloak-postgres`.
- **Policy Compliance:** Zero containers restarted, recreated, stopped, or removed; zero volumes pruned; zero public tunnels started; zero purchases made.
