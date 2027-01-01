# AgentForge

> Autonomous AI Software Engineer — from GitHub Issue to Tested Pull Request.

[![CI Foundation](https://github.com/swikarb69/AgentForge/actions/workflows/ci.yml/badge.svg)](https://github.com/swikarb69/AgentForge/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)
[![Python Version](https://img.shields.io/badge/python-3.13%2B-blue.svg)](pyproject.toml)
[![Code Style: Ruff](https://img.shields.io/badge/code%20style-ruff-000000.svg)](https://github.com/astral-sh/ruff)
[![Type Checked: MyPy](https://img.shields.io/badge/type_checked-mypy-blue.svg)](https://mypy-lang.org/)

AgentForge is an autonomous AI software-engineering agent designed to take a GitHub issue, analyze the target repository, formulate a minimal implementation plan, synthesize code and tests, execute tests inside an isolated sandbox, repair failures automatically, perform security and peer code reviews, and deliver an auditable Pull Request.

The core operational principle governing AgentForge is:

$$\text{Understand} \longrightarrow \text{Plan} \longrightarrow \text{Implement} \longrightarrow \text{Verify} \longrightarrow \text{Repair} \longrightarrow \text{Review} \longrightarrow \text{Ship}$$

---

## Current Project Status

> [!IMPORTANT]
> **Project Status: `TEMPORARILY PAUSED — JANUARY 2, 2027`**
>
> *"Built with intent. Paused with purpose."*
>
> AgentForge is a substantially developed autonomous AI software-engineering orchestration platform, **temporarily paused** due to personal commitments and other priorities. **This project is not abandoned**—the codebase, security hardening, encrypted recovery tooling, and documentation are intentionally preserved in a clean, recoverable checkpoint so development can resume cleanly in the coming months without losing progress.

### Honest Progress & Readiness Snapshot

- **Estimated Engineering Milestone Completion:** **`~85%`** *(approximate, subjective engineering completion estimate across architecture, implementation, security hardening, local operationalization, and CI; this is **not** a probability of project success)*.
- **Verified Code & CI Checkpoint:** Commit `64901dbb0cfcdfc8be68cdc92bdba618535c05b8` on `main` (preceding pause documentation updates).
- **Latest GitHub Actions CI:** **`9/9` jobs passed (`completed / success`)** at SHA `64901dbb0cfcdfc8be68cdc92bdba618535c05b8` ([CI Run `53189616095`](https://github.com/swikarb69/AgentForge/actions/runs/53189616095)).
- **Local Production-Mode Validation:** **`CONDITIONAL PASS`** — hardened local Compose runtime, TLS edge, two-layer Docker proxy, live Stage G execution (`exec-ca4a1ce52158`), and fresh schema-v5 encrypted backup + populated isolated restore all verified; conditional solely on local automation/monitoring polish (unregistered Task Scheduler job, detached offline USB copy, and inactive local Prometheus/Alertmanager).
- **Internet-Facing Production:** **`NOT READY / NOT VERIFIED`** — public domain/DNS, public CA TLS certificates, managed/HA external PostgreSQL and Keycloak 26.x, off-device encrypted backups, and external alerting remain unprovisioned.

### Major Implemented Capabilities

- **9-Stage Orchestration Pipeline (`backend/app/`):** Repository Intelligence (AST + symbol index), Issue Intelligence, Dependency/Risk Planning, Code Generation (Gemini HTTPX transport + OpenAI + Mock), Sandboxed Execution Verification, Automated Debugging & Repair loop, Security/Static/Architecture Code Review, Human Approval Vault, and Controlled Release.
- **Governance Web Application (`frontend/`):** React 19 + TypeScript SPA backed by same-origin BFF authentication (`HttpOnly`/`Secure` cookies, zero browser-held tokens).
- **Keycloak OIDC & Per-Repo ACLs:** Authorization Code + PKCE `S256`, CSRF/Origin validation (including anonymous logout Origin checks), explicit `user_repository_permissions`, and resource ownership enforcement (`resource_ownership`).
- **Hardened Execution Sandbox:** Dedicated `agentforge-execution-broker` mediated through a two-layer Docker API proxy (`agentforge-docker-proxy` + least-privilege `haproxy.cfg.template` backend) launching unprivileged `agentforge-sandbox:latest` (`UID 10001`, `--network none`, read-only rootfs, `CapDrop=ALL`, pinned `pytest 9.0.2` & `ruff 0.15.1`).
- **Durability & Encrypted DR:** SQLite WAL Migration v5 (`service_histories`, `workflows`), two-layer HTTP rate limiting (`IngressRateLimitMiddleware` / `ActorRateLimitMiddleware` + Nginx `limit_req_zone`), `LifecycleReconciler`, and `AES-256-GCM+PBKDF2-SHA256` encrypted backup/restore utilities (`scripts/live_docker_backup.py`, `scripts/dr_restore.py`, `scripts/install_backup_task.ps1`).

### Security & Governance Achievements

- **Non-Bypassable Safety Invariants:** `AUTO_MERGE_ALLOWED=false`, `HOST_EXECUTION_FALLBACK_ALLOWED=false`, `API_KEY_AUTH_ENABLED=false` (OIDC BFF primary), `RATE_LIMIT_ENABLED=true`, `RATE_LIMIT_FAIL_CLOSED=true`.
- **Approval & Audit Integrity:** `ArtifactBinding` SHA-256 digest binding, separation-of-duties (`requester != approver`), tamper-evident SHA-256 hash-chained `approval_audit_events`, and `/32` trusted Nginx ingress boundary.

### Verified Testing & Validation Baseline

- **Backend Test Suite (post-`64901db`, `AGENTFORGE_DISABLE_DOTENV=1`):** **`1,327 passed, 5 skipped`** (`0` failed) across unit, integration, and E2E suites; **`83.86%`** branch/statement coverage (`>= 80%` required). *(The 5 skips are gated live API-key / elevated symlink privilege checks.)*
- **Static & Security Checks:** **`0` issues** across Ruff lint (`255` files formatted), MyPy strict (`137` files), Bandit (`backend/app`), and GitHub Actions `pip-audit`.
- **Frontend & Edge Checks:** Prettier, TypeScript (`tsc -b`), ESLint, Vitest (`18` tests), production Vite build, Playwright E2E, `docker compose config`, Keycloak realm render, and `nginx -t` all passing in CI (`9/9`).
- **Live & DR Acceptance:** Live authenticated Stage G execution (`exec-ca4a1ce52158`, `exit_code = 0`, `1 passed in 0.02s`) and populated isolated Phase 5.4A DR restore (SQLite schema v5 + artifacts + workspaces + Keycloak PostgreSQL `87` tables) verified.

### Remaining Work Before Internet-Facing Production

1. **Local Operations Polish:** Register Windows daily encrypted backup task interactively (`scripts\install_backup_task.ps1`), sync offline USB backup copy (`G:`), enable local Prometheus/Alertmanager alert delivery (`AUD-03`), and reconcile older runbook references (`AUD-06`).
2. **External Production Provisioning:** Provision Linux host/VPS, public DNS, public ACME/CA TLS certificates, external HA PostgreSQL & Keycloak 26.x (`start`, not `start-dev`), off-host backup replication, and external uptime/alerting.
3. **Future Scale / Ops Enhancements (Optional):** PostgreSQL backend migration if multi-replica horizontal backend scaling is needed, plus HTTP/CLI wrappers for `LifecycleReconciler`.

---

## Resumption Checklist

When resuming development on AgentForge, complete these checks **before modifying code or restarting infrastructure**:

- [ ] **Read README & Phase Reports:** Review this `README.md` and the milestone reports in `docs/` (starting with `docs/phase_5_4c_github_ci_acceptance_report.md`, `docs/phase_5_4a_backup_recovery_reliability_report.md`, `docs/phase_5_2_sbx52_stage_g_acceptance_report.md`, and `docs/production_readiness_assessment.md`).
- [ ] **Verify Git & Remote Sync:** Run `git status`, `git fetch origin`, and confirm `main` matches `origin/main` and latest GitHub Actions CI is green.
- [ ] **Inspect Running Docker State (Read-Only First):** Run `docker ps -a`, `docker system df`, and `docker network ls` to inspect active containers and health without blindly restarting or pruning volumes/rollback images.
- [ ] **Verify Database Integrity & Schema:** Check live SQLite `PRAGMA integrity_check = ok`, `schema_migrations = 5`, and `identity_schema_migrations = 3` (never write directly to production DB without a backup).
- [ ] **Verify Encrypted Backups & Restore Procedures:** Confirm `F:\AgentForgeBackups` `.afbak` hashes, run `scripts/dr_restore.py --verify-only` against your key file, check offline `G:` backup freshness, and capture a fresh live backup before major changes.
- [ ] **Check TLS Certificate Expiry:** Verify local TLS leaf validity (`~365` days issued `2027-01-01`, expires `2028-01-01`) and renew/replace before expiry.
- [ ] **Verify Keycloak OIDC Configuration:** Confirm realm `agentforge`, client `agentforge-web`/`agentforge-api`, PKCE `S256`, HTTPS issuer, and BFF `HttpOnly`/`Secure` session behavior.
- [ ] **Verify Broker & Sandbox Security:** Confirm `agentforge-execution-broker`, two-layer `agentforge-docker-proxy` + `agentforge-docker-socket-backend`, and unprivileged `agentforge-sandbox:latest` isolation.
- [ ] **Verify `AUTO_MERGE_ALLOWED=false`:** Confirm automated PR/merge remains strictly disabled in `.env`, Compose, and runtime settings.
- [ ] **Verify `HOST_EXECUTION_FALLBACK_ALLOWED=false`:** Confirm host command execution fallback remains strictly disabled.
- [ ] **Confirm Monitoring & Backup Automation Status:** Check Prometheus/Alertmanager runbooks/configs and verify whether the Windows daily backup scheduled task is registered (`Get-ScheduledTask -TaskName "AgentForge*"`).
- [ ] **Re-Run Tests Before Changing Runtime Infrastructure:** Run isolated backend pytest (`AGENTFORGE_DISABLE_DOTENV=1 pytest ...`), Ruff, MyPy, Bandit, and `frontend/` checks (`npm test`, `npm run typecheck`, `npm run lint`) before building new images or altering containers.

---

## Why AgentForge?

Building reliable AI software engineering agents requires far more than wrapping an LLM in a loop. Monolithic code generation leads to regression bugs, bloated diffs, and security vulnerabilities.

AgentForge addresses these issues through:
1. **Repository Intelligence & RAG**: Context extraction via file tree analysis, AST parsing, and symbol indexing.
2. **Specialized Multi-Agent System**: 9 single-responsibility agents (Repo Analyst, Issue Analyst, Planner, Coder, Test Agent, Debugger, Security Agent, Code Reviewer, PR Agent).
3. **Sandboxed Code Execution**: Docker container isolation operating under strict CPU, memory, timeout, and network constraints.
4. **Automated Multi-Turn Repair Loop**: Test-driven failure analysis and patch refinement prior to human review.
5. **Deterministic Security Controls**: Hard limits against command injection, secret leakage, and path traversal.
6. **Human-in-the-Loop Control**: Configurable approval gates before committing or opening pull requests.

---

## End-to-End Operational Workflow

```mermaid
flowchart TD
    A["1. GitHub Issue Ingestion"] --> B["2. Issue Analysis"]
    B --> C["3. Repository Intelligence (Implemented Sprint 1)"]
    C --> D["4. Implementation Planning"]
    D --> E["5. Relevant Context Retrieval (RAG)"]
    E --> F["6. Code Generation"]
    F --> G["7. Sandboxed Execution"]
    G --> H["8. Automated Testing"]
    H -->|Tests Pass| J["10. Security Review"]
    H -->|Tests Fail| I["9. Automated Debugging & Repair"]
    I --> F
    J --> K["11. Peer Code Review"]
    K --> L["12. Human Approval Checkpoint"]
    L -->|Approved| M["13. Git Commit & Pull Request"]
```

---

## Technology Stack

- **Backend**: Python 3.13+, FastAPI, Uvicorn, Pydantic v2, SQLite
- **Frontend**: React 19, TypeScript, Vite, Tailwind CSS v4, TanStack Query, React Router
- **Testing**: Pytest, Vitest, React Testing Library, MSW, Playwright
- **Code Quality & Security**: Ruff, MyPy, Bandit, ESLint, Prettier, pip-audit
- **Identity & Containerization**: Keycloak OIDC (PKCE S256 + HttpOnly BFF), Docker, Docker Compose, Nginx

---

## Repository Structure

```text
AgentForge/
├── backend/
│   └── app/
│       ├── __init__.py
│       ├── main.py                    # FastAPI entrypoint
│       ├── api/
│       │   ├── dependencies.py        # Auth actor & repo ACL route dependencies
│       │   └── routes/
│       │       ├── approval.py        # Human approval, readiness & release APIs
│       │       ├── auth.py            # Keycloak OIDC BFF, identity link & ACL APIs
│       │       ├── dashboard.py       # Dashboard summary telemetry APIs
│       │       ├── debugging.py       # Debugging & Automatic Repair APIs
│       │       ├── execution.py       # Sandboxed Execution APIs
│       │       ├── generation.py      # Code Generation APIs
│       │       ├── issues.py          # Issue Intelligence APIs
│       │       ├── planning.py        # Planning Engine APIs
│       │       ├── repositories.py    # Repository Analysis & Search APIs
│       │       ├── review.py          # Code Review APIs
│       │       └── workflows.py       # Central Orchestration APIs
│       ├── approval/                  # Vault, governance store, OIDC, BFF & release
│       ├── core/
│       │   ├── config.py              # Pydantic Settings & *_FILE secret loader
│       │   ├── db_maintenance.py      # Online SQLite backup & atomic restore
│       │   ├── lifecycle_reconciler.py # Reference-checked orphan & workspace reaper
│       │   ├── logging_config.py      # Secret-redacting JSON/text logging
│       │   ├── rate_limit.py          # SQLite WAL rate-limiting middleware
│       │   ├── service_history.py     # Migration v5 durable service history store
│       │   └── telemetry.py           # Readiness, metrics & correlation IDs
│       ├── debugging/
│       │   ├── classifier.py          # Failure classification engine
│       │   ├── evidence_collector.py  # Failure evidence & stack trace attribution
│       │   ├── models.py              # Debugging & repair state schemas
│       │   ├── repair_controller.py   # State machine orchestration & loop detection
│       │   ├── repair_engine.py       # Bounded code repair generation
│       │   ├── repair_evaluator.py    # Sandbox evaluation & regression checker
│       │   ├── repair_strategy.py     # Strategy selection & risk assessment
│       │   ├── root_cause.py          # Diagnostic root cause analyzer
│       │   └── service.py             # Debugging session management service
│       ├── execution/
│       │   ├── applier.py             # Safe patch applier
│       │   ├── broker.py              # Isolated HTTP sandbox execution broker
│       │   ├── docker_runner.py       # Hardened CLI & Broker Docker runners
│       │   ├── gatekeeper.py          # Container & payload validation rules
│       │   ├── models.py              # Execution & verification schemas
│       │   ├── parser.py              # Test output parser
│       │   ├── service.py             # Verification engine service
│       │   └── workspace.py           # Ephemeral workspace manager
│       ├── generation/
│       │   ├── generator.py           # Structured code generator
│       │   ├── models.py              # Generation schemas
│       │   ├── patch.py               # Unified diff & atomic artifact builder
│       │   ├── prompts.py             # Prompt templates
│       │   ├── provider.py            # Mock, OpenAI & Gemini LLM providers
│       │   ├── service.py             # Generation service & durable history
│       │   └── validator.py           # AST patch validator
│       ├── review/                    # Deterministic static/security/arch review
│       ├── indexing/
│       │   ├── chunker.py             # Structural code chunker
│       │   └── index.py               # In-memory repository index & search
│       ├── issue/
│       │   ├── builder.py             # IssueContext builder
│       │   ├── matcher.py             # Repository-aware issue matcher
│       │   ├── models.py              # Issue intelligence schemas
│       │   ├── parser.py              # Issue & requirement parser
│       │   └── references.py          # Symbol & entity extractor
│       ├── parsing/
│       │   ├── python_parser.py       # Python AST parser
│       │   └── symbols.py             # AST node helpers
│       ├── planning/
│       │   ├── analyzer.py            # Impact analyzer
│       │   ├── generator.py           # Implementation task generator
│       │   ├── graph.py               # Dependency graph & cycle detector
│       │   ├── models.py              # Planning schemas
│       │   ├── risk.py                # Risk & assumption analyzer
│       │   ├── service.py             # Planning service
│       │   └── validator.py           # Plan validator
│       ├── orchestration/
│       │   ├── adapters.py            # Stage adapters for Sprints 1–8
│       │   ├── context.py             # Validated context & artifact references
│       │   ├── event_bus.py           # Asynchronous pub/sub event bus
│       │   ├── events.py              # Telemetry events & secret sanitization
│       │   ├── executor.py            # Sequential DAG execution engine
│       │   ├── models.py              # Workflow domain models
│       │   ├── recovery.py            # Recovery manager & integrity verification
│       │   ├── service.py             # Orchestration service facade
│       │   ├── stage_registry.py      # Topological stage registry
│       │   ├── states.py              # Workflow & stage status enumerations
│       │   ├── storage.py             # WorkflowStore & concurrency locking
│       │   └── transitions.py         # State machine transition rules
│       └── repository/
│           ├── analyzer.py            # High-level RepositoryAnalyzer pipeline
│           ├── filters.py             # Path validation & ignore rules
│           ├── metadata.py            # Language detection & test classifier
│           ├── models.py              # Pydantic data schemas
│           └── scanner.py             # Recursive filesystem scanner
│
├── agentforge-fixtures/
│   └── sample-project/                # Fixture repository for integration testing
│
├── deploy/
│   ├── keycloak/                      # Base realm & client definition
│   ├── nginx/                         # Plain HTTP dev & production TLS reverse-proxy configs
│   └── secrets/                       # Production *_FILE secret mount examples (no secrets)
│
├── scripts/                           # Operator backup, restore & realm render utilities
├── frontend/
│   ├── src/                           # React 19 + TypeScript BFF Governance SPA
│   ├── e2e/                           # Playwright end-to-end verification tests
│   ├── Dockerfile                     # Non-root multi-stage frontend image
│   └── package.json                   # Frontend build, lint & test dependencies
│
├── sandbox/
│   ├── Dockerfile                    # Isolated sandbox container baseline
│   └── policies/
│       └── security_policy.json       # Baseline security limits & policy schema
│
├── tests/
│   ├── unit/                          # Unit, security & lifecycle chaos suites
│   ├── integration/                   # Pipeline, broker & isolation suites
│   └── e2e/                           # Complete FastAPI workflow acceptance suite
│
├── docs/                              # Architecture, audit & operations runbooks
│   ├── production_deployment_runbook.md
│   ├── database_operations_runbook.md
│   ├── artifact_workspace_lifecycle_runbook.md
│   ├── security_operations_runbook.md
│   ├── monitoring_and_maintenance_runbook.md
│   └── ...
│
├── .github/
│   └── workflows/
│       └── ci.yml                    # GitHub Actions CI pipeline
│
├── .env.example                      # Environment variables template
├── .gitignore                        # Git exclusion rules
├── CHANGELOG.md                      # Release notes
├── CONTRIBUTING.md                   # Contribution guidelines
├── LICENSE                           # MIT License
├── README.md                         # Documentation
├── docker-compose.yml                # Local backend Compose
├── docker-compose.frontend.yml       # Local frontend overlay
├── docker-compose.keycloak.yml       # Local Keycloak dev overlay (`start-dev` only)
├── docker-compose.prod.yml           # Hardened production Compose stack
└── pyproject.toml                    # Build & tool configuration
```

---

## Quick Start & Usage

### 1. Setup Local Environment
```bash
# Clone repository
git clone https://github.com/swikarb69/AgentForge.git
cd AgentForge

# Create and activate virtual environment
python -m venv .venv
# Windows:
.venv\Scripts\activate
# Linux/macOS:
source .venv/bin/activate

# Install dependencies
pip install -e ".[dev]"
```

### 2. Run FastAPI Application + React Frontend (Same-Origin BFF)
```bash
# Terminal 1: FastAPI backend (127.0.0.1:8000)
uvicorn backend.app.main:app --reload --port 8000

# Terminal 2: React governance frontend (127.0.0.1:3000, proxies /api -> 8000)
cd frontend
npm install
npm run dev
```
Or run both locally in development via Docker Compose (`docker-compose.yml` + `docker-compose.frontend.yml` — development only; use [`docs/production_deployment_runbook.md`](docs/production_deployment_runbook.md) and `docker-compose.prod.yml` for production):
```bash
docker compose -f docker-compose.yml -f docker-compose.frontend.yml up -d
```

## Non-Negotiable Security Boundaries & Known Limitations

- **Enforced Security Invariants:** `AUTO_MERGE_ALLOWED=false`, `HOST_EXECUTION_FALLBACK_ALLOWED=false`, mandatory human approval (`ArtifactBinding` SHA-256 + separation of duties), mandatory execution broker bearer auth + `docker-socket-proxy`, explicit per-repository ACLs (`user_repository_permissions` — Keycloak `administrator` never bypasses repo ACLs), OIDC Authorization Code + PKCE `S256` with server-side `HttpOnly`/`Secure` BFF sessions and CSRF protection (zero browser-held tokens), and two-layer HTTP rate limiting.
- **Known Architectural & Operational Limitations:**
  - Single-node SQLite WAL persistence (`STORAGE_BACKEND=sqlite`) — multi-replica horizontal backend scaling is **not** supported until PostgreSQL migration.
  - External production host, DNS, CA TLS, external Keycloak 26.x, off-host encrypted backup automation, and external monitoring/alerting require operator provisioning before live cutover (tracked in [docs/production_readiness_assessment.md](docs/production_readiness_assessment.md)).
  - `LifecycleReconciler` (`backend/app/core/lifecycle_reconciler.py`) is currently a Python API with 20 chaos tests; no HTTP admin route or standalone CLI wrapper exists yet.

## Documentation Navigation

| Area | Document |
|---|---|
| **Production Deployment** | [docs/production_deployment_runbook.md](docs/production_deployment_runbook.md) |
| **Database, Migrations & Backups** | [docs/database_operations_runbook.md](docs/database_operations_runbook.md) |
| **Artifacts & Workspaces Lifecycle** | [docs/artifact_workspace_lifecycle_runbook.md](docs/artifact_workspace_lifecycle_runbook.md) |
| **Security Incident Response** | [docs/security_operations_runbook.md](docs/security_operations_runbook.md) |
| **Monitoring & Maintenance** | [docs/monitoring_and_maintenance_runbook.md](docs/monitoring_and_maintenance_runbook.md) |
| **External Infra Blueprint & DR** | [docs/production_infrastructure_blueprint.md](docs/production_infrastructure_blueprint.md), [docs/production_backup_and_disaster_recovery.md](docs/production_backup_and_disaster_recovery.md) |
| **Keycloak OIDC & Identity** | [docs/keycloak-authentication.md](docs/keycloak-authentication.md) |
| **Security Architecture** | [docs/security.md](docs/security.md) |
| **Cutover Checklist (28 Steps)** | [docs/production-cutover-checklist.md](docs/production-cutover-checklist.md), [docs/phase_5_17b_0_deployment_sequence.md](docs/phase_5_17b_0_deployment_sequence.md) |
| **Readiness & Audit Trail** | [docs/production_readiness_assessment.md](docs/production_readiness_assessment.md), [docs/phase_5_14_persistence_audit.md](docs/phase_5_14_persistence_audit.md), [docs/phase_5_1_final_production_preparation_report.md](docs/phase_5_1_final_production_preparation_report.md), [docs/phase_5_2_sbx52_stage_g_acceptance_report.md](docs/phase_5_2_sbx52_stage_g_acceptance_report.md), [docs/phase_5_4a_backup_recovery_reliability_report.md](docs/phase_5_4a_backup_recovery_reliability_report.md), [docs/phase_5_4c_github_ci_acceptance_report.md](docs/phase_5_4c_github_ci_acceptance_report.md), [docs/phase_5_19_3_phase3_auth_e2e_report.md](docs/phase_5_19_3_phase3_auth_e2e_report.md), [docs/phase_5_19_3_phase4_1_socket_proxy_security_report.md](docs/phase_5_19_3_phase4_1_socket_proxy_security_report.md), [docs/phase_5_19_3_phase4_broker_sandbox_report.md](docs/phase_5_19_3_phase4_broker_sandbox_report.md), [docs/phase_5_15_documentation_audit.md](docs/phase_5_15_documentation_audit.md), [docs/phase_5_16_production_readiness_matrix.md](docs/phase_5_16_production_readiness_matrix.md), [docs/phase_5_17a_offline_rehearsal_report.md](docs/phase_5_17a_offline_rehearsal_report.md), [docs/phase_5_17a_1_final_report.md](docs/phase_5_17a_1_final_report.md), [docs/phase_5_17a_2_final_report.md](docs/phase_5_17a_2_final_report.md), [docs/phase_5_17b_0_final_report.md](docs/phase_5_17b_0_final_report.md), [docs/phase_5_17b_1_final_report.md](docs/phase_5_17b_1_final_report.md), [docs/phase_5_17b_2_master_production_readiness_report.md](docs/phase_5_17b_2_master_production_readiness_report.md), [docs/phase_5_18_provider_comparison.md](docs/phase_5_18_provider_comparison.md), [docs/phase_5_19_final_report.md](docs/phase_5_19_final_report.md), [docs/phase_5_19_1_final_report.md](docs/phase_5_19_1_final_report.md), [docs/phase_5_19_2_backup_readiness_report.md](docs/phase_5_19_2_backup_readiness_report.md), [docs/phase_5_19_3_cutover_addendum.md](docs/phase_5_19_3_cutover_addendum.md) |

Endpoints:
- Health Check: `http://localhost:8000/api/v1/health`
- Version Info: `http://localhost:8000/api/v1/version`
- Analyze Repository: `POST http://localhost:8000/api/v1/repositories/analyze`
- Search Repository: `POST http://localhost:8000/api/v1/repositories/search`
- Analyze Issue: `POST http://localhost:8000/api/v1/issues/analyze`
- Issue Context: `POST http://localhost:8000/api/v1/issues/context`
- Create Plan: `POST http://localhost:8000/api/v1/planning/create`
- Validate Plan: `POST http://localhost:8000/api/v1/planning/validate`
- Generate Code & Patch: `POST http://localhost:8000/api/v1/generation/create`
- Get Generation: `GET http://localhost:8000/api/v1/generation/{generation_id}`
- Get Unified Patch: `GET http://localhost:8000/api/v1/generation/{generation_id}/patch`
- Run Sandboxed Execution: `POST http://localhost:8000/api/v1/execution/create`
- List Verification Reports: `GET http://localhost:8000/api/v1/execution/reports`
- Get Verification Report: `GET http://localhost:8000/api/v1/execution/reports/{execution_id}`
- Trigger Automated Repair: `POST http://localhost:8000/api/v1/debugging/repair`
- List Repair Sessions: `GET http://localhost:8000/api/v1/debugging/repairs`
- Get Repair Status: `GET http://localhost:8000/api/v1/debugging/repair/{repair_id}`
- Get Repair Iteration History: `GET http://localhost:8000/api/v1/debugging/repair/{repair_id}/history`
- Create Approval Request: `POST http://localhost:8000/api/v1/approval/requests`
- List Approval Requests: `GET http://localhost:8000/api/v1/approval/requests`
- Get Approval Request: `GET http://localhost:8000/api/v1/approval/requests/{id}`
- Submit Human Decision: `POST http://localhost:8000/api/v1/approval/requests/{id}/decide`
- Revoke Approval: `POST http://localhost:8000/api/v1/approval/requests/{id}/revoke`
- Evaluate Release Readiness: `GET http://localhost:8000/api/v1/approval/requests/{id}/readiness`
- Execute Controlled Release: `POST http://localhost:8000/api/v1/approval/requests/{id}/release`
- Verify Audit Hash Chain: `GET http://localhost:8000/api/v1/approval/requests/{id}/audit/verify`
- List Releases: `GET http://localhost:8000/api/v1/approval/releases`
- OpenAPI Docs: `http://localhost:8000/docs`

---

## Testing & Quality Verification

Run the full local quality and verification suite:

```bash
# Run Ruff Linters & Formatters
ruff check .
ruff format --check .

# Run MyPy Static Type Check
mypy backend/app

# Run Bandit Security Scanner
bandit -r backend/app

# Run Unit & Integration Tests with Coverage
pytest --cov=backend/app --cov-report=term-missing

# Frontend Verification (in frontend/)
npm run typecheck
npm run lint
npm test
npm run build
npm run test:e2e
```

---

## Delivery History & Roadmap

- **Sprints 0–8:** Repository Intelligence, Issue Intelligence, Planning, Code Generation, Sandbox Execution, Automated Debugging & Repair, Security & Code Review, Human Approval & Controlled Release.
- **Sprint 9–10 (`v0.11.0`):** End-to-end 9-stage orchestration, FastAPI hardening, React Governance SPA (`frontend/`), and E2E acceptance suite.
- **Post-Sprint 10 Production Hardening & Pause Checkpoint (Phases 5.1–5.5):** Keycloak OIDC/BFF authentication (`ca38160`), hardened TLS edge (`docker-compose.prod.yml`) & CI pipeline (`93b3fdf`), SQLite-backed HTTP rate limiting & exact `/32` proxy trust (`a4086ac`), Migration v5 durable service histories & `LifecycleReconciler` (`882575d`), zero-cost local DR automation + Stage G sandbox/live acceptance (`a67e581`), populated isolated DR restore (`70ed521`), `9/9` CI green sync (`64901db`), and **temporary pause & preservation checkpoint (2027-01-02)**.

For historical sprint notes, see [docs/roadmap.md](docs/roadmap.md).

---

## License

AgentForge is released under the **MIT License**. See [LICENSE](LICENSE) for details.

Copyright (c) 2026 **Swikar Bhattarai**

---

## Author

**Swikar Bhattarai**  
Repository: [https://github.com/swikarb69/AgentForge.git](https://github.com/swikarb69/AgentForge.git)
