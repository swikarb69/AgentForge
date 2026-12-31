# Phase 5.18 — Production Cost Model & Budget Scenarios

- **Repository:** `D:\00. GITHUB\AgentForge` (`main` at `9af94ea2b80752bd554eb8e95976314d628318b4`)
- **Pricing Baseline Date:** `2026-12-31` (`USD/month` & `USD/year`; EUR->USD reference `~1.10`)

> [!IMPORTANT]
> **Cost Disclaimer & Exclusions:** Figures below reflect published vendor list rates as of `2026-12-31` and documented estimates where tiers scale dynamically. **Excluded from infrastructure totals:** Google **Gemini API token spend** (usage-variable), **VAT/GST/sales taxes** (e.g., EU 19–24% VAT where applicable unless business reverse-charged), and **engineering/operator time**. Do not assume advertised prices are binding until checkout in your billing account.

---

## 1. Three Realistic Production Cost Scenarios

### Scenario A — Minimum Viable Production (`Hetzner CX33 + Entry Managed PG + Backblaze B2`)
Best suited for tightly budgeted pilot production where occasional self-managed maintenance is acceptable, while still isolating Keycloak PostgreSQL and off-site immutable Object-Lock DR backups.

| Line Item | Provider & Exact Specification | Monthly (USD) | Annualized (USD) | Notes / Caveats |
|---|---|---|---|---|
| **App Host VPS (`replicas=1`)** | Hetzner `CX33` (`4 vCPU / 8 GB / 80 GB NVMe / 20 TB` traffic) + `+20%` daily backups (`€8.49 + €1.70 = €10.19/mo`) | `~$11.20` | `~$134.40` | FX `~1.10`; US Ashburn prices slightly above EU baseline; ex-VAT |
| **Managed PostgreSQL (Keycloak Only)** | DigitalOcean Managed PG (`1 GiB` Single-Node w/ TLS + PITR) | `$15.00` | `$180.00` | External public-TLS / VPC access; single-node (no automatic multi-AZ standby) |
| **Off-Site Object Storage + Object Lock** | Backblaze B2 (`150 GB` encrypted `.afbak` + versions @ `$0.00695/GB-mo`) | `~$1.05` | `~$12.60` | Free Class A/B/C API calls; free egress up to `3x` stored volume |
| **Backup Retention / Snapshot Buffer** | Included within Hetzner `+20%` (`7` slots) & B2 `150 GB` 30-day Object Lock envelope | `$0.00` | `$0.00` | Included in VPS backups + B2 storage above |
| **Domain & DNS** | Cloudflare Registrar `.com` (`~$11.17/yr` amortized) + Cloudflare DNS (Free) | `$0.93` | `$11.17` | `.com` wholesale + ICANN fee at cost |
| **Transactional SMTP (Keycloak)** | Amazon SES (`<2,000` verification/reset emails @ `$0.10–$0.16/1k`) | `~$0.20` | `~$2.40` | Requires SES production exit & SPF/DKIM DNS |
| **Monitoring & Alerts** | Grafana Cloud Free Tier + Host `docker` health + local Prometheus (`0` license) | `$0.00` | `$0.00` | Free-tier quotas apply (`10k` metric series); single host risk for local exporter |
| **Traffic / Bandwidth** | `20 TB` bundled on Hetzner + `3x` free B2 DR restores | `$0.00` | `$0.00` | Overages apply only beyond `20 TB/mo` |
| **TOTAL (Scenario A)** | **Baseline Minimum Production** | **`$28.38 / mo`** | **`$340.57 / yr`** | **One-Time Year-1 Domain Setup:** `$11.17` (already amortized in annual total) |

---

### Scenario B — Recommended Production (`DigitalOcean Unified Stack + Dedicated Monitoring Micro-VPS + Backblaze B2`) *(RECOMMENDED)*
Balances operational simplicity, predictable flat billing, TLS-encrypted managed PostgreSQL PITR, independent off-host alerting/monitoring isolation, zero DevOps PG patching burden, and true multi-provider ransomware-resistant off-site DR.

| Line Item | Provider & Exact Specification | Monthly (USD) | Annualized (USD) | Notes / Caveats |
|---|---|---|---|---|
| **App Host VPS (`replicas=1`)** | DigitalOcean Basic Premium (`4 vCPU / 8 GB RAM / 160 GB NVMe / 5 TiB` transfer) | `$48.00` | `$576.00` | Hosts `tls-proxy`, `frontend`, `agentforge`, `execution-broker`, `docker-proxy`, & external Keycloak |
| **VPS Automated Backups** | DigitalOcean Weekly Droplet Backups (`+20%`) | `$9.60` | `$115.20` | Fast VM recovery layer alongside hourly/6h `.afbak` DR |
| **Managed PostgreSQL (Keycloak Only)** | DigitalOcean Managed PG (`2 GiB` Single-Node Tier, TLS `verify-full`, daily backups/PITR; scaled estimate above `$15` `1 GiB` entry) | `~$30.00` | `~$360.00` | Verify exact `2 GiB` plan price at provisioning; private VPC traffic free |
| **Off-Site Object Storage + Object Lock** | Backblaze B2 (`250 GB` encrypted `.afbak` 30d Object Lock + 90d weekly) | `$1.74` | `$20.88` | Multi-provider geographic isolation (`us-west` / `eu-central`) |
| **Domain & DNS** | Cloudflare Registrar `.com` (`~$11.17/yr` amortized) + DNS (Free) | `$0.93` | `$11.17` | Free WHOIS privacy + DNSSEC |
| **Transactional SMTP (Keycloak)** | Postmark Basic (`10,000` transactional emails/mo) | `$15.00` | `$180.00` | Instant high deliverability without AWS SES sandbox delays |
| **External Monitoring & Alert Host** | Separate `1 vCPU / 1 GB` VPS running Prometheus + Alertmanager + Blackbox HTTPS probes (`0` license) | `$6.00` | `$72.00` | Independent failure domain so alerts fire even when primary VPS fails |
| **Traffic / Bandwidth** | `5 TiB` Droplet allowance + free VPC + B2 `3x` restore egress | `$0.00` | `$0.00` | Additional Spaces/B2 overage `$0.01/GB` only if exceeded |
| **TOTAL (Scenario B — Recommended)** | **Balanced Production Baseline** | **`$111.27 / mo`** | **`$1,335.25 / yr`** | **One-Time Setup:** `$11.17` domain registration (included above) |

---

### Scenario C — Higher-Resilience Production (`Dedicated Compute + Separated Keycloak + HA PostgreSQL + Log/Metrics Host`)
Separates Keycloak onto its own dedicated node backed by a 2-node High-Availability Managed PostgreSQL cluster, upgrades AgentForge compute to dedicated non-burstable vCPUs, and allocates `1 TB` immutable DR retention + centralized log aggregation.

| Line Item | Provider & Exact Specification | Monthly (USD) | Annualized (USD) | Notes / Caveats |
|---|---|---|---|---|
| **AgentForge Dedicated Compute (`replicas=1`)** | DigitalOcean Dedicated General Purpose (`4 Dedicated vCPU / 16 GB RAM / NVMe` est. tier above `$48` shared) + `+20%` backups (`~$16.80`) | `~$100.80` | `~$1,209.60` | Eliminates noisy-neighbor CPU steal during heavy sandbox/build bursts |
| **Dedicated External Keycloak Host** | Separate `2 vCPU / 4 GB NVMe` Droplet (`$24.00`) + `+20%` backups (`$4.80`) | `$28.80` | `$345.60` | Clean blast-radius separation from build/sandbox host |
| **HA Managed PostgreSQL (Keycloak Only)** | 2-Node Primary+Standby HA Managed PG (`2 GiB` HA est. at `~2x` single-node) | `~$60.00` | `~$720.00` | Automatic standby failover for Keycloak identity persistence |
| **Off-Site Object Storage + Object Lock** | Backblaze B2 (`1 TB` immutable 90d Compliance/Governance DR archive + extra PG dumps) | `$6.95` | `$83.40` | Full `1 TB` Object Lock archive |
| **Domain, DNS & Edge WAF** | Cloudflare Registrar `.com` (`$0.93`) + DNS | `$0.93` | `$11.17` | Add Cloudflare Pro (`+$20/mo`) optionally for managed WAF rules |
| **Transactional SMTP (Keycloak)** | Postmark Basic (`10,000` emails/mo) | `$15.00` | `$180.00` | Dedicated deliverability & bounce tracking |
| **Dedicated Monitoring & Central Logs Host** | Separate `2 vCPU / 2–4 GB` Monitoring/Loki/Prometheus/Alertmanager VPS | `$18.00` | `$216.00` | Retains 30d+ structured JSON logs & off-host metrics independently |
| **Traffic, Volume Growth & Safety Buffer** | Extra attached NVMe storage / transfer overage reserve | `$15.00` | `$180.00` | Covers artifact growth & extra egress |
| **TOTAL (Scenario C)** | **Higher-Resilience Baseline** | **`$245.48 / mo`** | **`$2,945.77 / yr`** | **Still single-replica SQLite on `agentforge-app`** (multi-replica requires future PG app adapter) |

---

## 2. Recommendation & Assumptions

- **Recommended Option:** **Scenario B (`$111.27 / mo`, `~$1,335.25 / yr`)** delivers the strongest security-to-cost balance: isolated host failure monitoring (`$6/mo` independent observer), managed PostgreSQL PITR/TLS without DBA overhead, fast Postmark email verification, and multi-provider immutable Backblaze B2 Object Lock DR backups.
- **Key Assumptions:** Single-organization engineering workload (`replicas=1` SQLite backend), `<1 TB` off-site DR archive in Year 1, `<5 TB/mo` HTTP egress, and open-source Prometheus/Alertmanager instead of enterprise SaaS APM seats.
