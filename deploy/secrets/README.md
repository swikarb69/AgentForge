# AgentForge — Production Secret Management & `*_FILE` Mount Guide

**Status Legend:** `*_FILE` Secret Loading = **Implemented / Unit-Validated / Rehearsed in Isolated Staging** | Production Host Secrets = **Pending Operator Provisioning**

---

> [!CAUTION]
> Never store real secret files inside this repository (`deploy/secrets/` is for documentation and non-secret examples ONLY). Keep actual production secrets in an external root/service-owned host directory (e.g., `/etc/agentforge/secrets/`) or an external KMS/Vault secrets agent.

---

## 1. Authoritative Secret Inventory (Grounded in `backend/app/core/config.py` & `broker.py`)

| Variable | Supports `*_FILE` | Purpose | Consuming Service(s) | Required Mode / Permissions | May Expose to Other Containers? | Rotation Procedure |
|---|---|---|---|---|---|---|
| `GEMINI_API_KEY` | `GEMINI_API_KEY_FILE` (`Settings`) | Google Gemini AI code generation/repair (`SecretStr`) | **`agentforge` ONLY** | Host `0440` (root:10001) or `0400` (UID 10001) -> `:ro` | **NO** — Never mount into `frontend`, `tls-proxy`, `execution-broker`, `docker-proxy`, or sandbox | Generate new Google AI Studio/GCP key, update `/etc/agentforge/secrets/gemini_api_key`, recreate `agentforge`, revoke old key |
| `OIDC_WEB_CLIENT_SECRET` | `OIDC_WEB_CLIENT_SECRET_FILE` (`Settings`) | Confidential BFF client auth (`agentforge-web`) against Keycloak `/token` | **`agentforge` ONLY** (must match Keycloak external client) | Host `0440` -> `:ro` (mandatory non-empty when `OIDC_ENABLED=true` & `BFF_SESSION_ENABLED=true` in prod) | **NO** — Never expose to browser, `frontend`, `execution-broker`, or sandbox | Regenerate client secret in Keycloak Admin, update file on disk, recreate `agentforge` |
| `EXECUTION_BROKER_AUTH_TOKEN` | `EXECUTION_BROKER_AUTH_TOKEN_FILE` (`Settings` + `broker.py`) | Shared bearer auth between `agentforge` (`BrokerDockerClient`) and `execution-broker` (`verify_broker_auth`) | **`agentforge` & `execution-broker` ONLY** | Distinct `>=32`-byte random token (`0440` -> `:ro`); startup fails closed if empty | **NO** — Never expose to `frontend`, `tls-proxy`, `docker-proxy`, or sandbox containers | Generate new random token, update secret file, recreate `execution-broker` and `agentforge` together |
| `GITHUB_TOKEN` | `GITHUB_TOKEN_FILE` (`Settings`) | Fine-grained PAT (`Contents: RW`, `Pull requests: RW`, `Metadata: R`) for release PR creation | **`agentforge` ONLY** | Scoped PAT, `0440` -> `:ro` (omit/unset for mock/dry-run-only staging) | **NO** — Never expose to `frontend`, `execution-broker`, `docker-proxy`, or sandbox | Issue replacement PAT on GitHub, update secret file, recreate `agentforge`, revoke old token |
| `SECRET_KEY` | `SECRET_KEY_FILE` (`Settings`) | Optional general application cryptographic key | **`agentforge` ONLY** | Optional; if configured use `>=32` random bytes `0440` -> `:ro` | **NO** | Replace file and recreate `agentforge` |
| `API_KEY` | `API_KEY_FILE` (`Settings`) | Legacy static service `X-API-Key` | **`agentforge` ONLY** | Unused/rejected when `OIDC_ENABLED=true` and `API_KEY_AUTH_ENABLED=false` (recommended) | **NO** | Keep `API_KEY_AUTH_ENABLED=false` under OIDC |
| `OPENAI_API_KEY` | `OPENAI_API_KEY_FILE` (`Settings`) | Alternative AI provider key (only if `AI_PROVIDER=openai`) | **`agentforge` ONLY** | Not needed when `AI_PROVIDER=gemini` | **NO** | Same as `GEMINI_API_KEY` |
| `KC_DB_USER` / `KC_DB_PASSWORD` | Managed by external Postgres/Keycloak stack | Keycloak backing PostgreSQL credentials | **External Keycloak & Keycloak Postgres ONLY** | External secrets/env outside `agentforge` | **NO** — Never enter `agentforge`, `frontend`, or `execution-broker` | Rotate in external Postgres + Keycloak env together |
| `KEYCLOAK_ADMIN` / `KEYCLOAK_ADMIN_PASSWORD` | Managed externally (bootstrap only) | External Keycloak initial console admin | **External Keycloak ONLY** | Disable/rotate bootstrap account post-init; enable TOTP | **NO** | Rotate via Keycloak Admin Console |
| AgentForge App DB Password | *N/A currently* | Currently `STORAGE_BACKEND=sqlite` (file ACL `0600`) | `agentforge` volume | PostgreSQL credentials will be required before future multi-replica Postgres sprint | *N/A* | Enforced when PostgreSQL backend is added |

---

## 2. Production Host Secret Directory Layout (Outside Git)

Create `/etc/agentforge/secrets/` on the Linux host cleanly:

```text
/etc/agentforge/secrets/              (mode 0750, owner root:10001)
  ├── broker_auth_token               (mode 0440, owner root:10001 — shared ONLY with agentforge & execution-broker)
  ├── oidc_web_secret                 (mode 0440, owner root:10001 — mounted ONLY into agentforge)
  ├── gemini_api_key                  (mode 0440, owner root:10001 — mounted ONLY into agentforge)
  └── github_token                    (mode 0440, owner root:10001 — mounted ONLY into agentforge, if live PR release enabled)
```

Create high-entropy secrets directly on the server (never type or paste real secrets into chat logs or Git):
```bash
sudo install -d -m 0750 -o root -g 10001 /etc/agentforge/secrets
openssl rand -hex 32 | sudo tee /etc/agentforge/secrets/broker_auth_token >/dev/null
sudo chmod 0440 /etc/agentforge/secrets/broker_auth_token
sudo chown root:10001 /etc/agentforge/secrets/broker_auth_token
```
Notice `_read_secret_file()` (`backend/app/core/config.py:11-21`, invoked by `Settings._load_secret_files()`) strips trailing newlines, verifies regular files (not directories), and raises `ValueError` on missing or blank secret files.

---

## 3. Read-Only Compose Override (`docker-compose.secrets.example.yml`)

Use [`docker-compose.secrets.example.yml`](docker-compose.secrets.example.yml) as an additive Compose overlay alongside `docker-compose.prod.yml` (the optional `GITHUB_TOKEN_FILE` / `github_token` lines are commented out by default so operators deferring live GitHub PR creation do not accidentally bind-mount an empty directory):

```bash
export AGENTFORGE_SECRETS_DIR=/etc/agentforge/secrets
docker compose -f docker-compose.prod.yml -f deploy/secrets/docker-compose.secrets.example.yml config -q
```

This keeps secrets completely out of image layers, build args (`ARG`/`ENV`), browser bundles (`frontend/dist`), Nginx (`tls-proxy`), `docker-proxy`, and ephemeral `agentforge-sandbox` containers.
