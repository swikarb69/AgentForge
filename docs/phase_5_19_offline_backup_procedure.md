# Phase 5.19 — Offline USB Backup & Multi-Copy Rotation Procedure (Stage 4)

- **Scope:** Zero-cost offline physical disaster recovery procedures for HP EliteBook (`D:\` repository + `F:\AgentForgeBackups\`).
- **Safety Notice:** Do NOT format, repartition, or auto-write to removable USB drives from background scripts.

---

## 1. Critical Physical SSD Limitation (`D:\` vs `F:\`)

> [!WARNING]
> **Local partitions `D:\` and `F:\` reside on the HP EliteBook's internal SSD hardware.** Saving backups only on `F:\AgentForgeBackups\` protects against accidental DB overwrite or file corruption, **NOT** against full SSD failure, ransomware encrypting mounted Windows letters, laptop theft, or physical damage. True physical independence requires manual encrypted copies onto removable offline media stored separately.

---

## 2. Three-Copy Zero-Cost Local Strategy

| Copy | Location | Media Type | Encryption State | Access State |
|---|---|---|---|---|
| **Copy 0 (Live)** | `D:\00. GITHUB\AgentForge\agentforge.db` (+ artifacts) | Internal NVMe | Active runtime data | Online only when AgentForge runs |
| **Copy 1 (Fast Local)** | `F:\AgentForgeBackups\agentforge-backup-*.afbak` (+ `.meta.json`) | Separate local NTFS partition (`F:\`) | AES-256-GCM (`--key-file`) | Additive local backups (never pruned unattended) |
| **Copy 2 (Air-Gapped Physical)** | User-owned USB flash drive / external SSD (`X:\AgentForgeOfflineBackups\`) | Removable external media | Identical AES-256-GCM `.afbak` + `.meta.json` | **Disconnected / offline except during manual copy** |

- **CRITICAL RULE FOR ENCRYPTION KEY (`backup.key`):** **NEVER** store `backup.key` on the same USB drive as `.afbak` files or inside `F:\AgentForgeBackups\`. Store `backup.key` in an offline password manager / printed emergency recovery card kept separately.

---

## 3. Manual USB Copy, Post-Copy Verification & Safe Ejection Workflow

1. **Attach Removable USB Drive** and note its assigned drive letter (e.g., `G:\`, verified manually by operator — never guessed).
2. **Create/Verify Destination Folder (`G:\AgentForgeOfflineBackups\`)** without overwriting existing archives.
3. **Verify Latest Source `.afbak` Before Copying:**
   ```powershell
   python scripts/dr_restore.py --bundle F:\AgentForgeBackups\<LATEST>.afbak --key-file $env:USERPROFILE\.agentforge\backup.key --verify-only
   ```
4. **Copy `.afbak` AND `.meta.json` Sidecar Together (Read-Only Preserve Source):**
   ```powershell
   Copy-Item "F:\AgentForgeBackups\<LATEST>.afbak*" -Destination "G:\AgentForgeOfflineBackups\" -NoClobber
   ```
5. **Re-Verify Integrity Directly From USB Media After Copy (Bit-Rot / Write-Cache Check):**
   ```powershell
   (Get-FileHash "F:\AgentForgeBackups\<LATEST>.afbak" -Algorithm SHA256).Hash
   (Get-FileHash "G:\AgentForgeOfflineBackups\<LATEST>.afbak" -Algorithm SHA256).Hash
   python scripts/dr_restore.py --bundle "G:\AgentForgeOfflineBackups\<LATEST>.afbak" --key-file $env:USERPROFILE\.agentforge\backup.key --verify-only
   ```
6. **Safely Eject USB Media** via Windows taskbar *"Safely Remove Hardware and Eject Media"* before unplugging; store USB in a secure location physically separate from the HP EliteBook when possible.

---

## 4. Recovery After Failure Scenarios

- **Accidental DB Corruption (Host Intact):** Stop local AgentForge writers, run `python scripts/dr_restore.py --bundle F:\AgentForgeBackups\<LATEST>.afbak --key-file $env:USERPROFILE\.agentforge\backup.key --verify-only`, then restore into target path (`dr_restore.py --target-db ...`), confirm `post_restore_integrity == "ok"`, and restart AgentForge.
- **Total Laptop SSD Loss (Using Offline USB + Separate Key):** On replacement Windows/Linux host, clone `swikarb69/AgentForge` at verified commit, install Python + Docker, retrieve offline `backup.key`, restore `db` + `artifacts` + sanitized config using `scripts/dr_restore.py`, re-provision runtime secrets, verify `/api/v1/ready` (`200`) and `audit/verify`, then resume service.
