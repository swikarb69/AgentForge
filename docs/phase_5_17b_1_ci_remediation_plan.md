# Phase 5.17B.1 — CI & Supply-Chain Remediation Plan

- **Repository:** `D:\00. GITHUB\AgentForge`
- **Audited Commit Baseline:** `567f83746167c69085876ea0a496ea0f159322ad`
- **Objective:** Coordinate authorized remote CI verification on `main`, followed by isolated maintenance and supply-chain hardening improvements without mixing unrelated changes into production infrastructure cutover.

---

## 1. CI Job Coverage & Verification Matrix

| CI Job (`.github/workflows/ci.yml`) | Local Windows Verification (Phase 5.17B.1) | Expected `ubuntu-latest` CI Verification | Current Gap / Note |
|---|---|---|---|
| `lint-and-format` | `ruff check .` (`0`), `ruff format --check .` (`241` files, `0`) | Same (`ubuntu-latest`, Python `3.13`) | Covered; awaiting push |
| `type-check` | `mypy backend/app` (`133` source files, `0`) | Same | Covered; awaiting push |
| `security-scan` | `bandit -r backend/app -q` (`0`), container `pip-audit` (`0` CVEs across `41` packages) | Fresh PyPI `pip install -e ".[dev]"` + `pip-audit --desc` | Add hash-pinned lockfile later (`SC-01`) |
| `test-suite` | Isolated focused suite: `83 passed` (`39.47s`) + `test_workspace_security.py` `20 passed, 1 skipped` | Full pytest suite `--cov=backend/app --cov-fail-under=80`, symlink test executes unskipped | Full suite passes locally per Phase 5.17A.2; Linux run unverified post-`93b3fdf` |
| `runtime-isolation` | `test_docker_runtime_isolation.py` (`8 passed` within the `83`-test isolated run) | Built sandbox image + Linux cgroup/network/mount isolation tests | Awaiting Ubuntu Docker runner verification |
| `broker-compose-e2e` | Not executed locally on `567f837` (CI spins dedicated isolated Compose stack) | Ephemeral `docker-proxy` + `execution-broker` + `agentforge` with `FAIL_IF_SKIPPED=true` | Awaiting authorized push to confirm post-`5.14` broker E2E on CI |
| `frontend-quality` | `npm ci --dry-run` (`0`), `typecheck` (`0`), `lint` (`0`), `format:check` (`0`), `vitest` (`18 passed`), `vite build` (`0`), `playwright` (`4 passed`, `21.9s`) | Same on Node `24` + Python `3.13` Chromium | Scoped upgrade PR needed for `vitest`/`jsdom` dev-dep advisories (`5` CVEs) |
| `compose-and-config-validation` | Dev/frontend Compose (`0`), Prod Compose fail-closed (`1` missing vars / `0` with vars), Prod + secrets overlay (`0`) | Same + real Linux `nginx -t` with disposable cert and UID `101` | Add `deploy/secrets/docker-compose.secrets.example.yml` check to CI (`SC-05`) |
| `container-build` | Local `agentforge:0.11.0`, `agentforge-frontend:0.11.0`, `agentforge-execution-broker` preserved | Multi-stage Docker Buildx verification | Add Trivy + SBOM + `hadolint` later (`SC-02`, `SC-03`, `SC-05`) |

---

## 2. Sequenced Execution Roadmap

### Stage 1 — Authorized Push & Remote CI Baseline Verification (Immediate Next Step When Authorized)
- **Precondition:** Explicit user authorization to run `git push origin main` (without `--force`, tags, or workflow bypasses).
- **Action:** Push `main` (containing `93b3fdf..HEAD`) to `origin/main` so GitHub Actions executes all `9` jobs cleanly on Linux against the latest commit.
- **Exit Criteria:** GitHub Actions run status=`completed`, conclusion=`success` across all `9` jobs on the exact pushed SHA, proving remote CI parity for Phases `5.13`–`5.17B.1`.

### Stage 2 — Scoped Frontend Dev-Dependency Maintenance PR (Separate PR After Stage 1)
- **Target:** Remediate the `5` npm `devDependencies` advisories (`vitest`, `tinypool`, `@vitest/mocker`, `jsdom`, `parse5`) without blocking production baseline verification.
- **Steps:**
  1. Upgrade `vitest` (`^3.1.2` -> `^5.1.2`+) and `jsdom` (`^26.1.0` -> `^31.3.0`+) in `frontend/package.json` on a short-lived maintenance branch.
  2. Resolve any Vitest `5.x` / Vite `^6.3.2` / `jsdom` `31.x` / MSW `^2.7.5` compatibility breaking changes.
  3. Require green `npm ci`, `npm run typecheck`, `npm run lint`, `npm run format:check`, `npm test`, `npm run build`, `npx playwright test`, and `npm audit --json` (`0` vulnerabilities).

### Stage 3 — CI Supply-Chain Hardening PR (Separate PR Prior to Long-Term Production Cadence)
- **Targets (`SC-01`..`SC-05`):**
  1. Generate hash-pinned `requirements.lock` for deterministic container installs and `pip-audit` validation.
  2. Add Trivy container scan + CycloneDX/SPDX SBOM artifact export to `.github/workflows/ci.yml` (all actions pinned by 40-char commit SHA).
  3. Add `hadolint` and `docker compose -f docker-compose.prod.yml -f deploy/secrets/docker-compose.secrets.example.yml config -q` to `compose-and-config-validation`.
  4. Document release signing / Cosign / `@sha256:` private-registry digest pinning workflow before multi-host distribution.
