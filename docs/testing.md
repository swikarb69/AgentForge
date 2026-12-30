# AgentForge Testing & Quality Strategy

This document describes the testing architecture, test organization, coverage requirements, quality tooling, and verification protocols for **AgentForge**.

---

## 1. Testing Philosophy

Testing in AgentForge is a first-class engineering requirement, not an afterthought. Autonomous AI software agents must be subjected to rigorous, deterministic verification before generated code is allowed to enter production codebases.

Every component within AgentForge must be testable without relying on external non-deterministic services. Unit tests utilize mocks/fakes for external LLM API and GitHub API calls.

---

## 2. Test Suite Organization

```text
tests/
├── unit/                          # Unit, security, OIDC, rate-limit, persistence & lifecycle chaos tests
│   ├── test_health.py
│   ├── test_config.py
│   ├── test_security_hardening.py
│   ├── test_rate_limiting.py
│   ├── test_phase5_14_workflow_recovery_persistence.py
│   ├── test_phase5_14_service_histories.py
│   ├── test_phase5_14_lifecycle_chaos.py
│   └── ...
│
├── integration/                   # Pipeline, broker, API & Docker isolation integration tests
│   ├── test_app_init.py
│   ├── test_docker_runtime_isolation.py
│   ├── test_compose_broker_runtime.py
│   └── ...
│
└── e2e/                           # Complete backend API & workflow end-to-end acceptance suite
    └── test_agentforge_e2e.py

frontend/e2e/                      # Playwright Chromium governance UI & real-backend BFF specs
```

---

## 3. Mandatory Quality Tooling

1. **Pytest (`pytest`)**: Test runner and assertion framework.
2. **Pytest Coverage (`pytest-cov`)**: Code coverage tracking (Sprint 0 baseline threshold: $\ge 80\%$).
3. **Ruff (`ruff check .`, `ruff format --check .`)**: Ultra-fast linting and code formatting check.
4. **MyPy (`mypy backend/app`)**: Static type checking enforcing Python 3.13 strict type safety.
5. **Bandit (`bandit -r backend/app`)**: Static security analysis identifying security vulnerabilities.

---

## 4. The Three-Round Verification Protocol

Prior to pushing any major milestone or sprint code to GitHub, developers and agents MUST complete **Three Verification Passes**:

```text
┌──────────────────────────────────────────────────────────┐
│        Verification Pass 1: Static & Automated           │
│  (Ruff Lint + Format + MyPy + Bandit + Pytest + Cov)     │
└────────────────────────────┬─────────────────────────────┘
                             │ PASS
                             ▼
┌──────────────────────────────────────────────────────────┐
│        Verification Pass 2: Functional & Runtime         │
│  (Uvicorn ASGI test execution + Endpoint Verification)   │
└────────────────────────────┬─────────────────────────────┘
                             │ PASS
                             ▼
┌──────────────────────────────────────────────────────────┐
│     Verification Pass 3: Clean Environment Checkout      │
│  (Fresh virtualenv setup + Full test re-execution)       │
└──────────────────────────────────────────────────────────┘
```

---

## 5. Running Tests & Quality Checks Locally

```bash
# Run full non-Docker mock-mode backend suite
AI_PROVIDER=mock GENERATION_PROVIDER=mock AGENTFORGE_LIVE_INTEGRATION_TESTS=false pytest -q

# Run static quality and security checks
ruff check .
ruff format --check .
mypy backend/app
bandit -r backend/app -q

# Run frontend unit/lint/build and Playwright E2E (inside frontend/)
npm run format:check
npm run typecheck
npm run lint
npm test
npm run build
npx playwright test --reporter=list
```
