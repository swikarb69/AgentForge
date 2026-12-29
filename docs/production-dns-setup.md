# AgentForge — Production Domain & DNS Preparation

**Status Legend:** Architecture Topology = **Configured / Rehearsed in Isolated Staging** | DNS Records = **Pending Operator Action** *(do not treat placeholders as live DNS)*

---

## 1. Recommended Hostname Topology

AgentForge's BFF architecture (`tls-proxy -> frontend -> agentforge`) serves the React SPA and `/api/*` endpoints from a **single canonical origin**, with Keycloak hosted on a **dedicated subdomain** (same base domain or managed IdP domain):

- **`AGENTFORGE_DOMAIN` (Primary App + Same-Origin `/api/*` Ingress):** e.g., `<AGENTFORGE_DOMAIN>` (example placeholder: `app.example.com`)
- **`AGENTFORGE_API_DOMAIN`:** **Same as `AGENTFORGE_DOMAIN`** (`/api/*` proxies internally via Nginx `tls-proxy -> frontend -> agentforge`). Do **not** expose a separate direct backend origin (`8000`) to user browsers — single-origin routing eliminates cross-origin CORS surface and guarantees `SameSite=Lax` + `Secure` BFF cookies and CSRF `Origin` checks work seamlessly.
- **`KEYCLOAK_DOMAIN` (External IdP Origin):** e.g., `<KEYCLOAK_DOMAIN>` (example placeholder: `sso.example.com`), terminating TLS over port `443` cleanly.

**Why Same-Origin App + Separate Keycloak Hostname:**
1. Browser session (`agentforge_session`) and CSRF (`agentforge_csrf`) cookies remain scoped strictly to `AGENTFORGE_DOMAIN` over HTTPS.
2. FastAPI (`8000`), Nginx static SPA (`8080`), execution broker (`8001`), and Docker socket proxy (`2375`) remain completely unexposed to public DNS/internet ingress.
3. Isolating `KEYCLOAK_DOMAIN` allows clean TLS renewal, admin console access-control rules, and managed IdP portability.

---

## 2. Configuration Variables Bound to DNS Names

Once real hostnames exist, configure every variable consistently (no wildcards `*`, no plain `http://`):

| Variable | Target File / Service | Value Template |
|---|---|---|
| `NGINX_SERVER_NAME` | `docker-compose.prod.yml` (`tls-proxy`) | `<AGENTFORGE_DOMAIN>` |
| `APP_PUBLIC_BASE_URL` | `docker-compose.prod.yml` (`agentforge`) | `https://<AGENTFORGE_DOMAIN>` |
| `CORS_ORIGINS` | `docker-compose.prod.yml` (`agentforge`) | `["https://<AGENTFORGE_DOMAIN>"]` |
| `OIDC_ISSUER_URL` | `docker-compose.prod.yml` (`agentforge`) | `https://<KEYCLOAK_DOMAIN>/realms/agentforge` |
| `KC_HOSTNAME` (Keycloak) | External Keycloak 26.x config | `https://<KEYCLOAK_DOMAIN>` |
| Keycloak Realm (`scripts/render_keycloak_realm.py`) | External Keycloak import JSON | `--public-base-url https://<AGENTFORGE_DOMAIN> --ssl-required all` |

---

## 3. Required Production DNS Records (Placeholders Only)

Replace `<AGENTFORGE_DOMAIN>`, `<KEYCLOAK_DOMAIN>`, `<SERVER_PUBLIC_IPV4>`, `<SERVER_PUBLIC_IPV6>`, and `<KEYCLOAK_HOST_OR_CNAME>` with verified operator values. Leave zero unauthenticated backend (`8000`/`8001`) DNS records.

| Record Name | Type | Target | Recommended TTL | Purpose | Verification Command |
|---|---|---|---|---|---|
| `<AGENTFORGE_DOMAIN>` | `A` | `<SERVER_PUBLIC_IPV4>` | `300` (lower during cutover; raise to `3600` once stable) | Public HTTPS (`443`) ingress to `agentforge-tls-proxy` | `dig +short A <AGENTFORGE_DOMAIN>` / `Resolve-DnsName <AGENTFORGE_DOMAIN> -Type A` |
| `<AGENTFORGE_DOMAIN>` | `AAAA` *(only if IPv6 configured)* | `<SERVER_PUBLIC_IPV6>` | `300` | Optional IPv6 ingress matching `443` listener | `dig +short AAAA <AGENTFORGE_DOMAIN>` / `Resolve-DnsName <AGENTFORGE_DOMAIN> -Type AAAA` |
| `<KEYCLOAK_DOMAIN>` | `A` *(or `CNAME` if managed/LB)* | `<KEYCLOAK_PUBLIC_IPV4>` or `<KEYCLOAK_LB_HOSTNAME>` | `300` | External Keycloak 26.x HTTPS (`443`) endpoint for SSO & JWKS | `dig +short <KEYCLOAK_DOMAIN>` / `Resolve-DnsName <KEYCLOAK_DOMAIN>` |
| `<KEYCLOAK_DOMAIN>` | `AAAA` *(only if IPv6 configured)* | `<KEYCLOAK_PUBLIC_IPV6>` | `300` | Optional IPv6 Keycloak ingress | `dig +short AAAA <KEYCLOAK_DOMAIN>` |
| `<AGENTFORGE_DOMAIN>` | `CAA` *(recommended)* | `0 issue "letsencrypt.org"` *(adjust to chosen CA)* | `3600` | Restricts which public CA may issue certificates | `dig +short CAA <AGENTFORGE_DOMAIN>` |

---

## 4. Pre-Cutover DNS Verification Checklist (`Pending Operator Action`)

1. Confirm domain ownership in registrar/DNS control plane (DNSSEC enabled if supported).
2. Confirm `<AGENTFORGE_DOMAIN>` and `<KEYCLOAK_DOMAIN>` resolve globally to the intended public proxy/IdP IPs with zero stale `A`/`AAAA`/`CNAME` records.
3. Verify external Keycloak hostname resolves accurately from **inside** the `agentforge` container network namespace (`agentforge-egress`), not only from the operator workstation.
4. Never create DNS records pointing to port `8000` (FastAPI), `8001` (broker), `2375` (Docker socket proxy), `5432` (PostgreSQL), or `9000` (Keycloak management port).
