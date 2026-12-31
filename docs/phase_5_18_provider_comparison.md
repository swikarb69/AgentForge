# Phase 5.18 — Production Infrastructure Provider Evaluation

- **Repository:** `D:\00. GITHUB\AgentForge` (`main` at `9af94ea2b80752bd554eb8e95976314d628318b4`)
- **Evaluation Date:** `2026-12-31`
- **Authorization Status:** Research & comparison only. Zero cloud accounts, billing instruments, or infrastructure resources created.

> [!NOTE]
> Advertised public prices below exclude regional VAT/GST/sales taxes unless explicitly noted and remain subject to vendor list-price updates at actual provisioning time.

---

## 1. Compute, Managed PostgreSQL & Cloud Provider Comparison

All compute comparisons target AgentForge's single-host `replicas=1` architecture baseline (~`4 vCPU`, `8 GB RAM`, NVMe SSD, running `tls-proxy`, `frontend`, `agentforge`, `execution-broker`, `docker-proxy`, and ephemeral `--network none` sandboxes).

| Criterion | DigitalOcean | Hetzner Cloud | AWS (EC2 + RDS + S3) | Vultr |
|---|---|---|---|---|
| **Target Instance / Spec (`4 vCPU / 8 GB`)** | Basic Premium AMD/Intel Droplet (`4 vCPU`, `8 GB RAM`, `160 GB` NVMe SSD, `5 TiB` transfer) | **CX33** (`4 vCPU`, `8 GB RAM`, `80 GB` NVMe, `20 TB` traffic) or **CPX32** AMD (`4 vCPU`, `8 GB RAM`, `160 GB` NVMe, `20 TB` traffic) *(Legacy CX32/CPX31 deprecated)* | `t3.large` (`2 vCPU / 8 GiB`, burstable) or `m7i.large` (`2 vCPU / 8 GiB`) / `m7i.xlarge` (`4 vCPU / 16 GiB`, EBS gp3 billed separately) | High Frequency NVMe (`4 vCPU`, `8 GB RAM`, `~128–160 GB` NVMe, `4 TB` transfer) |
| **Indicative Monthly Compute Rate** | **`$48.00 / mo`** USD (`~$0.07143/hr` cap) | **CX33:** `~€8.49/mo` (EU) / US slight uplift; **CPX32:** `~€35.49/mo` (EU) | `t3.large`: `~$60.74/mo` (`us-east-1`), `~$70.08/mo` (`eu-central-1`); `m7i.large`: `~$73.58/mo` (`us-east-1`) + EBS `gp3` + egress `$0.09/GB` | **`$48.00 / mo`** USD (`~$0.065/hr`) |
| **Keycloak Managed PostgreSQL `16.8+`** | **Native Managed PostgreSQL** (`$15/mo` 1 GiB entry single-node; HA doubles compute; zero internal I/O fees) | **NO native Managed PostgreSQL** in Hetzner Cloud (requires self-hosted PG VPS or external provider like AWS/DO/Neon) | **Native Amazon RDS PostgreSQL** (`db.t4g.small` 2 vCPU/2 GiB `~$23.36/mo` Single-AZ `us-east-1` + `gp3` storage + Multi-AZ 2x) | **Native Managed PostgreSQL** (entry `$15/mo`; mid-tier 4vCPU/8GB `~$120–$144/mo`, built-in PgBouncer) |
| **Regions & Residency** | NYC, SFO, Tor, LON, FRA, AMS, SGP, BLR, SYD | Germany (`fsn1`, `nbg1`), Finland (`hel1`), USA (`ash`, `hil`), Singapore (`sin` ~20–40% premium) | Global (30+ regions including EU Frankfurt/Ireland, US East/West, India Mumbai/Hyderabad) | Global (`32` cloud locations across US, EU, APAC) |
| **Cloud Firewall** | Free stateful Cloud Firewalls (VPC + host UFW) | Free stateful Cloud Firewalls (CLI/Terraform + host UFW) | Security Groups + Network ACLs (free; NAT Gateway expensive if used) | Free Cloud Firewall groups |
| **VM Snapshots / Backups** | Automated weekly Droplet backups (`+20%`) — does **not** replace app-level AES-256-GCM DB+artifact DR | Automated daily backups, 7 rolling slots (`+20%`) | AWS Backup / EBS Snapshots (`$0.05/GB-mo`) | Automated VM backups (`+20%`) |
| **S3-Compatible Object Storage & Immutability** | Spaces `$5/mo` (`250 GiB` + `1 TiB` egress) — check Bucket Lock vs dedicated B2 | `~€5.99/mo` (`1 TB` + `1 TB` egress, Ceph WORM at rest, **lacks S3 Object Lock Compliance API**) | Amazon S3 (`~$0.023/GB-mo`, **Native S3 Object Lock Governance/Compliance API**, API request & egress fees `$0.09/GB`) | Standard `$18/mo` (`1 TB` + `1 TB` transfer) |
| **Operational Complexity** | **Low** (unified console, managed PG + VPC + firewall) | **Medium** (requires separate external Managed PG or extra DBA maintenance) | **High** (IAM/VPC/EBS/RDS/S3 egress & cost predictability traps for 1-host deploys) | **Low–Medium** (comparable to DigitalOcean; smaller Managed DB ecosystem) |

*Sources Checked (`2026-12-31`):* `digitalocean.com/pricing` (`Droplets`, `Managed Databases`, `Spaces`), `cloudtally.eu` & `northflank.com` (`Hetzner CX33/CPX32 & Object Storage`), `vantage.sh` / `amazon.com` (`EC2 m7i.large/t3.large`, `RDS db.t4g.small`, `S3 Object Lock`), `vultr.com` (`High Frequency` & `Managed Databases`).

---

## 2. Dedicated Off-Site Immutable Backup & Auxiliary Service Evaluation

| Service Category | Evaluated Options | Key Findings & `2026-12-31` Pricing Baseline | Recommendation |
|---|---|---|---|
| **Off-Site Object-Lock Backup Bucket** | **Backblaze B2** vs **Cloudflare R2** vs **AWS S3** vs **Hetzner Object Storage** | **Backblaze B2:** `$6.95/TB-mo` (`$0.00695/GB`), **native S3 Object Lock (Governance & Compliance)**, free Class A/B/C API transactions, free egress up to `3x` stored volume (then `$0.01/GB`), US East/West & EU regions.<br>**Cloudflare R2:** `$0.0185/GB-mo` (`10 GB` free), **$0.00 egress**, Class A `$4.50/M`, supports Bucket Lock retention rules.<br>**Hetzner Object Storage:** `€5.99/mo` (`1 TB`), **no S3 Object Lock API**. | **Primary Off-Site DR:** **Backblaze B2** (distinct provider & geography from compute VPS; native S3 Object Lock + zero minimum retention penalties). **Alt:** **Cloudflare R2** if frequent restores expected. |
| **Transactional SMTP (Keycloak `verifyEmail`)** | **Amazon SES** vs **Postmark** | **Amazon SES:** `$0.10–$0.16` per `1,000` emails (Pay-as-you-go / Essentials); requires DNS SPF/DKIM/DMARC & production sandbox exit.<br>**Postmark:** Free `100 emails/mo` dev; `$15/mo` for `10,000` emails (superior instant deliverability & low setup friction). | **MVP:** **Postmark Free/Basic (`$15/mo`)** or **Amazon SES (`<$1/mo` usage)** depending on whether AWS account & SES production approval exist. |
| **Domain Registrar & Authoritative DNS** | **Cloudflare Registrar** | At-cost `.com` `~$11.17/yr` (ICANN + wholesale only), free DNSSEC, free WHOIS privacy, API-driven DNS-01 ACME automation. | **Cloudflare Registrar + DNS** |

---

## 3. Recommended Primary & Fallback Selection

| Role | Selection | Technical Justification |
|---|---|---|
| **Primary Infrastructure Provider** | **DigitalOcean** (Droplet `4 vCPU / 8 GB NVMe` + Managed PostgreSQL `16.x` in Private VPC + Cloud Firewall) paired with **Backblaze B2** (Off-site S3 Object Lock) + **Cloudflare** (Registrar/DNS) + **Postmark/SES** (SMTP) | Eliminates self-managed Keycloak PostgreSQL operational risk (automated minor patching, TLS `verify-full`, PITR backups built in), stays completely predictable on flat monthly pricing (`~$63–$110/mo` core compute+DB before HA), avoids Hetzner's lack of native Managed PG, and enforces true multi-provider isolation for off-site `.afbak` DR bundles in Backblaze B2. |
| **Primary Cost-Optimized Alternative / Fallback** | **Hetzner Cloud (`CX33` / `CPX32` EU Falkenstein or US Ashburn)** + **External Managed PostgreSQL** (e.g., AWS RDS `db.t4g.small` or Neon/DO Managed PG) + **Backblaze B2** | Reduces raw VPS compute to `~€8.49–€35.49/mo` (`20 TB` traffic) when strict EU/cost-minimization outweighs unified console convenience. |
| **Enterprise Compliance Fallback** | **AWS** (`m7i.xlarge` EC2 + RDS PostgreSQL Multi-AZ + S3 Object Lock + SES + KMS) | Appropriate only if enterprise IAM/SOC2/private AWS Org policies mandate single-cloud AWS footprint (`~2.5x–3.5x` higher monthly cost + egress complexity). |
