# AgentForge Deployment & Local Setup Guide

This document provides setup, configuration, containerization, and local deployment instructions for **AgentForge**.

---

## 1. System Requirements

- **Python**: Python 3.13 or higher
- **Docker**: Docker Engine 24.0+ / Docker Desktop (required for future sandbox container execution)
- **Git**: Git 2.40+
- **OS**: Linux, macOS, or Windows 11 (PowerShell / WSL2)

---

## 2. Local Environment Setup

1. **Clone Repository**:
   ```bash
   git clone https://github.com/swikarb69/AgentForge.git
   cd AgentForge
   ```

2. **Create Virtual Environment**:
   ```bash
   python -m venv .venv
   # Windows (PowerShell):
   .venv\Scripts\Activate.ps1
   # Linux / macOS:
   source .venv/bin/activate
   ```

3. **Install Dependencies**:
   ```bash
   pip install --upgrade pip
   pip install -e ".[dev]"
   ```

4. **Environment Configuration**:
   Copy `.env.example` to `.env`:
   ```bash
   cp .env.example .env
   ```

5. **Start Application Locally**:
   ```bash
   uvicorn backend.app.main:app --reload --port 8000
   ```
   Access API documentation at `http://localhost:8000/docs`.

---

## 3. Containerized Deployment (Docker & Docker Compose)

AgentForge backend services can be built and deployed locally via Docker Compose.

1. **Build Container Image**:
   ```bash
   docker compose build
   ```

2. **Run Backend Service**:
   ```bash
   docker compose up -d
   ```

3. **Verify Service Health**:
   ```bash
   curl http://localhost:8000/api/v1/health
   # Expected response: {"status":"healthy"}
   ```

4. **Stop Container Services**:
   ```bash
   docker compose down
   ```

---

## 4. Full-Stack Frontend Reverse-Proxy Deployment

For running the React SPA together with the FastAPI BFF on a single origin (`http://localhost:3000`):

### Local Development (FastAPI + Vite Dev Proxy)
```bash
# Terminal 1: FastAPI backend on 127.0.0.1:8000
uvicorn backend.app.main:app --reload --port 8000

# Terminal 2: Frontend dev server on 127.0.0.1:3000 (proxies /api/* -> 127.0.0.1:8000)
cd frontend
npm install
npm run dev
```

When testing Keycloak OIDC locally with the Vite proxy, configure `APP_PUBLIC_BASE_URL=http://localhost:3000` so the OIDC callback returns to `http://localhost:3000/api/v1/auth/callback` (matching `deploy/keycloak/agentforge-realm.json`).

### Containerized Production-Style Reverse Proxy
`docker-compose.frontend.yml` serves the compiled static SPA via `nginxinc/nginx-unprivileged` and proxies `/api/*` using `deploy/nginx/agentforge.conf`:

```bash
docker compose -f docker-compose.yml -f docker-compose.frontend.yml up -d
```

Terminate HTTPS/TLS upstream in front of Nginx and enable HSTS (`Strict-Transport-Security`) when exposing publicly. Never use `docker compose down -v` in production or against live volumes.

---

## 5. Hardened Production Stack (`docker-compose.prod.yml`)

For production deployments with OIDC SSO, TLS termination (`deploy/nginx/agentforge-tls.conf.template`), HTTP rate limiting, internal-only backend/frontend networking, read-only root filesystems, dropped Linux capabilities, and pinned upstream digests, follow [production_deployment_runbook.md](production_deployment_runbook.md) and [production-cutover-checklist.md](production-cutover-checklist.md).

Bare `docker compose -f docker-compose.prod.yml up -d` is **not** sufficient on its own: startup fails closed unless required configuration (`OIDC_ISSUER_URL`, `APP_PUBLIC_BASE_URL`, `CORS_ORIGINS`, `TLS_CERT_PATH`, `TLS_KEY_PATH`), read-only `*_FILE` secrets ([`deploy/secrets/docker-compose.secrets.example.yml`](../deploy/secrets/docker-compose.secrets.example.yml)), external Keycloak `26.x` realm rendering (`scripts/render_keycloak_realm.py`), and `agentforge-sandbox:latest` (`sandbox/Dockerfile`) are provisioned first:

```bash
docker build -f sandbox/Dockerfile -t agentforge-sandbox:latest -t agentforge-sandbox:0.11.0 .
docker compose -f docker-compose.prod.yml build
docker compose -f docker-compose.prod.yml -f /etc/agentforge/docker-compose.secrets.yml config -q
docker compose -f docker-compose.prod.yml -f /etc/agentforge/docker-compose.secrets.yml up -d
```

See also [database_operations_runbook.md](database_operations_runbook.md), [artifact_workspace_lifecycle_runbook.md](artifact_workspace_lifecycle_runbook.md), [security_operations_runbook.md](security_operations_runbook.md), and [monitoring_and_maintenance_runbook.md](monitoring_and_maintenance_runbook.md).
