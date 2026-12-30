# Phase 5.17B.0 — Final Preflight, CI Plan & Readiness Verdict

- **Repository:** `D:\00. GITHUB\AgentForge`
- **Branch / Audited Starting HEAD:** `main` at `37903b48a46f02511ce07149ba1a95cc98dd394d` (`14` commits ahead of `origin/main` at `93b3fdf`)
- **Final Verdict:** **`READY_FOR_AUTHORIZATION`** *(Planning, blocker register, security acceptance criteria, and local isolation verification are complete and internally consistent so explicit authorization can now be requested for Phase 5.17B external provisioning and authorized remote CI push. **This does NOT mean AgentForge is production-ready.**)*

---

## 1. Summary of Preflight Deliverables & Blocker Counts

- **Total Open Blockers Before Public Production Exposure:** **`16` (`7` Critical, `5` High, `4` Medium)** documented in [phase_5_17b_0_production_blocker_register.md](phase_5_17b_0_production_blocker_register.md).
- **Documents Produced:**
  1. [phase_5_17b_0_infrastructure_preflight.md](phase_5_17b_0_infrastructure_preflight.md) — Host, Keycloak, Postgres, network, secrets, and Phase 5.16–5.17A.2 reconciliation.
  2. [phase_5_17b_0_production_blocker_register.md](phase_5_17b_0_production_blocker_register.md) — `16` prioritized blockers with owner actions, validation, and rollback.
  3. [phase_5_17b_0_deployment_sequence.md](phase_5_17b_0_deployment_sequence.md) — Ordered `18`-step deployment & gating sequence.
  4. [phase_5_17b_0_security_acceptance_plan.md](phase_5_17b_0_security_acceptance_plan.md) — `18` measurable production security & recovery acceptance tests (`ACC-01`..`ACC-18`).
  5. [phase_5_17b_0_rollback_and_recovery_plan.md](phase_5_17b_0_rollback_and_recovery_plan.md) — `11`-domain rollback/DR procedures distinguishing tested local mechanics from untested external targets.

---

## 2. CI, Supply-Chain & Dependency Outstanding Work Plan (Section 9)

These CI/supply-chain actions remain pending separate authorization (do **not** trigger remote CI or upgrade packages inside Phase 5.17B.0):

| Work Item | Current Observed Status | Planned Action Under Separate Authorization |
|---|---|---|
| **GitHub Actions Verification on Latest `main`** | Remote `origin/main` sits at `93b3fdf` (`14` commits behind local Phase 5.13–5.17B.0 commits). | Push `main` once explicitly authorized and confirm all `9` workflow jobs (`lint-and-format`, `type-check`, `security-scan`, `test-suite`, `runtime-isolation`, `broker-compose-e2e`, `frontend-quality`, `compose-and-config-validation`, `container-build`) pass on the exact HEAD SHA. |
| **Required CI Jobs & Broker Integration Coverage** | `test-suite` verifies unit/integration coverage (`>=80%`); `runtime-isolation` (`8` sandbox tests) and `broker-compose-e2e` (`FAIL_IF_SKIPPED=true` `test_compose_broker_runtime.py`) run only on Ubuntu CI or when `EXECUTION_BROKER_URL` is active. | Confirm `runtime-isolation` + `broker-compose-e2e` + `test_config.py` `.env`-free execution pass natively on Ubuntu GitHub runners; consider pinning `AGENTFORGE_DISABLE_DOTENV=1` / `AGENTFORGE_FORBIDDEN_DB_PATH` in local developer test docs. |
| **Windows / Linux Parity** | Local Windows host passed `1183/1183` isolated tests (plus Windows symlink privilege skip at `test_workspace_security.py:162`); POSIX `0440`/`0600`/`0640` permissions, Unix UID `101`/`10001` file ACLs, and `nginx -t` file-ownership behavior can only be enforced natively on Linux. | Execute Linux runner CI (`ubuntu-latest`) and live Linux host POSIX `chmod`/`chown` verification checks cleanly during Phase 5.17B Steps `8–10`. |
| **Python Dependency Audit (`pip-audit`)** | Production image `agentforge:0.11.0` (`41` pinned third-party packages): **`0` vulnerabilities** (`pip-audit --no-deps --desc`); host shared Anaconda base env contains `576` non-AgentForge system advisories excluded from production images. | Continue running `pip-audit --desc` in clean Ubuntu CI runner (`security-scan` job) before every release tag/cutover. |
| **Frontend `npm` Dev-Dependency Advisories** | `npm audit --omit=dev` (`14` prod deps): **`0` prod vulnerabilities**; full `npm audit`: **`5` dev-tool advisories** (`@vitest/mocker` mod, `jsdom`/`parse5` high, `vitest`/`tinypool` critical). | Schedule a scoped dev-tooling upgrade review (`vitest`/`jsdom`) cleanly separated from production infrastructure changes and re-verify Vitest + Playwright after upgrading. |
| **Image Scanning, SBOM & Supply-Chain Controls** | `.github/workflows/ci.yml` pins GitHub Actions by full 40-char commit SHA and `Dockerfile` / `docker-compose.prod.yml` pin upstream base images by OCI digest; dedicated `trivy`/`grype` scanning, SBOM (`syft`/CycloneDX), `hadolint`, and private-registry digest pinning for internal images (`agentforge*`) are absent. | Add Trivy container scan + CycloneDX/SPDX SBOM generation + optional `hadolint` job to CI, and sign/pin internal `agentforge*` release digests if distributed through a private OCI registry. |
