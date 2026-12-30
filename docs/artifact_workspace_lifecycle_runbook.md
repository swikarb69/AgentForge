# AgentForge — Artifact & Workspace Lifecycle Operations Runbook

**Implementation Modules:** [`backend/app/generation/patch.py`](../backend/app/generation/patch.py), [`backend/app/approval/artifact_vault.py`](../backend/app/approval/artifact_vault.py), [`backend/app/approval/governance_store.py`](../backend/app/approval/governance_store.py), [`backend/app/core/service_history.py`](../backend/app/core/service_history.py), [`backend/app/execution/workspace.py`](../backend/app/execution/workspace.py), [`backend/app/execution/docker_runner.py`](../backend/app/execution/docker_runner.py), [`backend/app/core/lifecycle_reconciler.py`](../backend/app/core/lifecycle_reconciler.py), [`backend/app/orchestration/recovery.py`](../backend/app/orchestration/recovery.py)

---

> [!CAUTION]
> **MANDATORY OPERATIONAL WARNING**  
> **NEVER manually delete a `.patch` file, workspace directory, `artifact_vault` row, or Docker volume (`agentforge-storage`, `agentforge-artifacts`, `agentforge-workspaces`, `agentforge-broker-workspaces`, or `agentforge-ws-*`) unless ownership and ALL active, paused, failed/debugging, approval, release, and recovery references have been verified.**  
> Never run `docker compose down -v` or unrestricted `docker volume prune` against persistent production volumes.

---

## 1. End-to-End Artifact & Workspace Lifecycle

### 1. Generation & Patch Persistence (`PatchBuilder` & `service_history.py`)
- **Disk Write:** `PatchBuilder.save_artifact()` (`backend/app/generation/patch.py`) creates `agentforge-artifacts/generation/<generation_id>.patch` atomically via `tempfile.mkstemp(prefix=".<id>.", suffix=".patch.tmp")` + `os.fsync` + `0o600` (POSIX) + `os.replace()`. Repair patches (`rep-*.patch`) follow the same atomic pattern via `_write_patch_atomically()` in `backend/app/orchestration/adapters.py`.
- **Service History Reference:** `GenerationService` persists `GenerationResult` into SQLite `generation_history` with `patch_file_path`, optional external offload above `16,384` bytes (`_LARGE_PATCH_THRESHOLD_BYTES`), and `resource_ownership` mapping.

### 2. Vault Storage & Cryptographic Verification (`SqliteArtifactVault`)
- Workflow stages (`CodeGenerationAdapter`, `AutomaticRepairAdapter`) store immutable UTF-8 patch bytes and SHA-256 digests (`patch_sha256`) plus `evidence_digest` in SQLite `artifact_vault`.
- Database `BEFORE UPDATE` and `BEFORE DELETE` triggers prevent mutation or deletion of committed vault artifacts. Retrieval (`get_artifact`) validates repository isolation, RBAC, UTF-8 validity, `verify_patch_integrity()`, and optional `expected_patch_hash`.

### 3. Approval & Controlled Release Bindings (`SqliteGovernanceStore`)
- `ApprovalRequest` locks `ArtifactBinding` (`patch_hash`, optional `artifact_id`, `plan_hash`, `verification_hash`, `review_hash`, `evidence_digest`) with `binding_seal` and SQLite immutability triggers (`trg_approval_requests_immutable_binding`, `trg_approval_requests_no_delete`).
- `ControlledReleaseService` reserves a `release_executions` lease (`300s` TTL), validates SHA-256 identity of exact UTF-8 patch bytes from `SqliteArtifactVault` against approved `ArtifactBinding.patch_hash`, and enforces `AUTO_MERGE_ALLOWED=false`.

### 4. Execution Workspaces & Per-Execution Volumes
- `WorkspaceManager.create_workspace()` (`backend/app/execution/workspace.py`) copies repository snapshots into `WORKSPACE_ROOT/ws-<hex12>`, excluding protected secrets (`.env*`, `*.pem`, `*.key`, etc.), and cleans up partial directories if an error interrupts creation.
- `ExecutionService` invokes `WorkspaceManager.cleanup()` in `finally:`; abrupt `SIGKILL`/process crash can leave `ws-<hex12>` directories on disk or `agentforge-ws-<hex12>` Docker volumes orphaned in `docker-proxy`.

---

## 2. Fail-Closed Lifecycle Reconciliation (`LifecycleReconciler`)

`LifecycleReconciler` (`backend/app/core/lifecycle_reconciler.py`) provides deterministic, dry-run-first, concurrency-safe reconciliation across workflows, governance records, disk patches, workspaces, and scoped per-execution Docker volumes.

| Mechanism | Verified Behavior |
|---|---|
| **Dry-Run Default (`dry_run=True`)** | Default mode emits `ReconciliationDecision.WOULD_QUARANTINE` and `WOULD_DELETE` events without modifying files, directories, or volumes. |
| **Concurrency Lease (`FileLeaseLock`)** | Acquires atomic `O_CREAT \| O_EXCL` lease (`.reconcile.lock`, `lease_ttl_seconds=300.0`). Concurrent runs fail fast with `LifecycleReconciliationLockError`. Expired or corrupted leases from crashed cleanup workers are reclaimed atomically via `os.replace`. |
| **Orphan Patch Quarantine (Never Auto-Delete)** | Unreferenced `.patch` files under `generation_dir` or `repair_dir` are moved to `<quarantine_dir>/<category>/<name>.<UTC_TS>.quarantined` (`QUARANTINED`), **never deleted**. Disk patches matching `protected_patch_paths`, `protected_generation_ids`, `protected_repair_ids`, `resource_ownership`, or `protected_patch_hashes` (bound to any approval or `release_executions` record even if `generation_history` was purged) stay **`RETAINED`**. |
| **Stale Temp Files** | Only hidden temp files matching `^\..*\.(patch\.tmp\|tmp)$` older than `temp_grace_seconds` (default `60s`) are deleted (`DELETED`). |
| **Integrity Violations (`INTEGRITY_VIOLATION`)** | Missing `patch_file_path`, DB-to-disk SHA-256 mismatch, or missing/mismatched `SqliteArtifactVault` binding emits `INTEGRITY_VIOLATION` without silently deleting evidence. |
| **`WORKSPACE_RETENTION_SECONDS` (`3600s` default)** | `WorkspaceManager.find_stale_workspaces()` discovers age candidates, while deletion happens **only** in `LifecycleReconciler._reconcile_workspaces()` after verifying the workflow is terminal `COMPLETED` or `CANCELLED`, past `max(dir.mtime, wf.last_updated_at)` retention, AND passes an immediate pre-deletion TOCTOU re-check (`has_active_lock` and fresh reference snapshot). |
| **Protected & Uncertain Workspaces** | Active (`RUNNING`/`QUEUED`/`RETRYING`/`PAUSED`/locked) and active approval/in-progress release workspaces are `SKIPPED_PROTECTED`. Failed workflow / debugging repair workspaces are preserved (`SKIPPED_PROTECTED`). Unowned/interrupted workspaces without a verified terminal workflow are preserved (`SKIPPED_UNCERTAIN`). |
| **Scoped Docker Volume Cleanup** | Only when `clean_docker_volumes=True`, inspects and removes strictly unmounted volumes matching `^agentforge-ws-[0-9a-fA-F]{12}$`. Persistent volumes (`agentforge-storage`, `agentforge-artifacts`, `agentforge-workspaces`, `agentforge-broker-workspaces`) are never targeted. |
| **Structured Audit Events & Idempotency** | Emits secret-redacted `ReconciliationEvent` entries (`_redact_string`) and optional JSONL log (`audit_log_path`). Repeat executions are idempotent. |

---

## 3. Process Restart Recovery Behavior

1. **Startup Orchestration Recovery (`backend/app/main.py`):** When starting with non-memory `WorkflowStore`, `lifespan()` runs `OrchestrationService.reconcile_interrupted_workflows()` -> `WorkflowRecoveryManager.reconcile_interrupted_workflows()`.
2. **State Handling:**
   - Workflows interrupted in `CONTROLLED_RELEASE` or failing `verify_artifact_integrity()` transition fail-closed to `FAILED`.
   - Workflows interrupted in `QUEUED`, `RETRYING`, or other safe active stages reset `RUNNING` stages to `PENDING` and transition cleanly to `PAUSED` awaiting explicit operator resume (`POST /api/v1/workflows/{id}/resume`).
   - Workflows in `CANCELLING` finalize to `CANCELLED`; active non-expired DB locks (`workflow_locks`) skip automatic mutation cleanly.

---

## 4. Verified Operator Interfaces & Safe Commands

> [!NOTE]
> **CLI / Endpoint Availability Disclosure:**  
> `LifecycleReconciler` (`backend/app/core/lifecycle_reconciler.py`) is currently a verified backend Python API (`20/20` chaos/unit tests passing in `tests/unit/test_phase5_14_lifecycle_chaos.py`). **No standalone `scripts/` CLI wrapper and no `/api/v1/` reconciliation HTTP route currently exist.** Do not attempt to invoke unimplemented endpoints or scripts.

### 1. Verified Governance & Workflow Read/Audit APIs (Same-Origin BFF / Authorized Caller)
- Verify cryptographic approval audit hash chain (`approval` ACL required):
  `GET /api/v1/approval/requests/{approval_id}/audit/verify`
- Inspect workflow state and checkpoints:
  `GET /api/v1/workflows/{workflow_id}` and `GET /api/v1/workflows/{workflow_id}/events`
- List durable execution / debugging / generation records:
  `GET /api/v1/execution/reports`, `GET /api/v1/debugging/repairs`, `GET /api/v1/generation/{generation_id}`

### 2. Inspect Stale / Orphan Candidates Safely in Python (Dry-Run Only)
Run only as UID `10001` against the container's mounted volumes with explicit `dry_run=True` first (back up SQLite via `scripts/db_backup.py` before any `dry_run=False` maintenance pass):
```bash
docker exec -u 10001 agentforge-app python -c "
import asyncio
from backend.app.approval.artifact_vault import SqliteArtifactVault
from backend.app.approval.governance_store import SqliteGovernanceStore
from backend.app.core.lifecycle_reconciler import LifecycleReconciler
from backend.app.orchestration.storage import create_workflow_store

async def run():
    vault = SqliteArtifactVault()
    rec = LifecycleReconciler(
        workflow_store=create_workflow_store(),
        governance_store=SqliteGovernanceStore(vault=vault),
        artifact_vault=vault,
    )
    summary = await rec.reconcile(dry_run=True)
    print(summary.model_dump_json(indent=2))

asyncio.run(run())
"
```
Inspect `summary.counts` and every `WOULD_DELETE` / `WOULD_QUARANTINE` / `INTEGRITY_VIOLATION` event before ever scheduling a `dry_run=False` run.

### 3. Handling `INTEGRITY_VIOLATION` Events
1. **Do not delete** the flagged `.patch` file, vault record, or DB row.
2. Quarantine the workflow/approval operationally (do **not** approve or release).
3. Compare disk file SHA-256 against `generation_history.result_json` / `artifact_vault` (`patch_sha256`), correlate `X-Correlation-ID` and `approval_audit_events`, and follow [Security Operations Runbook](security_operations_runbook.md) Section 4 (`Artifact Tampering`).
