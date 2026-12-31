# Phase 5.17B.1 — Supply-Chain Security Assessment

- **Repository:** `D:\00. GITHUB\AgentForge`
- **Audited Commit Baseline:** `567f83746167c69085876ea0a496ea0f159322ad`
- **Scope:** GitHub Actions pins, container base image digest pins, NPM & Python lockfile determinism, image vulnerability scanning, SBOMs, and artifact provenance.

---

## 1. Currently Implemented Supply-Chain Controls

| Area | Control Observed | Exact Verified Evidence |
|---|---|---|
| **CI Workflow Tokens & Actions** | Minimal `contents: read` token; all 5 external actions pinned to full 40-char commit SHAs | `.github/workflows/ci.yml`: `actions/checkout@11d5960a326750d5838078e36cf38b85af677262`, `actions/setup-python@a26af69be951a213d495a4c3e4e4022e16d87065`, `actions/upload-artifact@ea165f8d65b6e75b540449e92b4886f43607fa02`, `actions/setup-node@49933ea5288caeca8642d1e84afbd3f7d6820020`, `docker/setup-buildx-action@8d2750c68a42422c14e847fe6c8ac0403b4cbd6f` |
| **App & Broker Base Image** | Immutable OCI SHA-256 digest pin | `Dockerfile`: `FROM python:3.13-slim@sha256:8ecf205d1da0963036b80808e1d91b2a92c6eb305ecf9e663b5b4934e33d0f1f` (`builder` and `app-runtime` stages) |
| **Sandbox Base Image** | Immutable OCI SHA-256 digest pin | `sandbox/Dockerfile`: `FROM python:3.13-slim@sha256:8ecf205d1da0963036b80808e1d91b2a92c6eb305ecf9e663b5b4934e33d0f1f` |
| **Frontend Build & Runtime Images** | Immutable OCI SHA-256 digest pins | `frontend/Dockerfile`: `node:24-alpine@sha256:deb5d6677935319519001805859a80efb24b45a7e9e291f574809f3b938eba6f`, `nginxinc/nginx-unprivileged:1.27-alpine@sha256:65e3e85dbaed8ba248841d9d58a899b6197106c23cb0ff1a132b7bfe0547e4c0` |
| **Production Compose Sidecars** | Immutable OCI SHA-256 digest pins | `docker-compose.prod.yml`: `tecnativa/docker-socket-proxy@sha256:be1ac64f33bd82043beb504822a17ba6b71668ea1ad7cf51a9a01d27bb7ab047`, `nginx:1.27-alpine@sha256:65645c7bb6a0661892a8b03b89d0743208a18dd2f3f17a54ef4b76fb8e2f2a10` (reused identically in `.github/workflows/ci.yml` TLS validation) |
| **Frontend Lockfile Integrity** | NPM lockfile v3 with SHA-512 integrity verification | `frontend/package-lock.json` (`lockfileVersion: 3`, `410` `"integrity"` fields; `npm ci --dry-run --ignore-scripts` passed `0`) |
| **Static Security Scans** | Fast Python static checks & dependency advisories | `bandit -r backend/app -q` (`0`), container `pip-audit --no-deps --desc` (`0` CVEs across `41` runtime pkgs), `npm audit --omit=dev` (`0` CVEs across `14` prod deps) |

---

## 2. Verified Supply-Chain Gaps & Priorities

| Gap ID | Severity | Observation | Operational Risk | Recommended Hardening |
|---|---|---|---|---|
| **SC-01** | **High** | **No hash-pinned Python lockfile.** `pyproject.toml` declares `>=` lower bounds without a checked-in `requirements.lock` / `uv.lock` with `--hash=sha256:...`. | Fresh `pip install` builds at different timestamps or on `ubuntu-latest` vs Docker could resolve newer untested PyPI versions; `pip-audit` warns against unhashed `--no-deps`. | Generate a hash-pinned `requirements.lock` (`pip-compile --generate-hashes` or `uv export`) for production container builds and CI `pip install --require-hashes`. |
| **SC-02** | **Medium** | **No container OS + language image scanner in CI.** `container-build` builds images but does not scan Alpine/Debian OS packages or binary layers (e.g., `libssl`, `curl`, `nginx`). | Upstream OS CVEs inside base images (`python:3.13-slim`, `nginx:1.27-alpine`) go undetected between manual base-digest bumps. | Add Trivy (`aquasecurity/trivy-action` pinned by commit SHA) or Grype scan failing on Critical/High fixable OS/runtime vulnerabilities. |
| **SC-03** | **Medium** | **No SBOM generation or build provenance attestation.** Neither CycloneDX/SPDX SBOMs nor Cosign/SLSA signatures are produced during image builds. | Harder incident triage when zero-day advisories drop; no cryptographic verification of image origin before host deployment. | Emit CycloneDX/SPDX SBOMs (`syft` / Trivy) as workflow artifacts and sign release images with Cosign / GitHub `actions/attest-build-provenance` before external registry cutover. |
| **SC-04** | **Medium** | **Internal Compose images use mutable version tags.** `agentforge:0.11.0`, `agentforge-broker:0.11.0`, `agentforge-frontend:0.11.0` are tag-referenced rather than `@sha256:` pinned if pushed to a remote registry. | If pulled from a shared registry during deployment, mutable tags weaken immutability compared to locally built `pull_policy: never` or digest pinning. | Build deterministically on host from verified Git commit or publish to a private OCI registry and pin exact `@sha256:` digests in production overrides. |
| **SC-05** | **Low** | **No Dockerfile lint (`hadolint`) or secrets-overlay Compose check in CI.** | Minor Dockerfile regressions or `deploy/secrets/docker-compose.secrets.example.yml` drift would only be caught locally unless added to CI. | Add pinned `hadolint` step and include `-f docker-compose.prod.yml -f deploy/secrets/docker-compose.secrets.example.yml config -q` inside `compose-and-config-validation`. |
