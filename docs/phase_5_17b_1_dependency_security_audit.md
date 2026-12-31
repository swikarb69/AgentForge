# Phase 5.17B.1 — Dependency Security Audit (Frontend & Backend)

- **Repository:** `D:\00. GITHUB\AgentForge`
- **Audited Commit Baseline:** `567f83746167c69085876ea0a496ea0f159322ad`
- **Policy Stance:** Zero unapproved package upgrades performed during audit. All upgrade recommendations below are scoped for a dedicated follow-up maintenance PR after authorized remote CI baseline verification.

---

## 1. Frontend Dependency Audit (`frontend/`)

### 1.1 Production Runtime Dependencies (`npm audit --omit=dev`)
- **Result:** **`0` vulnerabilities** across all **`14`** production dependencies shipped in `frontend/package.json` (`react`, `react-dom`, `react-router-dom`, `@tanstack/react-query`, `lucide-react`, `zod`).
- **Build Impact:** None of the `5` full-audit advisories below enter the Vite production bundle (`frontend/dist/`).

### 1.2 Full Frontend Audit (`npm audit --json`) — All 5 Advisories Detailed

Every reported advisory exists strictly inside test-runner (`vitest`) and test-DOM (`jsdom`) `devDependencies`:

| Package | Severity | Direct / Indirect | Vulnerable Range | Advisory / GHSA IDs | Technical Summary | Patched Fix Target (`npm audit`) | SemVer Impact |
|---|---|---|---|---|---|---|---|
| **`tinypool`** | **Critical** | Indirect (`vitest`) | `<=2.1.1` | `1241260` (`GHSA-5gmw-xhrv-c9v3`, `<=2.1.0`), `1241261` (`GHSA-85c8-ppgw-ccpr`, `<2.1.2`) | Prototype Pollution -> Remote Code Execution via worker options (`GHSA-5gmw-xhrv-c9v3`) and `run()` options gadget (`GHSA-85c8-ppgw-ccpr`) | `vitest@5.1.2` | **SemVer Major** |
| **`@vitest/mocker`** | **Moderate** | Indirect (`vitest`) | `<=4.1.11` | `1193684` (`GHSA-82fw-gwwq-j7x9`, `>=2.1.0 <4.1.11`), `1242767` (`GHSA-qxg6-89mg-rqv8`, `>=2.1.0-beta.7 <4.1.12`) | Arbitrary file read / path traversal via redirect mock (`GHSA-82fw-gwwq-j7x9`); code injection via unauthenticated manual mock registration (`GHSA-qxg6-89mg-rqv8`) | `vitest@5.1.2` | **SemVer Major** |
| **`vitest`** | **Critical** | **Direct devDep** (`^3.1.2`, installed `3.2.7`) | `0.0.95 - 4.1.10` | Transitive via `@vitest/mocker` & `tinypool` | Inherits `@vitest/mocker` & `tinypool` worker-pool advisories in local/CI Vitest test runs | `vitest@5.1.2` | **SemVer Major** |
| **`parse5`** | **High** | Indirect (`jsdom`) | `7.0.0 - 8.1.0` | `1253787` (`GHSA-wp8c-jm64-5g84`, `>=7.0.0 <8.1.1`) | Denial of Service (unbounded resource handling) via incorrect low-surrogate pairing in HTML parsing | `jsdom@31.3.0` | **SemVer Major** |
| **`jsdom`** | **High** | **Direct devDep** (`^26.1.0`) | `20.0.0 - 27.0.0` | Transitive via `parse5` | Inherits `parse5` HTML-parser DoS during test-DOM rendering | `jsdom@31.3.0` | **SemVer Major** |

### 1.3 Production & Developer Risk Assessment
- **Production Runtime Exposure:** **Zero.** `nginxinc/nginx-unprivileged` serves static compiled bundle assets only; neither `vitest`, `@vitest/mocker`, `tinypool`, `jsdom`, nor `parse5` exists in the Nginx image or production client bundle.
- **Developer / CI Runner Exposure:** Low-to-moderate in normal repo CI because AgentForge executes only trusted repository test files (`5` Vitest files, `18` tests), never untrusted third-party inputs passed to Vitest mocks/worker options or untrusted HTML strings to `jsdom`. Still, critical/high tooling advisories should not linger unaddressed.
- **Why Blind `npm audit fix --force` Must Not Be Used:** Both fixes cross SemVer major boundaries (`vitest ^3.1.2 -> 5.1.2` and `jsdom ^26.1.0 -> 31.3.0`), which risk breaking `vite ^6.3.2`, `@testing-library/react`, `msw ^2.7.5`, or Node `24` test environment bindings if applied without testing.

### 1.4 Frontend Lockfile Integrity
- Verified `frontend/package-lock.json` (`205,900` bytes, `lockfileVersion: 3`, **`410`** SHA-512 `"integrity"` entries).
- Verified clean lockfile reproducibility with `npm ci --dry-run --ignore-scripts` (`up to date in 1s`, exit code `0`).

---

## 2. Backend & Container Python Dependency Audit (`pip-audit`)

### 2.1 Production Container Runtime (`agentforge:0.11.0`)
- Extracted `python -m pip list --format=freeze` from running `agentforge-app` container (`42` total rows = `agentforge==0.11.0` + **`41`** third-party PyPI dependencies).
- Filtered out the local package `agentforge==0.11.0` (which is not published to PyPI) and audited the `41` runtime packages offline against PyPI advisories via `python -m pip_audit -r ... --no-deps --desc`:
  - **Result:** **`No known vulnerabilities found`** (`PIP_AUDIT_EC=0`).
- **Observed Tool Warning:** `pip-audit` emitted expected warnings recommending hash-pinned requirements (`pip-compile --generate-hashes`) instead of unhashed freeze lists with `--no-deps`.

### 2.2 Developer Host Environment vs Clean CI Isolation
- Previous diagnostics confirmed the developer workstation's shared Anaconda base Python environment carries unrelated host packages (`~576` non-AgentForge advisories) that must never be conflated with AgentForge runtime dependencies.
- Both `.github/workflows/ci.yml` (`ubuntu-latest` fresh `pip install -e ".[dev]"` + `pip-audit --desc`) and `Dockerfile` multi-stage `python:3.13-slim` builds isolate AgentForge from developer host packages.
- However, because `pyproject.toml` declares lower bounds (`>=`), dependency resolution across builds is not hash-locked unless a pinned lockfile (`requirements.lock`) is introduced (detailed in [phase_5_17b_1_supply_chain_assessment.md](phase_5_17b_1_supply_chain_assessment.md)).

---

## 3. Scoped Frontend Dev-Dependency Remediation Plan

When authorized to run a dedicated maintenance PR after pushing `main`:
1. Upgrade `vitest` (`^3.1.2` -> `^5.1.2`+) and `jsdom` (`^26.1.0` -> `^31.3.0`+) in `frontend/package.json` and regenerate `frontend/package-lock.json`.
2. Check compatibility with `vite` (`^6.3.2` vs Vite version required by Vitest 5.x), `msw` (`^2.7.5`), `@testing-library/react`, and Node `24`.
3. Verify zero regressions via `npm ci`, `npm run typecheck`, `npm run lint`, `npm run format:check`, `npm test`, `npm run build`, `npx playwright test`, and `npm audit --json` (`0` vulnerabilities).
