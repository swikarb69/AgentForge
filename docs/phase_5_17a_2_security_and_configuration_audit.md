# Phase 5.17A.2 — Security & Configuration Audit

- **Repository:** `D:\00. GITHUB\AgentForge`
- **Audited Commit Baseline:** `main` at `50dc586ee3f43a3e8eb9b03e970c7dff5a2b88e7`
- **Scope:** Independent audit and remediation of `AGENTFORGE_DISABLE_DOTENV`, Settings precedence, `*_FILE` secret loading, subprocess inheritance, production configuration compatibility, and security invariants.

---

## 1. Audit of `AGENTFORGE_DISABLE_DOTENV` ([`config.py`](../backend/app/core/config.py))

### Verification Findings
- **Trust Boundary:** `AGENTFORGE_DISABLE_DOTENV` is read strictly from process OS environment (`os.environ`) inside `_is_dotenv_disabled()`, never from HTTP headers, request parameters, browser state, or target repository files.
- **Finding Remediated (Invalid Values Fails Closed):** Phase 5.17A.1 previously matched only `("1", "true", "yes")` and silently fell back to loading `.env` on misspelled tokens (e.g., `"tru"` or `"maybe"`). [`_is_dotenv_disabled()`](../backend/app/core/config.py) now enforces exact boolean semantics:
  - **Loads `.env` (False):** variable absent, `""`, `"0"`, `"false"`, `"no"`, `"off"` (case-insensitive, stripped).
  - **Disables `.env` (True):** `"1"`, `"true"`, `"yes"`, `"on"` (case-insensitive, stripped).
  - **Fails Closed:** Any unrecognized non-empty value raises `ValueError` immediately on `Settings()` instantiation.
- **Precedence & Subprocess Inheritance:**
  - Explicit `Settings(_env_file=...)` arguments still override `AGENTFORGE_DISABLE_DOTENV` cleanly.
  - Process environment variables (`os.environ`) override defaults when `.env` is disabled (`test_dotenv_disable_and_forbidden_db_guard`).
  - Child Python subprocesses spawned via `subprocess.run(..., env=os.environ.copy())` inherit `AGENTFORGE_DISABLE_DOTENV=1` automatically without reading cwd `.env`.

---

## 2. Production Configuration & Security Invariant Verification

| Control | Verified Behavior |
|---|---|
| **`AUTO_MERGE_ALLOWED` & `HOST_EXECUTION_FALLBACK_ALLOWED`** | Hard-enforced `False` (`config.py`, `validate_configuration()`, `docker-compose.prod.yml`). |
| **`*_FILE` Secret Loaders** | `_load_secret_files()` validates existence, regular-file type, and non-empty values for all `7` secret pairs; `get_redacted_summary()` emits `"[CONFIGURED]"`. |
| **Production OIDC & Auth** | `ENVIRONMENT=production` enforces `OIDC_ENABLED=true` or explicit `API_KEY_AUTH_ENABLED=true`, blocks HTTP issuers (`OIDC_ALLOW_INSECURE_HTTP=false`), blocks symmetric/none JWT algorithms, requires `BFF_COOKIE_SECURE=true`, rejects static `X-API-Key` fallback in OIDC prod when `API_KEY_AUTH_ENABLED=false`, and preserves PKCE `S256`, CSRF + `Origin`, `HttpOnly` BFF cookies, and `(issuer, subject)` strict identity mapping (zero email auto-linking). |
| **Authorization & Approval** | Human approval mandatory; requester self-approval blocked (SoD); SHA-256 `ArtifactBinding` & `SqliteArtifactVault` immutability verified; global `ADMIN` denied implicit repository/release privileges. |
| **Sandbox & Broker** | Broker bearer auth mandatory; `docker-socket-proxy` isolated on `broker-internal`; sandboxes run non-root UID `10001` with `--network none`, `--read-only`, `--cap-drop ALL`. |
| **Regression Coverage Added** | Expanded `tests/unit/test_config.py::test_dotenv_disable_and_forbidden_db_guard` covering absent, `""`, `0`, `false`, `False`, `no`, `off`, `1`, `true`, `TRUE`, `yes`, `on`, invalid tokens (`maybe`, `tru`, `invalid`), explicit env override, and subprocess `.env` isolation. |
