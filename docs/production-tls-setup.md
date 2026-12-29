# AgentForge — Production Trusted TLS Preparation

**Status Legend:** Nginx TLS Template & Edge Config = **Configured / Validated (`nginx -t`) / Rehearsed in Isolated Staging** | Trusted Public CA Issuance = **Pending Operator Action** *(never substitute self-signed certs for public production)*

---

## 1. Architecture & Configuration Grounding

- **Ingress Template:** [`deploy/nginx/agentforge-tls.conf.template`](../deploy/nginx/agentforge-tls.conf.template)
- **TLS Headers Snippet:** [`deploy/nginx/security-headers-tls.conf`](../deploy/nginx/security-headers-tls.conf)
- **Compose Binding:** [`docker-compose.prod.yml`](../docker-compose.prod.yml) mounts read-only `${TLS_CERT_PATH}` -> `/etc/nginx/tls/tls.crt:ro` and `${TLS_KEY_PATH}` -> `/etc/nginx/tls/tls.key:ro` into `agentforge-tls-proxy` (`nginx:1.27-alpine@sha256:65645c...`, non-root UID/GID `101:101`).
- **Configured Protocols & Ciphers:** `TLSv1.2` + `TLSv1.3` only, strong AEAD ciphers (`ECDHE-*-AES*-GCM-SHA*` / `CHACHA20-POLY1305`), `ssl_session_tickets off`, `server_tokens off`.
- **Forwarded Headers & HSTS:** Injects `X-Forwarded-Proto https` cleanly, hides duplicate upstream headers via `proxy_hide_header`, and emits `Strict-Transport-Security: max-age=31536000; includeSubDomains` **only on the TLS proxy layer** (`deploy/nginx/security-headers-tls.conf`) — plain-HTTP internal `agentforge-frontend` omits HSTS.

> [!CAUTION]
> Do **not** enable HSTS (`max-age=31536000`) on a real public domain until end-to-end HTTPS issuance, chain validation, and browser access are verified, because HSTS pins browsers to HTTPS for 1 year.

---

## 2. CA & ACME Issuance Evaluation

1. **Primary Recommendation — Let's Encrypt / Trusted ACME CA (Certbot):**
   - **HTTP-01 Challenge:** Requires public TCP `80` reachable transiently or cleanly via Certbot webroot/standalone/nginx challenge path before serving HTTPS `443`. Clean if ingress proxy sits directly on a single VPS with public IP.
   - **DNS-01 Challenge (Preferred if Firewall Blocks Port 80 or Wildcard/Multi-Host Needed):** Uses scoped DNS API token (e.g., Cloudflare/Route53 plugin) with **zero** inbound port `80` exposure required on the AgentForge host.
2. **Managed Cloud LB TLS / Enterprise PKI:**
   - Supported if an external cloud load balancer/WAF or enterprise CA issues the public certificate and terminates/re-encrypts to `tls-proxy` (ensure full intermediate chain `fullchain.pem` -> `/etc/nginx/tls/tls.crt` and `X-Forwarded-Proto: https` integrity).
3. **Never Overwrite Dev Certs:** Keep any local/rehearsal self-signed files outside `/etc/agentforge/tls/` and never commit `*.pem`, `*.crt`, or `*.key` into Git (`.gitignore` excludes `deploy/tls/*` except `.gitkeep`).

---

## 3. Operator Certificate Provisioning & Permissions Template

Prepare target host directory outside Git on the Linux production server:

```bash
# Run on production Linux host with operator sudo privileges
sudo install -d -m 0750 -o root -g root /etc/agentforge/tls

# Example ACME HTTP-01 (only if port 80 is routed during challenge; use --dns-* for DNS-01)
sudo certbot certonly --standalone -d <AGENTFORGE_DOMAIN> --agree-tos -m <OPERATOR_EMAIL>

# Export full certificate chain and key readable ONLY by tls-proxy UID 101 (or root-owned 0640 group 101)
sudo install -m 0644 -o root -g 101 /etc/letsencrypt/live/<AGENTFORGE_DOMAIN>/fullchain.pem /etc/agentforge/tls/tls.crt
sudo install -m 0640 -o root -g 101 /etc/letsencrypt/live/<AGENTFORGE_DOMAIN>/privkey.pem /etc/agentforge/tls/tls.key
```

Set in host production deployment environment:
```bash
TLS_CERT_PATH=/etc/agentforge/tls/tls.crt
TLS_KEY_PATH=/etc/agentforge/tls/tls.key
NGINX_SERVER_NAME=<AGENTFORGE_DOMAIN>
# Direct public port 443 -> container 8443 (or keep defaults 127.0.0.1:3443 behind a host reverse proxy)
AGENTFORGE_HTTPS_BIND=0.0.0.0
AGENTFORGE_HTTPS_PORT=443
```

---

## 4. Renewal, Reload Hook, Monitoring & Alerting

1. **Automated Renewal & Proxy Recreation Deploy Hook (`/etc/letsencrypt/renewal-hooks/deploy/reload-agentforge-tls.sh`):**
   *(Because `docker-compose.prod.yml` mounts `tls.crt` and `tls.key` as individual files, `install` replaces the host inode; recreating `tls-proxy` ensures the container picks up the new certificate inode instead of keeping the pre-renewal inode cached.)*
   ```bash
   #!/usr/bin/env bash
   set -euo pipefail
   install -m 0644 -o root -g 101 "/etc/letsencrypt/live/<AGENTFORGE_DOMAIN>/fullchain.pem" /etc/agentforge/tls/tls.crt
   install -m 0640 -o root -g 101 "/etc/letsencrypt/live/<AGENTFORGE_DOMAIN>/privkey.pem" /etc/agentforge/tls/tls.key
   docker compose -f /opt/agentforge/docker-compose.prod.yml up -d --force-recreate --no-deps tls-proxy
   docker exec agentforge-tls-proxy nginx -t
   ```
2. **Dry-Run Renewal Check (`Pending Operator Provisioning`):**
   `sudo certbot renew --dry-run`
3. **Expiry Monitoring & Failure Alerting:**
   - Monitor expiry daily via cron/systemd timer or blackbox exporter (`openssl x509 -in /etc/agentforge/tls/tls.crt -noout -checkend 1209600` alerts at `<14 days` remaining; alert immediately if `<7 days` or if `certbot.timer` fails).
4. **Live Verification Commands (Run After Provisioning):**
   - Full chain & TLS 1.2/1.3 check without `-k`:
     `curl -fsSI https://<AGENTFORGE_DOMAIN>/healthz`
     `openssl s_client -connect <AGENTFORGE_DOMAIN>:443 -servername <AGENTFORGE_DOMAIN> </dev/null 2>/dev/null | openssl x509 -noout -issuer -subject -dates`
   - Confirm browser verification succeeds cleanly in headless/real Chromium **without** `ignoreHTTPSErrors: true`.
